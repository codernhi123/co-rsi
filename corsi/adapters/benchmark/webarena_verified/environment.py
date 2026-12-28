# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host-side control plane for one pre-provisioned Shopping Admin site."""

import asyncio
import os
import re
import secrets
import tempfile
import time
import uuid
from collections import Counter
from contextlib import AsyncExitStack
from http import HTTPStatus
from http.client import HTTPException, parse_headers
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from filelock import FileLock

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.environment import EnvironmentHandle, InteractiveEnvironment, ToolCallEndpoint
from corsi.contracts.evaluation import ExecutionUncertain
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.process_scope import async_admission, confirm_empty, register, write_record
from corsi.substrate.process.supervision import _wait_owned
from corsi.substrate.storage.archive import Archive

from .benchmark import identity, task_digest
from .browser import LOADING_MASKS, TOOLS, Episode, clean_har, same_site

# Match the static suffixes excluded by NetworkEvent.is_evaluation_event in 1.2.3.
# Filter before recording so static response bodies do not exhaust the HAR limit.
STATIC = r"\.(?:css|js|png|jpg|jpeg|gif|svg|woff|woff2|ttf|ico|webp)(?:[?#]|$)"
CLOSE_TIMEOUT = 10


async def bounded_close(close):
    async with asyncio.timeout(CLOSE_TIMEOUT):
        await close()


async def launch_chromium(driver):
    """Register Chromium's detached process group before touching the site."""
    root = os.environ.get("CORSI_EXECUTION_SCOPES") or None
    async with async_admission(root):
        # Cancellation must not strand a launched browser before its group is
        # registered. Keep admission until the launch result belongs to us.
        task = asyncio.create_task(_launch_registered(driver, root))
        result, cancelled = await _wait_owned(task)
    if cancelled is not None:
        await _wait_owned(asyncio.create_task(release_chromium(*result)))
        raise cancelled
    return result


async def _launch_registered(driver, root):
    if root is None:
        return await driver.chromium.launch(headless=True), None
    marker = Path(root) / ("pending-" + uuid.uuid4().hex)
    write_record(marker, dict(source="webarena-chromium", owner=os.getpid()))
    try:
        browser = await driver.chromium.launch(headless=True)
    except Exception as exc:
        # Playwright checks the executable before spawning. A disconnected
        # driver, in contrast, cannot prove that no detached process exists.
        if isinstance(exc, FileNotFoundError) or "executable doesn't exist at" in str(exc).lower():
            marker.unlink()
            raise
        raise ExecutionUncertain(f"Chromium launch outcome unknown: {marker}") from exc
    try:
        session = await browser.new_browser_cdp_session()
        info = await session.send("SystemInfo.getProcessInfo")
        (pid,) = (item["id"] for item in info["processInfo"] if item["type"] == "browser")
        scope = register(root, pid, source="webarena-chromium")
        registration = (Path(root) / str(pid), dict(scope, source="webarena-chromium"))
    except BaseException as exc:
        # Without a registered identity, even a successful browser.close()
        # cannot prove the detached process group is empty. Keep the marker.
        try:
            await release_chromium(browser, None)
        except Exception as close_error:
            raise ExecutionUncertain(f"Unregistered Chromium failed to close: {marker}") from close_error
        raise ExecutionUncertain(f"Chromium registration unresolved: {marker}") from exc
    try:
        marker.unlink()
        await session.detach()
        return browser, registration
    except BaseException:
        await release_chromium(browser, registration)
        marker.unlink(missing_ok=True)
        raise


async def release_chromium(browser, registration):
    try:
        await bounded_close(browser.close)
    finally:
        if registration:
            path, scope = registration
            pid = scope["pid"]
            await asyncio.to_thread(
                confirm_empty, {pid}, deadline=time.monotonic() + 5, terminate=True, identities={pid: scope["start"]}
            )
            write_record(path, dict(scope, confirmed_empty=True), replace=True)


async def login_state(driver, url, auth):
    """Keep the auto-login header and bootstrap events out of the scored context."""
    client = await driver.request.new_context(timeout=60000)
    try:
        headers = {"X-M2-Admin-Auto-Login": auth}
        response = await client.get(url, headers=headers, max_redirects=0)
        # Only repeat authentication for the canonical same-site slash redirect.
        location = response.headers.get("location")
        if response.status in (301, 302, 307, 308) and location and urljoin(url, location) == url + "/":
            await response.dispose()
            response = await client.get(url + "/", headers=headers, max_redirects=0)
        redirect = response.headers.get("location")
        if redirect and not same_site(urljoin(url, redirect), urlsplit(url)):
            raise RuntimeError("Shopping Admin login redirected outside the site")
        if not 200 <= response.status < 400:
            raise RuntimeError("Shopping Admin login failed")
        state = await client.storage_state()
        if not state["cookies"]:
            raise RuntimeError("Shopping Admin login did not establish a session")
        return state
    finally:
        await client.dispose()


async def reset(settings, timeout, pending):
    """Block reuse after an interrupted restore until its outcome is reconciled."""
    if timeout <= 0:
        raise TimeoutError("Shopping Admin reset deadline expired")
    payload = {"site_url": settings["site_url"]}
    request_id = uuid.uuid4().hex
    if settings.get("reset_snapshot"):
        payload.update(request_id=request_id, snapshot_id=settings["reset_snapshot"])
    try:
        with pending.open("x", encoding="utf-8") as marker:
            marker.write(request_id)
    except FileExistsError as exc:
        raise ExecutionUncertain(f"Previous Shopping Admin reset unresolved: {pending}") from exc
    try:
        async with asyncio.timeout(timeout), httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
            response = await client.post(settings["reset_url"], json=payload)
            response.raise_for_status()
            receipt = load_json_strict(response.content)
    except (httpx.HTTPError, TimeoutError, ValueError, asyncio.CancelledError) as exc:
        raise ExecutionUncertain(f"Shopping Admin reset outcome unknown: {pending}") from exc
    if not isinstance(receipt, dict) or any(receipt.get(k) != v for k, v in payload.items()):
        raise ExecutionUncertain(f"Shopping Admin reset receipt mismatch: {pending}")
    # A negative receipt cannot exclude a partially applied restore.
    if receipt.get("success") is not True or receipt.get("ready", "snapshot_id" not in payload) is not True:
        raise ExecutionUncertain(f"Shopping Admin reset readiness unknown: {pending}")
    pending.unlink()


class BrowserEnvironment(InteractiveEnvironment):
    @classmethod
    def from_execution(cls, config, *, directory, run_id):
        return cls(config, run_id)

    def __init__(self, settings, run_id):
        self.settings = settings
        self.run_id = run_id
        self.site = urlsplit(settings["site_url"])
        self.stack = AsyncExitStack()
        self.token = secrets.token_hex(32)
        self.lock = asyncio.Lock()
        self.clients = set()
        self.sealed = False
        self.episode = None
        self.context = None
        self.cleanup = None
        self.context_close = None
        self.freezing = False
        self.blocked = Counter()
        self.reset_after = False

    @staticmethod
    def classify_infrastructure_error(exc: Exception) -> str:
        return f"EnvironmentInfrastructureError: WebArena-Verified: {type(exc).__name__}"

    async def start(self, task, env_input, *, snapshot_id, working_dir, deadline):
        if self.settings["task_digests"].get(task.task_id) != task_digest(task):
            raise ValueError("WebArena-Verified task identity mismatch")
        if task.execution_input != {"environment": env_input}:
            raise ValueError("WebArena-Verified environment mismatch")
        from playwright.async_api import async_playwright

        self.deadline = deadline
        self.binding = identity(task, snapshot_id, self.settings)
        start = env_input["start_url"]
        if not same_site(start, self.site) or deadline <= time.time():
            raise ValueError("Invalid browser start or expired deadline")
        auth = Path(self.settings["auth_file"]).read_text(encoding="utf-8").strip()
        user, _, password = auth.partition(":")
        if not user.strip() or not password.strip() or len(auth.splitlines()) != 1:
            raise ValueError("Invalid Shopping Admin auto-login file")
        key = digest(self.site.netloc.lower().encode())
        lock = Path(tempfile.gettempdir()) / f"corsi-shopping-{key}.lock"
        self.stack.enter_context(FileLock(lock, timeout=0))
        pending = lock.with_suffix(".pending")
        if pending.exists():
            raise ExecutionUncertain(f"Previous Shopping Admin reset unresolved: {pending}")
        root = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.har_path = Path(root) / "network.har"
        async with asyncio.timeout(deadline - time.time()):
            driver = await async_playwright().start()
            self.stack.push_async_callback(bounded_close, driver.stop)
            browser, registration = await launch_chromium(driver)
            self.stack.push_async_callback(self._release, browser, registration, pending)
            await reset(self.settings, min(120, deadline - time.time()), pending)
            self.reset_after = self.settings.get("reset_after", False)
            state = await login_state(driver, self.settings["site_url"], auth)
            origin = re.escape(f"{self.site.scheme}://{self.site.netloc}")
            self.context = await browser.new_context(
                storage_state=state,
                record_har_url_filter=re.compile(rf"^{origin}/(?![^?#]*{STATIC})", re.IGNORECASE),
                record_har_path=self.har_path,
                record_har_content="embed",
                service_workers="block",
                accept_downloads=False,
            )
            self.stack.push_async_callback(self._close_context)
            await self._open(start)
            handle = await self._serve()
            initial = await self.episode.observe()
        return EnvironmentHandle(
            endpoint=handle,
            prompt_addon=(
                "Use browser to interact with Shopping Admin. Submit exactly once using submit "
                "even if zero actions remain. Only that submission is graded. Initial state:\n" + initial
            ),
        )

    async def _release(self, browser, registration, pending):
        await release_chromium(browser, registration)
        if self.reset_after:
            await reset(self.settings, 120, pending)

    async def _open(self, start):
        from playwright.async_api import Error as BrowserError
        from playwright.async_api import TimeoutError as BrowserTimeout

        await self.context.route("**/*", self._route)
        page = await self.context.new_page()
        self.episode = Episode(
            page, self.site, self.settings["max_steps"], action_timeout=BrowserTimeout, browser_error=BrowserError
        )
        await page.add_init_script("""
          window.open = () => null;
          document.addEventListener('click', event => {
            const link = event.target.closest?.('a[target]');
            if (link && link.getAttribute('target')?.toLowerCase() === '_blank') event.preventDefault();
          }, true);
        """)
        self.context.on("page", self._dismiss_popup)
        self.context.on("response", self.episode.monitor)
        response = await page.goto(start, wait_until="load", timeout=45000)
        page.set_default_timeout(8000)
        if not response or not response.ok or await page.locator("#login-form, #login").count():
            raise RuntimeError("Shopping Admin failed to open authenticated page")
        # Magento can keep the controls covered after the load event. A stuck
        # mask still leaves the agent able to observe or wait within its budget.
        try:
            await page.locator(LOADING_MASKS).first.wait_for(state="hidden", timeout=8000)
        except BrowserTimeout:
            pass

    async def _dismiss_popup(self, page):
        if page != self.episode.page and not page.is_closed():
            await page.close()

    async def _route(self, route):
        request = route.request
        if not same_site(request.url, self.site):
            await route.abort("aborted")
            return
        if not self.freezing and not self.sealed and not self.episode.termination:
            try:
                primary = request.frame.page == self.episode.page
            except self.episode.browser_error:
                # The first popup navigation can precede its Frame.
                primary = False
            if primary:
                await route.continue_()
                return
        self.blocked[(request.method, request.url)] += 1
        await route.abort("blockedbyclient")

    async def _serve(self):
        server = await asyncio.start_server(self._client, "127.0.0.1", 0, limit=8192)
        self.stack.push_async_callback(self._stop_server, server)
        port = server.sockets[0].getsockname()[1]
        return ToolCallEndpoint(f"http://127.0.0.1:{port}/call", self.token, 25, TOOLS)

    async def _stop_server(self, server):
        server.close()
        async with asyncio.timeout(CLOSE_TIMEOUT):
            clients = tuple(self.clients)
            for client in clients:
                client.cancel()
            await asyncio.gather(*clients, return_exceptions=True)
            await server.wait_closed()

    async def _client(self, reader, writer):
        # The host sends one fixed-length request per connection. Keep the
        # browser and the listener on the same loop, including during teardown.
        client = asyncio.current_task()
        self.clients.add(client)
        try:
            if self.cleanup is not None:
                return
            try:
                async with asyncio.timeout(5):
                    status, data = await self._read_request(reader)
            except (HTTPException, asyncio.LimitOverrunError, asyncio.IncompleteReadError, ValueError):
                status, data = 400, {}
            if status == 200:
                status, data = await self._call(data)
            body = encode(data)
            writer.write(
                (
                    f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
                + body
            )
            async with asyncio.timeout(2):
                await writer.drain()
        except (ConnectionError, TimeoutError):
            pass
        finally:
            writer.close()
            self.clients.discard(client)

    async def _read_request(self, reader):
        head = await reader.readuntil(b"\r\n\r\n")
        line, _, fields = head.partition(b"\r\n")
        if line != b"POST /call HTTP/1.1":
            return 404, {}
        headers = parse_headers(BytesIO(fields))
        auth = headers.get_all("Authorization", [])
        if len(auth) != 1 or not secrets.compare_digest(auth[0].encode(), f"Bearer {self.token}".encode()):
            return 401, {}
        sizes = headers.get_all("Content-Length", [])
        if headers.defects or "Transfer-Encoding" in headers:
            return 400, {}
        if len(sizes) != 1 or not re.fullmatch(r"[0-9]+", sizes[0]):
            return 400, {}
        if len(sizes[0]) > 5 or int(sizes[0]) >= 65536:
            return 413, {}
        return 200, await reader.readexactly(int(sizes[0]))

    async def _call(self, data):
        async with self.lock:
            if self.sealed or self.episode.failed:
                return 409, {}
            try:
                if self.deadline <= time.time():
                    raise TimeoutError("Browser deadline expired")
                async with asyncio.timeout(min(20, self.deadline - time.time())):
                    message = load_json_strict(data)
                    if not isinstance(message, dict) or not isinstance(message.get("arguments"), dict):
                        raise ValueError("Invalid browser arguments")
                    try:
                        output = await self.episode.call(message.get("name"), message["arguments"])
                    finally:
                        if self.episode.termination or not self.episode.remaining:
                            await self._freeze()
            except ValueError:
                return 400, {"error": "Invalid action, element or arguments"}
            except Exception:
                self.episode.failed = True
                return 500, {}
            return 200, {"output": output}

    async def _freeze(self):
        # Close the recorder before acknowledging submission, even if the model
        # takes another turn. The final allowed observation can still be submitted.
        if self.context is None:
            return
        if self.episode.failed or not same_site(self.episode.page.url, self.site):
            raise RuntimeError("Shopping Admin browser failed")
        self.freezing = True
        await self._close_context()

    async def _close_context(self):
        if self.context is None:
            return
        if self.context_close is None:
            self.context_close = asyncio.create_task(bounded_close(self.context.close))
        _, cancelled = await _wait_owned(self.context_close)
        self.context = None
        if cancelled is not None:
            raise cancelled

    async def finish(self, task, *, snapshot_id, archive_dir, deadline):
        async with asyncio.timeout(deadline - time.time()), self.lock:
            if self.sealed or identity(task, snapshot_id, self.settings) != self.binding:
                raise ValueError("Invalid episode seal")
            self.sealed = True
            episode = self.episode
            await self._freeze()
            if episode.failed:
                raise RuntimeError("Shopping Admin browser failed")
            receipt = dict(
                identity=self.binding,
                termination=episode.termination or ("ended" if episode.remaining else "limit"),
                response=episode.response,
                har=clean_har(self.har_path, self.site, self.blocked),
            )
            archive = Archive(Path(archive_dir) / "target-outputs", self.run_id)
            ref = archive.write_artifact(f"{uuid.uuid4().hex}.json", encode(receipt))
            return dict(ref, path=f"target-outputs/{ref['path']}")

    async def close(self):
        self.sealed = True
        if self.cleanup is None:
            self.cleanup = asyncio.create_task(self.stack.aclose())
        try:
            _, cancelled = await _wait_owned(self.cleanup)
        except ExecutionUncertain:
            raise
        except (Exception, asyncio.CancelledError) as exc:
            raise ExecutionUncertain("Cannot confirm WebArena browser cleanup") from exc
        if cancelled is not None:
            raise cancelled

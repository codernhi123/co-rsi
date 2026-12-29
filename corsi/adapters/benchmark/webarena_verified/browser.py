# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One Shopping Admin page, with bounded observations and explicit submission."""

import asyncio
import json
import re
from collections import Counter
from email.message import Message
from email.parser import HeaderParser
from urllib.parse import unquote_plus, urlsplit

from corsi.substrate.json_io import load_json_strict

ROUTE_BLOCKS = ("net::ERR_BLOCKED_BY_CLIENT.Inspector", "net::ERR_BLOCKED_BY_CLIENT")
LOADING_MASKS = ".loading-mask:visible, .admin__form-loading-mask:visible, .admin__data-grid-loading-mask:visible"
RECOVERABLE_ACTION_ERRORS = (
    "Malformed value",
    "Cannot type text into input",
    "cannot be filled",
    "did not change its state",
    "not attached to the DOM",
    "Element is not",
    "net::ERR_ABORTED",
)
ACTIONS = (
    "observe",
    "click",
    "click_confirm",
    "check",
    "uncheck",
    "hover",
    "fill",
    "select",
    "press",
    "back",
    "scroll",
    "wait",
)
STATUSES = (
    "SUCCESS",
    "ACTION_NOT_ALLOWED_ERROR",
    "PERMISSION_DENIED_ERROR",
    "NOT_FOUND_ERROR",
    "DATA_VALIDATION_ERROR",
    "UNKNOWN_ERROR",
)
TOOLS = (
    dict(
        name="browser",
        description=(
            "Take one action. Use the numeric element from the latest observation. "
            "For fill/select use value (text or option value), for press use value (key), "
            "for scroll use value (up/down/left/right). For observe use offset to page through controls. "
            "click_confirm accepts one native confirmation for an intended change, click dismisses it. "
            "Wait pauses for one second."
        ),
        parameters=dict(
            type="object",
            properties=dict(
                action=dict(type="string", enum=list(ACTIONS)),
                element=dict(type="integer", minimum=0),
                offset=dict(type="integer", minimum=0),
                value=dict(type="string", maxLength=4096),
            ),
            required=["action"],
            additionalProperties=False,
        ),
    ),
    dict(
        name="submit",
        description=(
            "End the episode. Return typed retrieved_data as an array for RETRIEVE, null otherwise. "
            "Explain errors in error_details. After submitting, give a short final reply."
        ),
        parameters=dict(
            type="object",
            properties=dict(
                task_type=dict(type="string", enum=["RETRIEVE", "MUTATE", "NAVIGATE"]),
                status=dict(type="string", enum=list(STATUSES)),
                retrieved_data=dict(type=["array", "null"], items={}),
                error_details=dict(type=["string", "null"]),
            ),
            required=["task_type", "status"],
            additionalProperties=False,
        ),
    ),
)

OBSERVE = """
offset => {
  const elements = [];
  const selector = 'a,button,input,select,textarea,[role=button],[role=tab],[role=option],[role=combobox],'
    + '[role=menuitem],[role=checkbox],[contenteditable=true],label,[onclick],[data-bind*="click"]';
  function visible(el) {
    const rect = el.getBoundingClientRect();
    if (!rect.width || !rect.height || rect.bottom <= 0 || rect.top >= innerHeight
        || rect.right <= 0 || rect.left >= innerWidth) return false;
    return el.checkVisibility({opacityProperty: true, visibilityProperty: true});
  }
  const nodes = [...document.querySelectorAll(selector)].filter(el => {
    if (el.type === 'password' || !visible(el)) return false;
    const rect = el.getBoundingClientRect();
    const x = (Math.max(0,rect.left) + Math.min(innerWidth,rect.right)) / 2;
    const y = (Math.max(0,rect.top) + Math.min(innerHeight,rect.bottom)) / 2;
    return el.contains(document.elementFromPoint(x,y));
  });
  for (const el of document.querySelectorAll('[data-corsi-id]')) el.removeAttribute('data-corsi-id');
  for (const el of nodes.slice(offset, offset + 150)) {
    const id = offset + elements.length;
    el.setAttribute('data-corsi-id', id);
    const label = el.getAttribute('aria-label') || el.labels?.[0]?.innerText || el.innerText
      || el.getAttribute('title') || el.placeholder || el.name || '';
    const options = el.options ? [...el.options].slice(0, 40).map(o => [o.text, o.value]) : undefined;
    const href = typeof el.href === 'string' ? el.href : el.href?.baseVal;
    elements.push({id, tag: el.tagName, label: String(label).trim().slice(0, 100),
      type: el.type, disabled: el.matches(':disabled,[aria-disabled=true]'),
      href: typeof href === 'string' ? href.slice(0, 256) : undefined,
      value: typeof el.value === 'string' ? el.value.slice(0, 100) : undefined, checked: el.checked, options});
  }
  const text = [];
  const walker = document.createTreeWalker(document.body || document, NodeFilter.SHOW_TEXT);
  while (walker.nextNode() && text.length < 500) {
    const node = walker.currentNode;
    const el = node.parentElement;
    if (!node.textContent.trim() || !el || !el.getClientRects().length) continue;
    if (visible(el)) text.push(node.textContent.trim());
  }
  return {title: document.title, text: text.join(' ').slice(0, 10000), elements,
    offset, total_controls: nodes.length, scroll: {x: scrollX, y: scrollY,
      width: document.documentElement.scrollWidth, height: document.documentElement.scrollHeight}};
}
"""


def same_site(url, site):
    parsed = urlsplit(url)
    return (parsed.scheme, parsed.netloc) == (site.scheme, site.netloc)


def validate_trace(har, site):
    entries = har["log"]["entries"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("Missing browser trace")
    for entry in entries:
        request, response = entry["request"], entry["response"]
        if entry.get("_apiRequest") or not same_site(request["url"], site) or not request["method"]:
            raise ValueError("Invalid browser request")
        if type(response["status"]) is not int or not 100 <= response["status"] < 600:
            raise ValueError("Invalid browser response")


def cancelled_read(entry, site):
    request, response = entry["request"], entry["response"]
    return (
        same_site(request["url"], site)
        and request["method"] in ("GET", "HEAD")
        and response["status"] == -1
        and response.get("_failureText") in (None, "net::ERR_ABORTED")
    )


# Project the HAR onto the evidence read by WebArena-Verified 1.2.3. In
# particular, queryString and params duplicate the URL and postData.text.
TRACE_HEADERS = {
    "accept",
    "content-type",
    "referer",
    "sec-fetch-dest",
    "sec-fetch-mode",
    "sec-fetch-user",
    "x-requested-with",
}
SECRET_FIELDS = {
    "authorization",
    "password",
    "passwd",
    "passwordconfirmation",
    "currentpassword",
    "newpassword",
    "formkey",
    "token",
    "accesstoken",
    "refreshtoken",
    "idtoken",
    "csrftoken",
    "xsrftoken",
    "apikey",
    "sessionid",
    "phpsessid",
    "clientsecret",
    "secretkey",
    "authtoken",
}


def _sensitive(name):
    # Magento form names can be nested, e.g. login[password].
    parts = re.split(r"[.\[\]]", name.lower().replace("-", "").replace("_", ""))
    return any(part in SECRET_FIELDS for part in parts) or name.lower() == "login[username]"


def _parameters(text):
    return "&".join(pair for pair in text.split("&") if not _sensitive(unquote_plus(pair.partition("=")[0])))


def _trace_url(url):
    parsed = urlsplit(url)

    # Keep valid Magento keys compatible with URL and Referer regexes.
    # A malformed segment must not acquire a valid key shape by redaction.
    def mask_key(match):
        token = "0" * 64 if re.fullmatch(r"[0-9a-f]{64}", match.group(2)) else "redacted"
        return match.group(1) + token

    path = re.sub(r"(?i)(/key/)([^/]+)", mask_key, parsed.path)
    return parsed._replace(
        netloc=parsed.netloc.rsplit("@", 1)[-1], path=path, query=_parameters(parsed.query), fragment=""
    ).geturl()


def _filtered_json(value):
    if isinstance(value, dict):
        return {key: _filtered_json(item) for key, item in value.items() if not _sensitive(key)}
    if isinstance(value, list):
        return [_filtered_json(item) for item in value]
    return value


def _form_field(headers):
    # Only the disposition names the field. Content-Type may have an
    # unrelated name parameter; discard missing or ambiguous dispositions.
    message = HeaderParser().parsestr(headers)
    if len(message.get_all("Content-Disposition", [])) != 1 or message.get_content_disposition() != "form-data":
        return None
    params = message.get_params(header="Content-Disposition")
    names = [value for key, value in params if key == "name"]
    if len(names) != 1 or not isinstance(names[0], str) or not re.fullmatch(r'[^"\r\n]+', names[0]):
        return None
    return names[0]


def _multipart(mime, text):
    header = Message()
    header["Content-Type"] = mime
    boundary = header.get_boundary()
    if not boundary:
        return ""
    delimiter = "--" + boundary
    kept = []
    for part in text.split(delimiter)[1:]:
        if part.startswith("--"):
            break
        fields = re.split(r"\r?\n\r?\n", part.lstrip("\r\n"), maxsplit=1)
        if len(fields) != 2:
            continue
        headers, value = fields
        name = _form_field(headers)
        if name and not _sensitive(name):
            kept.append(f'\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}')
    return delimiter.join(["", *kept, "--\r\n"])


def _trace_body(body):
    if not isinstance(body, dict) or body.get("encoding"):
        return {}
    mime, text = body.get("mimeType"), body.get("text")
    if not isinstance(mime, str) or not isinstance(text, str) or not text:
        return {}
    kind = mime.partition(";")[0].strip().lower()
    if kind == "application/json":
        try:
            parsed = load_json_strict(text)
        except ValueError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        text = json.dumps(_filtered_json(parsed), ensure_ascii=False)
    elif kind == "application/x-www-form-urlencoded":
        text = _parameters(text)
    elif kind == "multipart/form-data":
        text = _multipart(mime, text)
    else:
        # HTML, opaque and binary content are not parsed by the official scorer.
        return {}
    return dict(mimeType=mime, text=text)


def _trace_entry(entry):
    request, response = entry["request"], entry["response"]
    headers = []
    for header in request["headers"]:
        name = header["name"].lower()
        if name in TRACE_HEADERS:
            value = header["value"]
            headers.append(dict(name=name, value=_trace_url(value) if name == "referer" else value))
    req = dict(url=_trace_url(request["url"]), method=request["method"], headers=headers)
    if "postData" in request:
        req["postData"] = _trace_body(request["postData"])
    res = dict(
        status=response["status"],
        redirectURL=_trace_url(response.get("redirectURL", "")),
        content=_trace_body(response.get("content", {})),
        cookies=[
            dict(name="mage-messages", value=c["value"])
            for c in response.get("cookies", [])
            if c["name"] == "mage-messages"
        ],
    )
    return dict(request=req, response=res)


def clean_har(path, site, blocked=None):
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("WebArena-Verified trace too large")
    har = load_json_strict(path.read_bytes())
    # Chromium can leave unfinished GETs in HAR when a page is closed or
    # navigated away. Never discard a failed write or a genuine network error.
    entries = har["log"]["entries"]
    if not isinstance(entries, list):
        raise ValueError("Invalid browser trace")
    # Only the router uses blockedbyclient. Match both URL and method and
    # consume each observed rejection once. Never drop an ambiguous write.
    rejected = Counter(blocked)
    kept = []
    for entry in entries:
        request, response = entry["request"], entry["response"]
        key = (request["method"], request["url"])
        if response["status"] == -1 and response.get("_failureText") in ROUTE_BLOCKS and rejected[key]:
            rejected[key] -= 1
        elif not cancelled_read(entry, site):
            kept.append(entry)
    har["log"]["entries"] = kept
    validate_trace(har, site)
    return dict(log=dict(entries=[_trace_entry(entry) for entry in kept]))


def submission(args):
    if set(args) - {"task_type", "status", "retrieved_data", "error_details"}:
        raise ValueError("Unknown submission field")
    if args.get("task_type") not in ("RETRIEVE", "MUTATE", "NAVIGATE") or args.get("status") not in STATUSES:
        raise ValueError("Invalid final response")
    for field, expected in (("retrieved_data", list), ("error_details", str)):
        value = args.get(field)
        if value is not None and not isinstance(value, expected):
            raise ValueError(f"Invalid {field}")
    return load_json_strict(json.dumps(args, ensure_ascii=False, allow_nan=False).encode())


class Episode:
    def __init__(self, page, site, limit, *, action_timeout=TimeoutError, browser_error=()):
        self.action_timeout = action_timeout
        self.browser_error = browser_error
        self.page = page
        self.site = site
        self.remaining = limit
        self.response = None
        self.termination = None
        self.failed = False

    def monitor(self, response):
        if response.request.resource_type in ("document", "xhr", "fetch") and response.status >= 500:
            self.failed = True

    async def observe(self, offset=0):
        # An asynchronous navigation can replace the document between the
        # action and observation. Only retry the read, never the action.
        for attempt in range(2):
            if self.failed or not same_site(self.page.url, self.site):
                raise RuntimeError("Shopping Admin unavailable")
            try:
                state = await self.page.evaluate(OBSERVE, offset)
            except self.browser_error as exc:
                if attempt or "Execution context was destroyed" not in str(exc):
                    raise
                await self.page.wait_for_load_state("domcontentloaded", timeout=3000)
            else:
                state.update(url=self.page.url, actions_left=self.remaining)
                return json.dumps(state, ensure_ascii=False)

    async def call(self, name, args):
        if self.termination:
            return "Episode complete. Reply briefly without further tool calls."
        if name == "submit":
            self.response = submission(args)
            self.termination = "submitted"
            return "Submitted. Reply briefly."
        if name != "browser":
            raise ValueError("Unknown browser tool")
        if not self.remaining:
            return "Step limit reached. Only submit is available."
        self.remaining -= 1
        try:
            await self.act(args)
            # Leave room inside the endpoint deadline for the last-step freeze.
            async with asyncio.timeout(5):
                return await self.observe(args.get("offset", 0) if args["action"] == "observe" else 0)
        except (self.action_timeout, TimeoutError):
            return self._interrupted("Action or observation timed out.")
        except self.browser_error as exc:
            # Invalid controls and detached DOM nodes are recoverable. A lost
            # browser, broken page or unknown error must still fail closed.
            if "Execution context was destroyed" in str(exc):
                return self._interrupted("Page is navigating.")
            if any(message in str(exc) for message in RECOVERABLE_ACTION_ERRORS):
                raise ValueError("Action rejected. Observe before continuing.") from exc
            raise

    def _interrupted(self, reason):
        if self.failed or (self.page is not None and not same_site(self.page.url, self.site)):
            raise RuntimeError("Shopping Admin unavailable")
        if not self.remaining:
            return f"{reason} Step limit reached. Only submit is available."
        return f"{reason} Observe before acting again."

    async def act(self, args):
        action = args.get("action")
        value = args.get("value", "")
        if action not in ACTIONS or not isinstance(value, str) or len(value) > 4096:
            raise ValueError("Invalid browser action or value")
        if action == "observe":
            offset = args.get("offset", 0)
            if type(offset) is not int or not 0 <= offset <= 1_000_000:
                raise ValueError("Invalid observation offset")
            return
        if action == "wait":
            await self.page.wait_for_timeout(1000)
        elif action == "back":
            await self.page.go_back(wait_until="domcontentloaded")
        elif action == "scroll":
            deltas = {"up": (0, -600), "down": (0, 600), "left": (-600, 0), "right": (600, 0)}
            if value not in deltas:
                raise ValueError("Invalid scroll direction")
            await self.page.mouse.wheel(*deltas[value])
        elif action == "press":
            if value not in ("Enter", "Escape", "Tab", "ArrowDown", "ArrowUp", "Space", "Backspace"):
                raise ValueError("Unsupported key")
            await self.page.keyboard.press(value)
        else:
            await self.interact(action, args.get("element"), value)
        await self.page.wait_for_timeout(250)
        await self.page.locator(LOADING_MASKS).first.wait_for(state="hidden", timeout=4000)

    async def interact(self, action, element, value):
        if type(element) is not int or element < 0:
            raise ValueError("Choose an element from the latest observation")
        locator = self.page.locator(f'[data-corsi-id="{element}"]')
        if await locator.count() != 1:
            raise ValueError("Element missing. Observe again.")
        if action == "click":
            await locator.click()
        elif action == "click_confirm":

            async def confirm(dialog):
                if dialog.type == "confirm":
                    await dialog.accept()
                else:
                    await dialog.dismiss()

            self.page.once("dialog", confirm)
            try:
                await locator.click()
            finally:
                self.page.remove_listener("dialog", confirm)
        elif action in ("check", "uncheck"):
            selector = "input[type=checkbox]" if action == "uncheck" else "input[type=checkbox],input[type=radio]"
            if not await locator.evaluate("(el, selector) => el.matches(selector)", selector):
                raise ValueError("Choose a checkbox or radio button")
            await locator.set_checked(action == "check")
        elif action == "hover":
            await locator.hover()
        elif action == "fill":
            if not await locator.evaluate("""el => el.isContentEditable || el.tagName === 'TEXTAREA' ||
                (el.tagName === 'INPUT' && ['text','email','tel','search','url','number','date','time',
                'datetime-local','month','week'].includes(el.type))"""):
                raise ValueError("Choose an editable control")
            await locator.fill(value)
        elif action == "select":
            if not await locator.evaluate("el => el.tagName === 'SELECT'"):
                raise ValueError("Choose a select control")
            await locator.select_option(value)

"""Isolated office conversion with pinned local tools and archived provenance."""

import hashlib
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from corsi.substrate.process.command import run, run_supervised
from corsi.substrate.process.supervision import ExecutionUncertain

from .office import inventory
from .office_data import Package, xlsx_cell


def image_identity(image):
    result = run(["docker", "image", "inspect", image, "--format", "{{.Id}}"], timeout=10)
    if result["timed_out"] or result["code"] or not result["stdout"].strip().startswith("sha256:"):
        raise ValueError("Office image must already be available locally")
    return result["stdout"].strip()


@contextmanager
def office_job(data, *, extension, image, timeout, script):
    if extension not in {"pptx", "pdf", "xlsx", "docx", "png"}:
        raise ValueError("Unsupported office input")
    if timeout <= 12:
        raise TimeoutError("Insufficient conversion and cleanup budget")
    if len(data) > 20_000_000:
        raise ValueError("Office input exceeds budget")
    name = "corsi-office-" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="corsi-office-") as directory:
        root = Path(directory)
        root.chmod(0o755)
        source = root / ("deck." + extension)
        source.write_bytes(data)
        out = root / "out"
        out.mkdir(mode=0o777)
        out.chmod(0o777)
        command = [
            "docker",
            "run",
            "--name",
            name,
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "65534:65534",
            "--memory",
            "2g",
            "--cpus",
            "1",
            "--pids-limit",
            "128",
            "--tmpfs",
            "/tmp:rw,nosuid,size=512m",
            "--mount",
            f"type=bind,src={source},dst=/input/deck.{extension},readonly",
            "--mount",
            f"type=bind,src={out},dst=/output",
            image,
            "timeout",
            "--kill-after=2",
            str(max(1, timeout - 14)),
            "sh",
            "-c",
            "export HOME=/tmp; (" + script + ") >/tmp/office.log 2>&1 || { cat /tmp/office.log; exit 1; }",
        ]
        if extension == "xlsx":
            mount = [
                "--mount",
                f"type=bind,src={Path(__file__).with_name('recalculate.py').resolve()},dst=/runner.py,readonly",
            ]
            index = command.index(image)
            command[index:index] = mount
        try:
            run_supervised(command, timeout=timeout - 12)
            yield out
        finally:
            try:
                run(["docker", "rm", "-f", name], timeout=5)
                result = run(["docker", "ps", "-aq", "--filter", f"name=^/{name}$"], timeout=5)
            except OSError as exc:
                raise ExecutionUncertain("Office cleanup unavailable: " + name) from exc
            if result["timed_out"] or result["code"] or result["stdout"].strip():
                raise ExecutionUncertain("Office cleanup unconfirmed: " + name)


def bounded(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 20_000_000:
        raise ValueError("Missing or oversized conversion output")
    return path.read_bytes()


def render_pptx(data, *, image, timeout, archive):
    expected = inventory(data)["page_count"]
    sha = hashlib.sha256(data).hexdigest()
    script = (
        "soffice -env:UserInstallation=file:///tmp/lo-profile --headless --convert-"
        "to pdf --outdir /output /input/deck.pptx && pdftoppm -scale-to 1440 -png /"
        "output/deck.pdf /output/slide"
    )
    with office_job(data, extension="pptx", image=image, timeout=timeout, script=script) as out:
        files = sorted(out.glob("slide-*.png"), key=lambda p: int(p.stem.rsplit("-", 1)[1]))
        if [int(p.stem.rsplit("-", 1)[1]) for p in files] != list(range(1, expected + 1)):
            raise ValueError("Rendered pages do not cover complete presentation")
        pages = {}
        for number, path in enumerate(files, 1):
            raw = bounded(path)
            if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("Invalid rendered page")
            ref = archive(f"render/{sha}/slide-{number}.png", raw)
            pages[number] = dict(data=raw, artifact=ref, sha256=hashlib.sha256(raw).hexdigest())
        return dict(source_sha256=sha, renderer_image=image, page_count=expected, pages=pages)


def convert_evidence(data, fmt, selector, *, image, timeout, archive):
    sha = hashlib.sha256(data).hexdigest()
    if fmt in {"docx_pages", "pdf_page_ocr", "png_ocr"}:
        from .pagination_ocr import convert

        return convert(data, fmt, selector, image=image, timeout=timeout, archive=archive)
    if fmt in {"pdf_page_text", "pdf_page_layout"}:
        page = selector["page"]
        if not (isinstance(page, int) and not isinstance(page, bool)) or page < 1:
            raise ValueError("Positive PDF page required")
        extension = "pdf"
        script = f"pdftotext -f {page} -l {page} -layout -nopgbrk /input/deck.pdf /output/page.txt"
        if fmt == "pdf_page_layout":
            script = f"pdftotext -f {page} -l {page} -bbox /input/deck.pdf /output/page.txt"
    elif fmt == "xlsx_recalculated_number":
        p = Package(data)
        if any("externalLinks/" in n or n.endswith("vbaProject.bin") for n in p.archive.namelist()):
            raise KeyError("External workbooks and macros are unsupported")
        original = xlsx_cell(data, selector["sheet"], selector["cell"])
        if not original["formula_present"]:
            raise KeyError("Recalculated evidence requires a formula cell")
        extension = "xlsx"
        script = (
            "soffice -env:UserInstallation=file:///tmp/lo-profile --headless --"
            'norestore --nodefault --nofirststartwizard --accept="socket,host=127.0.0.1,'
            'port=2002;urp;StarOffice.ServiceManager" >/tmp/lo-service.log 2>&1 & /usr/'
            "bin/python3 /runner.py"
        )
    else:
        raise ValueError("Unsupported conversion evidence")
    with office_job(data, extension=extension, image=image, timeout=timeout, script=script) as out:
        if extension == "pdf":
            raw = bounded(out / "page.txt")
            value = raw.decode("utf-8")
            if not value.strip():
                raise KeyError("No extractable text; OCR is not provided")
            path = f"converted/{sha}/page-{page}.txt"
            kind = "text"
            if fmt == "pdf_page_layout":
                from .locations import pdf_words

                value = pdf_words(raw, page)
                kind = "structured"
                path = f"converted/{sha}/page-{page}-bbox.html"
        else:
            raw = bounded(out / "deck.xlsx")
            cell = xlsx_cell(raw, selector["sheet"], selector["cell"])
            value = cell["value"]
            from .checks import finite

            if cell["cell_type"] == "e" or not finite(value):
                raise KeyError("Formula has no finite recalculated value")
            path = f"converted/{sha}/recalculated.xlsx"
            kind = "number"
        ref = archive(path, raw)
        return dict(
            content=value,
            kind=kind,
            metadata=dict(
                source_sha256=sha,
                renderer_image=image,
                derived_sha256=hashlib.sha256(raw).hexdigest(),
                artifact=ref,
                value_basis="recalculated_by_libreoffice" if extension == "xlsx" else "pdf_text_layer",
            ),
        )

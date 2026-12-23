"""Rendered DOCX source maps and bounded OCR; ambiguous positions stay explicit."""

import csv
import hashlib
import io
import math
import unicodedata
from xml.etree import ElementTree as E

from .locations import docx_index


def normalized(text):
    return "".join(unicodedata.normalize("NFC", text).split())


def page_map(data, bbox):
    index = docx_index(data)
    root = E.fromstring(bbox)
    pages = [n for n in root.iter() if n.tag.split("}")[-1] == "page"]
    if not pages or len(pages) > 200:
        raise ValueError("DOCX page budget exceeded or empty")
    words = []
    text = ""
    for number, page in enumerate(pages, 1):
        for node in page.iter():
            if node.tag.split("}")[-1] != "word":
                continue
            value = "".join(node.itertext())
            token = normalized(value)
            start = len(text)
            text += token
            box = [float(node.attrib[k]) for k in ("xMin", "yMin", "xMax", "yMax")]
            if not all(math.isfinite(v) for v in box):
                raise ValueError("Invalid page coordinates")
            words.append(dict(page=number, text=value, bbox=box, start=start, end=len(text)))
    if len(text) > 2_000_000:
        raise ValueError("DOCX mapping budget exceeded")
    counts = {}
    for paragraph in index["paragraphs"]:
        key = normalized(paragraph["text"])
        counts[key] = counts.get(key, 0) + 1
    mapped = []
    for paragraph in index["paragraphs"]:
        key = normalized(paragraph["text"])
        start = text.find(key) if key else -1
        ambiguous = bool(key) and (counts[key] > 1 or start >= 0 and text.find(key, start + 1) >= 0)
        state = "ambiguous" if ambiguous else "mapped" if start >= 0 and key else "empty" if not key else "unmapped"
        fragments = []
        if state == "mapped":
            end = start + len(key)
            fragments = [
                dict(page=w["page"], text=w["text"], bbox=w["bbox"])
                for w in words
                if w["end"] > start and w["start"] < end
            ]
        mapped.append(dict(paragraph, status=state, pages=sorted({w["page"] for w in fragments}), fragments=fragments))
    return dict(
        page_count=len(pages),
        paragraphs=mapped,
        coordinate_system="PDF points, top-left origin",
        mapping_method="unique exact NFC text after whitespace removal; no inferred page numbers",
        scope="main document paragraphs including table cells",
        unsupported=["headers", "footers", "floating_text"],
        coverage={
            state: sum(p["status"] == state for p in mapped) for state in ("mapped", "ambiguous", "unmapped", "empty")
        },
    )


def parse_ocr(raw, minimum):
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8")), delimiter="\t"))
    words = []
    size = None
    for row in rows:
        if row["level"] == "1":
            size = [int(row["width"]), int(row["height"])]
        if row["level"] != "5" or not row["text"].strip():
            continue
        confidence = float(row["conf"])
        box = [int(row[k]) for k in ("left", "top", "width", "height")]
        if not math.isfinite(confidence) or not 0 <= confidence <= 100 or any(v < 0 for v in box):
            raise ValueError("Invalid OCR coordinates/confidence")
        words.append(
            dict(
                text=row["text"],
                confidence=confidence,
                bbox=box,
                line=[int(row[k]) for k in ("block_num", "par_num", "line_num")],
            )
        )
    if size is None or any(n <= 0 for n in size):
        raise ValueError("Missing OCR page dimensions")
    return dict(
        text=" ".join(w["text"] for w in words),
        words=words,
        width=size[0],
        height=size[1],
        coordinate_system="pixels, top-left, x/y/width/height",
        minimum_confidence=minimum,
        low_confidence_words=sum(w["confidence"] < minimum for w in words),
        confidence_note="Engine confidence is not calibrated correctness probability",
    )


def convert(data, fmt, selector, *, image, timeout, archive):
    from .render import bounded, office_job

    sha = hashlib.sha256(data).hexdigest()
    refs = []

    def save(path, raw):
        ref = archive(f"converted/{sha}/{path}", raw)
        refs.append(ref)
        return ref

    if fmt == "docx_pages":
        # Validate the OOXML package before handing it to the converter.
        docx_index(data)
        script = (
            "soffice -env:UserInstallation=file:///tmp/lo-profile --headless --convert-"
            "to pdf --outdir /output /input/deck.docx && pdftotext -bbox /output/deck."
            "pdf /output/pages.html"
        )
        with office_job(data, extension="docx", image=image, timeout=timeout, script=script) as out:
            pdf = bounded(out / "deck.pdf")
            bbox = bounded(out / "pages.html")
            content = page_map(data, bbox)
            save("document.pdf", pdf)
            ref = save("pages-bbox.html", bbox)
        return dict(
            content=content,
            kind="structured",
            metadata=dict(
                source_sha256=sha,
                renderer_image=image,
                artifact=ref,
                artifacts=refs,
                derived_sha256=hashlib.sha256(pdf).hexdigest(),
                value_basis="rendered_docx_pdf",
                coverage=dict(
                    read_complete=not (content["coverage"]["ambiguous"] or content["coverage"]["unmapped"]),
                    scope="main_body_page_mapping",
                ),
            ),
        )
    language = selector["language"]
    minimum = selector["min_confidence"]
    if language not in {"eng", "chi_sim", "eng+chi_sim"} or not (
        isinstance(minimum, (int, float)) and (not isinstance(minimum, bool))
    ):
        raise ValueError("Invalid OCR options")
    if not math.isfinite(minimum) or not 0 <= minimum <= 100:
        raise ValueError("Invalid OCR options")
    extension = "pdf" if fmt == "pdf_page_ocr" else "png"
    if extension == "pdf":
        page = selector["page"]
        if not (isinstance(page, int) and not isinstance(page, bool)) or not 1 <= page <= 10000:
            raise ValueError("Invalid OCR page")
        if not data.startswith(b"%PDF-"):
            raise ValueError("PDF required")
        script = f"pdftoppm -f {page} -l {page} -singlefile -scale-to 2600 -png /input/deck.pdf /output/page && "
    else:
        if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("PNG required")
        import struct

        width, height = struct.unpack(">II", data[16:24])
        if width <= 0 or height <= 0 or width * height > 20_000_000:
            raise ValueError("OCR pixel budget exceeded")
        page = None
        script = "cp /input/deck.png /output/page.png && "
    script += f"tesseract /output/page.png /output/ocr -l {language} tsv && tesseract --version > /output/version.txt"
    with office_job(data, extension=extension, image=image, timeout=timeout, script=script) as out:
        raw = bounded(out / "ocr.tsv")
        content = parse_ocr(raw, minimum)
        content["page"] = page
        save("ocr-" + str(page) + "-source.png", bounded(out / "page.png"))
        ref = save("ocr-" + str(page) + ".tsv", raw)
        version = bounded(out / "version.txt").decode("utf-8").splitlines()[0]
    insufficient = not content["words"] or content["low_confidence_words"] > 0
    return dict(
        content=content,
        kind="structured",
        status="missing" if insufficient else "ready",
        detail="OCR empty or below configured confidence; manual or visual review required" if insufficient else "",
        metadata=dict(
            source_sha256=sha,
            renderer_image=image,
            ocr_engine=version,
            language=language,
            artifact=ref,
            artifacts=refs,
            derived_sha256=hashlib.sha256(raw).hexdigest(),
            value_basis="ocr_not_text_layer",
            coverage=dict(read_complete=not insufficient, scope="selected_image_or_page_only"),
        ),
    )

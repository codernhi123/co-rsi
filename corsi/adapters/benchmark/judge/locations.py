"""Source-coordinate indexes. Never invent page positions from extracted text."""

from .office_data import Package, W, xlsx_cell


def docx_index(data):
    root = Package(data).xml("word/document.xml")
    body = root.find("{" + W + "}body")
    if body is None:
        raise ValueError("Missing document body")
    if any(body.findall(f".//w:{tag}", {"w": W}) for tag in ("ins", "del", "altChunk")):
        raise KeyError("Unresolved revisions")
    paragraphs = []

    def walk(node, path):
        if node.tag == "{" + W + "}p":
            paragraphs.append(
                dict(
                    index=len(paragraphs) + 1,
                    xml_path=path,
                    text="".join(t.text or "" for t in node.findall(".//w:t", {"w": W})),
                )
            )
        for i, child in enumerate(node, 1):
            walk(child, path + "/" + child.tag.split("}")[-1] + "[" + str(i) + "]")

    walk(body, "word/document.xml/body")
    return dict(
        paragraphs=paragraphs,
        scope="main_document_body",
        page_mapping=None,
        unsupported=["headers", "footers", "floating_text", "rendered_page_mapping"],
    )


def xlsx_range(data, sheet, start, end):
    import re

    def coord(value):
        match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]*)", value)
        if not match:
            raise ValueError("A1 coordinate required")
        column = 0
        for char in match[1]:
            column = column * 26 + ord(char) - 64
        return column, int(match[2])

    def name(col):
        out = ""
        while col:
            col, r = divmod(col - 1, 26)
            out = chr(65 + r) + out
        return out

    a, b = coord(start), coord(end)
    if a[0] > b[0] or a[1] > b[1] or (b[0] - a[0] + 1) * (b[1] - a[1] + 1) > 256:
        raise ValueError("Range must contain 1..256 ordered cells")
    cells = []
    for row in range(a[1], b[1] + 1):
        for col in range(a[0], b[0] + 1):
            cell = name(col) + str(row)
            try:
                value = dict(xlsx_cell(data, sheet, cell), status="present")
            except KeyError:
                value = dict(sheet=sheet, cell=cell, status="missing", value=None)
            cells.append(value)
    return dict(sheet=sheet, start=start, end=end, cells=cells, scope="stored_cells_not_recalculated")


def pdf_words(raw, page):
    from xml.etree import ElementTree as E

    root = E.fromstring(raw)
    pages = [n for n in root.iter() if n.tag.split("}")[-1] == "page"]
    if len(pages) != 1:
        raise KeyError("Expected exactly one PDF page")
    p = pages[0]
    words = []
    for node in p.iter():
        if node.tag.split("}")[-1] == "word":
            words.append(
                dict(
                    text="".join(node.itertext()),
                    bbox=[float(node.attrib[k]) for k in ("xMin", "yMin", "xMax", "yMax")],
                )
            )
    if not words:
        raise KeyError("PDF text layer empty; OCR required")
    return dict(
        page=page,
        width=float(p.attrib["width"]),
        height=float(p.attrib["height"]),
        coordinate_system="PDF points, top-left origin",
        words=words,
    )

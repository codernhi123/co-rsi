"""PPTX page inventory and conservative geometry checks, without visual claims."""

import io
import posixpath
import zipfile
from xml.etree import ElementTree as ET

NS = {
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
LIMIT = 20_000_000


def inventory(data):
    def xml(archive, name):
        raw = archive.read(name)
        if len(raw) > LIMIT or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
            raise ValueError("Unsupported or oversized slide XML")
        return ET.fromstring(raw)

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if sum(x.file_size for x in archive.infolist()) > LIMIT:
            raise ValueError("Expanded presentation exceeds evidence budget")
        doc = xml(archive, "ppt/presentation.xml")
        size = doc.find("p:sldSz", NS)
        width, height = (int(size.get(k)) for k in ("cx", "cy")) if size is not None else (None, None)
        rels = xml(archive, "ppt/_rels/presentation.xml.rels")
        relations = {}
        for rel in rels:
            if rel.get("Id") in relations:
                raise ValueError("Duplicate slide relationship")
            relations[rel.get("Id")] = rel
        pages = []
        for number, slide in enumerate(doc.findall("p:sldIdLst/p:sldId", NS), 1):
            relationship_id = slide.get("{" + NS["r"] + "}id")
            rel = relations.get(relationship_id)
            if not relationship_id or rel is None:
                raise KeyError(relationship_id)
            if rel.get("TargetMode") == "External":
                raise ValueError("External slide relationship")
            target = rel.get("Target", "")
            path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join("ppt", target))
            if not path.startswith("ppt/slides/"):
                raise ValueError("Slide path escapes presentation")
            root = xml(archive, path)
            texts = ["".join(t.itertext()) for t in root.findall(".//a:t", NS)]
            objects = []
            unsupported = []
            tree = root.find("p:cSld/p:spTree", NS)
            if tree is None:
                raise ValueError("Missing slide shape tree")
            for obj in tree:
                kind = obj.tag.rsplit("}", 1)[-1]
                if kind in {"nvGrpSpPr", "grpSpPr", "extLst"}:
                    continue
                if kind not in {"sp", "pic", "graphicFrame", "cxnSp"}:
                    unsupported.append(kind)
                    continue
                transform = obj.find("p:xfrm", NS) if kind == "graphicFrame" else obj.find("p:spPr/a:xfrm", NS)
                if transform is None or int(transform.get("rot", "0")) != 0:
                    unsupported.append(kind + ":inherited-or-rotated")
                    continue
                off, ext = transform.find("a:off", NS), transform.find("a:ext", NS)
                if off is None or ext is None:
                    unsupported.append(kind + ":incomplete-transform")
                    continue
                x, y, cx, cy = int(off.get("x")), int(off.get("y")), int(ext.get("cx")), int(ext.get("cy"))
                if cx < 0 or cy < 0:
                    raise ValueError("Negative object size")
                objects.append(
                    dict(
                        kind=kind,
                        x=x,
                        y=y,
                        width=cx,
                        height=cy,
                        outside=None if width is None else x < 0 or y < 0 or x + cx > width or y + cy > height,
                    )
                )
            pages.append(dict(slide=number, path=path, text="\n".join(texts), objects=objects, unsupported=unsupported))
        if not pages:
            raise ValueError("Empty presentation")
        return dict(
            page_count=len(pages),
            width=width,
            height=height,
            pages=pages,
            coverage=dict(scope="all_declared_slides", checked_slides=list(range(1, len(pages) + 1))),
        )


def in_bounds(data):
    value = inventory(data)
    if value["width"] is None or value["width"] <= 0 or value["height"] <= 0:
        raise KeyError("Slide dimensions unavailable")
    if any(p["unsupported"] for p in value["pages"]):
        raise KeyError("Geometry coverage incomplete for inherited/grouped/rotated shapes")
    return not any(obj["outside"] for page in value["pages"] for obj in page["objects"])

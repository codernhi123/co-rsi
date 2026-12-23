# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Interpret LaTeX sections and assemble the document for paper evaluation."""

import re

_INCLUDE = re.compile(r"\\(?:input|include)\{([^}]+)\}")
_COMMENT = re.compile(r"(?<!\\)%.*")
_TITLE = re.compile(r"\\title\{([^}]*)\}")
_BIB = re.compile(r"(?m)^\s*\\(?:bibliographystyle|bibliography)\{[^}]*\}\s*$")


def _resolve(name: str) -> str:
    name = name.strip()
    return name if name.endswith(".tex") else name + ".tex"


def includes(files: dict, main: str = "main.tex") -> list:
    """Section files pulled in by ``main`` via \\input / \\include, in document order."""
    tex = _COMMENT.sub("", files.get(main, b"").decode("utf-8", "replace"))
    return [p for p in (_resolve(m) for m in _INCLUDE.findall(tex)) if p in files]


def assemble(files: dict, main: str = "main.tex", depth: int = 4) -> str:
    """Flatten the title and document body for the Judge.

    Expand includes and omit preamble and bibliography commands.
    The blinding step strips comments.
    """

    def expand(path, level):
        tex = files.get(path, b"").decode("utf-8", "replace")
        if level >= depth:
            return tex
        return _INCLUDE.sub(lambda m: expand(_resolve(m.group(1)), level + 1), tex)

    raw = files.get(main, b"").decode("utf-8", "replace")
    title = _TITLE.search(raw)
    body = raw
    if "\\begin{document}" in body:
        body = body.split("\\begin{document}", 1)[1].split("\\end{document}", 1)[0]
    body = _INCLUDE.sub(lambda m: expand(_resolve(m.group(1)), 1), body)
    body = _BIB.sub("", body.replace("\\maketitle", ""))
    head = f"\\title{{{title.group(1)}}}\n" if title else ""
    return head + body.strip() + "\n"

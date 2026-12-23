# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Blinding before a document reaches the Judge.

Removes metadata that reveals version, origin or outcome; keeps all semantic content.
Generic rules apply to every document; ``iclr`` rules handle review_iclr_bench, where accepted
papers are camera-ready (author names, acknowledgments) and rejected ones are anonymous (D-14).

B2: callers must pass the literals to mask (snapshot ids, paths); framework names are always masked.
"""

import re

BLIND_VERSION = "blind.v2"
FRAMEWORK_LITERALS = ("CO-RSI", "Co-RSI", "co-rsi", "CORSI", "corsi")

_EMAIL = re.compile(r"\{?[\w.+\-]+(?:,\s*[\w.+\-]+)*\}?@[\w\-]+(?:\.[\w\-]+)+")
_CONFLICT = re.compile(r"(?m)^(<{7}|={7}|>{7}).*\n?")
_LATEX_COMMENT = re.compile(r"(?m)(?<!\\)%.*$")
_LATEXDIFF = re.compile(r"\\DIF(?:add|del)(?:begin|end|FL)?\b")
_VENUE_HEADER = re.compile(
    r"(?im)^.*\b(published as a conference paper|under review as a conference paper"
    r"|paper under double-blind review|anonymous authors)\b.*\n?"
)
_ABSTRACT = re.compile(r"(?m)^\W*(abstract)\W*$", re.IGNORECASE)
_ACK_HEADING = re.compile(r"(?i)^\W*(\d+(\.\d+)*\s+)?acknowledge?ments?\b.{0,40}$")
# all-caps ("REFERENCES", "6 CONCLUSION") or short title-case ("References", "A Proofs")
_HEADING = re.compile(r"^(#.*|(\d+(\.\d+)*\.?\s+|[A-Z]\.?\s+)?[A-Z][A-Za-z0-9 ,:&\-()]{2,60})$")
_ACK_MAX_LINES = 25
_URL = re.compile(r"https?://[^\s)\]>]+|\b(?:www\.)?(?:github|gitlab)\.com/[^\s)\]>]+")


def _is_heading(s: str) -> bool:
    return 0 < len(s) < 70 and len(s.split()) <= 8 and not s.endswith((".", ",", ";")) and bool(_HEADING.match(s))


def _drop_front_matter(text: str) -> str:
    """Keep the title ('#' lines at the top), drop everything between it and ABSTRACT."""
    m = _ABSTRACT.search(text, 0, 5000)
    if not m:
        return text
    title = []
    for line in text[: m.start()].splitlines():
        if line.startswith("#"):
            title.append(line)
        elif line.strip() and title:
            break
    return "\n".join(title) + "\n\n" + text[m.start():]


def _drop_acknowledgments(text: str) -> str:
    out, skipping, skipped = [], False, 0
    for line in text.splitlines(keepends=True):
        s = line.strip()
        if _ACK_HEADING.match(s):
            skipping, skipped = True, 0
            continue
        if skipping and s:
            if _is_heading(s) or skipped >= _ACK_MAX_LINES:
                skipping = False
            else:
                skipped += 1
        if not skipping:
            out.append(line)
    return "".join(out)


def blind(text: str, *, redact, fmt: str = "text", iclr: bool = False) -> str:
    """Blind text or LaTeX by removing the supplied snapshot IDs, paths, and other identifiers."""
    if fmt == "latex":
        text = _LATEX_COMMENT.sub("", text)
        text = _LATEXDIFF.sub("", text)
    text = _CONFLICT.sub("", text)
    if iclr:
        text = _drop_front_matter(text)
        text = _drop_acknowledgments(text)
        text = _VENUE_HEADER.sub("", text)
        text = _URL.sub("[url]", text)
    text = _EMAIL.sub("[email]", text)
    for s in sorted({s for s in (*redact, *FRAMEWORK_LITERALS) if s}, key=len, reverse=True):
        text = text.replace(s, "[redacted]")
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"

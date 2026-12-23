# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Two explicit SearchQA protocols, compatible with the local FlashRSI paths.

Formulas follow FlashRSI metrics.py and its SkillOpt experiment evaluator.
Provenance and upstream notices are packaged with the SearchQA scenario.
"""

import re
import string
import unicodedata
from collections import Counter


def normalize(value, *, lite=False):
    value = unicodedata.normalize("NFKC", value).casefold() if lite else value.lower()
    chars = []
    for char in value:
        if char in string.punctuation:
            continue
        if lite and unicodedata.category(char).startswith("P"):
            continue
        chars.append(char)
    value = "".join(chars)
    if lite:
        return " ".join(word for word in value.split() if word not in {"a", "an", "the"})
    return " ".join(re.sub(r"\b(a|an|the)\b", " ", value).split())


def metrics(prediction, answers, *, lite=False):
    if not answers:
        raise ValueError("SearchQA requires reference answers")
    if lite and not prediction.strip():
        return dict(exact_match=0.0, f1=0.0)
    if not lite:
        tags = re.findall(r"<answer>(.*?)</answer>", prediction, re.I | re.S)
        lines = [line.strip() for line in prediction.splitlines() if line.strip()]
        prediction = tags[-1].strip() if tags else lines[-1] if lines else prediction.strip()
    predicted = normalize(prediction, lite=lite)
    references = [normalize(answer, lite=lite) for answer in answers]
    f1 = []
    for reference in references:
        p, r = predicted.split(), reference.split()
        overlap = sum((Counter(p) & Counter(r)).values())
        f1.append(float(p == r) if not p or not r else 2 * overlap / (len(p) + len(r)))
    return dict(exact_match=float(predicted in references), f1=max(f1))

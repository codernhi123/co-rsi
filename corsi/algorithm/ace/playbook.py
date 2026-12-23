# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native ACE playbook format read by diagnosis, mutation and filter operators."""

import json

MARKER = "\n\n<!-- flashrsi:ace-playbook -->\n"


def parse_json(text):
    try:
        value = json.loads(text[text.index("{"):text.rindex("}") + 1])
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def split(text):
    prefix, _, book = text.partition(MARKER)
    return prefix, book

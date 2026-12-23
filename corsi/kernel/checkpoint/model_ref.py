# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read the model pointer stored inside a candidate snapshot."""

from corsi.contracts.model_rsi import ModelRef

REF_PATH = "model/checkpoint_ref.json"


def load_model_ref(files):
    if REF_PATH not in files:
        return None
    item = files[REF_PATH]
    content = item.content if hasattr(item, "content") else item
    return ModelRef.from_bytes(content)

# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Persistent six-step orchestration.

Construct :class:`corsi.kernel.runtime.Kernel` with importable implementation
specifications; each operator and evaluation call runs in a supervised process.

Recipe configuration lives in ``corsi.kernel.recipe``; new and resumed run
contexts are exposed by ``corsi.kernel.assembly``.
"""

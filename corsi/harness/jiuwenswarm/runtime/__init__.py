# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Files loaded by the isolated JiuwenSwarm process."""

from pathlib import Path

ENTRY = Path(__file__).resolve().with_name("run_agent.py")
TEAM_ENTRY = Path(__file__).resolve().with_name("run_team.py")
PROCESS_FILES = (Path(__file__).resolve(), ENTRY, ENTRY.with_name("output.py"))

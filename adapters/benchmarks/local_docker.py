# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Only local Docker transports may receive benchmark input."""

import os
import platform
import re
from pathlib import Path


def docker_environment():
    # The CLI gets no inherited Docker config, registry credentials or external endpoints.
    env = {"PATH": os.defpath, "HOME": "/nonexistent"}
    endpoint = os.environ.get("DOCKER_HOST", "")
    if re.fullmatch(r"unix:///(?!/)[^?#\x00\r\n]+", endpoint):
        env["DOCKER_HOST"] = endpoint
    elif platform.system() == "Darwin":
        socket = Path.home() / ".docker/run/docker.sock"
        if socket.is_socket():
            env["DOCKER_HOST"] = "unix://" + str(socket)
    if os.environ.get("CORSI_EXECUTION_SCOPES"):
        env["CORSI_EXECUTION_SCOPES"] = os.environ["CORSI_EXECUTION_SCOPES"]
    return env

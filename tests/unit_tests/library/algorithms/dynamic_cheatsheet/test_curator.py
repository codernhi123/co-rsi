# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Check the offline DC output and scope contracts."""

import pytest

from corsi.substrate.configuration import ConfigurationError
from library.algorithms.dynamic_cheatsheet.operators.optimize.curator import SHEET, parse_update
from library.algorithms.dynamic_cheatsheet.orchestrator import validate_scope


@pytest.mark.parametrize("reply", ["bad", "<cheatsheet>bad", "<cheatsheet> </cheatsheet>",
                                   "<cheatsheet>too long</cheatsheet>"])
def test_invalid_curator_output(reply):
    assert parse_update(reply, 4) is None


def test_valid_curator_output():
    assert parse_update("\n<cheatsheet>hint</cheatsheet>\n", 4) == "hint"


def test_scope_edits_only_the_sheet():
    validate_scope({}, dict(editable=[SHEET]))
    with pytest.raises(ConfigurationError):
        validate_scope({}, dict(editable=[SHEET, "agent.yaml"]))

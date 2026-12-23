# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from corsi.algorithm.ace.playbook import split
from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.models import Decision
from corsi.orchestration.operator.filter.resource_guard import (
    check_syntax,
    normalize_syntax_options,
    validate_syntax_options,
)


class ACEPlaybookGuard(FilterOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return normalize_syntax_options(config)

    def __init__(self, required_entries=None, python_version=None):
        self.required_entries = {} if required_entries is None else required_entries
        validate_syntax_options(self.required_entries, python_version)

    def check(self, parent, candidate, diff, rollout, ctx):
        for change in diff:
            if change.path not in parent.files or change.path not in candidate.files:
                return Decision(False, "ACE requires an existing instruction file")
            if (
                split(parent.files[change.path].decode("utf-8"))[0]
                != split(candidate.files[change.path].decode("utf-8"))[0]
            ):
                return Decision(False, "ACE must preserve native instruction prefix")
        syntax = check_syntax(parent, candidate, diff, required_entries=self.required_entries)
        if not syntax.accepted:
            return syntax
        return Decision(True, "ACE update is structurally valid; no score gate")

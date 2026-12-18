# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run bounded coding actions against a scoped candidate workspace."""

import json
from difflib import unified_diff

from corsi.orchestration.worker_capability import invoke_worker
from library.algorithms.ahe.operators.optimize.ahe_agentic_mutator import ManifestError, record_decline
from library.algorithms.ahe.operators.optimize.prompt_templates import (
    WORKSPACE_CONTINUE,
    WORKSPACE_FINALIZE,
    WORKSPACE_INVALID_REPLY,
    WORKSPACE_STATE_HEADER,
)
from library.algorithms.ahe.operators.optimize.workspace_policy import WORKSPACE_RECEIPT_LIMIT_ERROR, workspace_limits
from library.algorithms.ahe.operators.optimize.workspace_protocol import MAX_WORKSPACE_ACTIONS, WORKSPACE_ACTIONS


class WorkspaceEditor:
    """Stage edits privately until the caller accepts the final manifest."""

    def __init__(self, candidate, *, limits=None, reference_root=None, reference_files=None):
        self.candidate = candidate
        self.limits = workspace_limits(limits)
        self.initial = set(candidate.list_paths())
        self.reference_root = reference_root
        self.reference_files = {
            f"{reference_root}/{path}": content for path, content in (reference_files or {}).items()
        }
        if reference_root is not None and any(
            self.is_reference(path) or self._is_reference_ancestor(path) for path in self.initial
        ):
            raise ValueError("Reference source collides with a candidate file")
        self.delivered_reference_reads = set()
        self.pending = {}

    def is_reference(self, path):
        """Return whether the path belongs to the read-only reference."""
        return self.reference_root is not None and (
            path == self.reference_root or path.startswith(self.reference_root + "/")
        )

    def _is_reference_ancestor(self, path):
        return self.reference_root is not None and self.reference_root.startswith(path + "/")

    def paths(self):
        paths = self.initial | self.reference_files.keys() | self.pending.keys()
        return sorted(paths - {name for name, content in self.pending.items() if content is None})

    def read(self, path):
        if path in self.reference_files:
            return self.reference_files[path].decode("utf-8")
        if self.candidate.access(path) not in ("editable", "readonly"):
            raise ValueError("File is not visible in the workspace")
        if path in self.pending:
            content = self.pending[path]
        else:
            content = self.candidate.read_bytes(path) if path in self.initial else None
        if content is None:
            raise ValueError("File is not visible in the workspace")
        return content.decode("utf-8")

    def act(self, action):
        op = action["op"]
        limits = self.limits
        if op not in WORKSPACE_ACTIONS:
            raise ValueError("Unknown workspace action")
        if op in ("list", "search"):
            prefix = action.get("prefix", "")
            if not isinstance(prefix, str):
                raise ValueError("prefix must be text")
            paths = [path for path in self.paths() if path.startswith(prefix)]
            if op == "list":
                offset = action.get("offset", 0)
                if type(offset) is not int or offset < 0:
                    raise ValueError("offset must be a nonnegative integer")
                page_end = offset + limits["list_page_size"]
                return dict(paths=paths[offset:page_end], total=len(paths))
            query = action["query"]
            query_chars = limits["search_query_chars"]
            if not isinstance(query, str) or not 1 <= len(query) <= query_chars:
                raise ValueError(f"query must have 1 to {query_chars} characters")
            matches = []
            for path in paths:
                try:
                    body = self.read(path)
                except UnicodeDecodeError:
                    continue
                for number, line in enumerate(body.splitlines(), 1):
                    position = line.find(query)
                    if position >= 0:
                        excerpt_start = max(0, position - limits["search_before_chars"])
                        excerpt_end = position + limits["search_after_chars"]
                        matches.append([path, number, line[excerpt_start:excerpt_end]])
                    if len(matches) == limits["search_matches"]:
                        return dict(matches=matches, limited=True)
            return dict(matches=matches, limited=False)

        path = action["path"]
        if not isinstance(path, str):
            raise ValueError("path must be text")
        if op == "read":
            start, lines = action.get("start", 1), action.get("lines", limits["read_default_lines"])
            if any(type(value) is not int or value < 1 for value in (start, lines)):
                raise ValueError("read requires positive start and lines")
            body = self.read(path).splitlines()
            excerpt, size = [], 0
            start_index = start - 1
            end_index = start_index + min(lines, limits["read_max_lines"])
            for number, line in enumerate(body[start_index:end_index], start):
                prefix = f"{number}: "
                line = line[: limits["line_chars"]]
                remaining = limits["read_excerpt_chars"] - size - bool(excerpt)
                if len(prefix) + len(line) > remaining:
                    if excerpt:
                        break
                    if remaining < len(prefix) + bool(line):
                        raise ValueError("Workspace read cannot fit a line in read_excerpt_chars")
                    line = line[: remaining - len(prefix)]
                rendered = prefix + line
                size += len(rendered) + bool(excerpt)
                excerpt.append(rendered)
            next_start = start + len(excerpt)
            return dict(
                path=path,
                total_lines=len(body),
                excerpt="\n".join(excerpt),
                next_start=next_start if next_start <= len(body) else None,
            )
        if self.is_reference(path):
            raise ValueError("Reference source is read-only")
        if self.candidate.access(path) != "editable":
            raise ValueError("File is outside the editable workspace")
        if op == "diff":
            if path not in self.pending:
                return dict(path=path, diff="")
            original = self.candidate.read_bytes(path) if path in self.initial else b""
            revised = self.pending[path] or b""
            lines = unified_diff(
                original.decode().splitlines(), revised.decode().splitlines(), n=limits["diff_context_lines"]
            )
            excerpt = []
            for line in lines:
                excerpt.append(line[: limits["line_chars"]])
                if len(excerpt) == limits["diff_max_lines"]:
                    break
            return dict(path=path, diff="\n".join(excerpt)[: limits["diff_chars"]])
        if op == "delete":
            self.read(path)
            self.pending[path] = None
        elif op == "create":
            if self._is_reference_ancestor(path):
                raise ValueError("Reference source collides with the new candidate path")
            text = action["text"]
            max_chars = limits["edit_field_chars"]
            if path in self.paths() or not isinstance(text, str) or len(text) > max_chars:
                raise ValueError(f"create requires a new path and at most {max_chars} characters")
            self.pending[path] = text.encode("utf-8")
        elif op == "patch":
            old, new = action["old"], action["new"]
            valid_text = isinstance(old, str) and isinstance(new, str)
            max_chars = limits["edit_field_chars"]
            if not valid_text or not old or max(len(old), len(new)) > max_chars:
                raise ValueError(f"patch requires nonempty old text and at most {max_chars} characters per field")
            body = self.read(path)
            # Match line endings shown by read without rewriting the rest of the file.
            without_crlf = body.replace("\r\n", "")
            if without_crlf != body and "\n" not in without_crlf and "\r" not in without_crlf:
                old = old.replace("\r\n", "\n").replace("\n", "\r\n")
                new = new.replace("\r\n", "\n").replace("\n", "\r\n")
            elif "\r" not in body and "\n" in body:
                old = old.replace("\r\n", "\n")
                new = new.replace("\r\n", "\n")
            start = body.find(old)
            if start < 0 or body.find(old, start + 1) >= 0:
                raise ValueError("old text must match exactly once")
            self.pending[path] = body.replace(old, new, 1).encode("utf-8")
        else:
            raise ValueError("Unknown workspace action")
        return dict(path=path, operation=op)

    def changes(self):
        return {
            path: content
            for path, content in self.pending.items()
            if content != (self.candidate.read_bytes(path) if path in self.initial else None)
        }


def edit_workspace(candidate, ctx, prompt, max_rounds, *, limits=None, manifest_parser=None):
    editor = WorkspaceEditor(candidate, limits=limits)
    return run_workspace_turns(
        editor, ctx, prompt, max_rounds, operation="workspace_turn", manifest_parser=manifest_parser
    )


def _fit_receipt(result, action, limit):
    rendered = json.dumps(result, ensure_ascii=False)
    if len(rendered) <= limit:
        return rendered
    field = {"read": "excerpt", "list": "paths", "search": "matches", "diff": "diff"}.get(action["op"])
    if field is None:
        # The Worker already supplied the path. Preserve a successful mutation acknowledgement.
        return json.dumps(dict(operation=result["operation"]))
    value = result[field]
    if field == "excerpt":
        value = value.splitlines()
    start = action.get("start", 1)
    while len(value) > 1:
        value = value[: len(value) // 2]
        result[field] = value
        if field == "excerpt":
            # Advance only over the lines included in the receipt.
            result.update(excerpt="\n".join(value), next_start=start + len(value))
        elif field == "matches":
            result["limited"] = True
        elif field == "diff":
            result["truncated"] = True
        rendered = json.dumps(result, ensure_ascii=False)
        if len(rendered) <= limit:
            return rendered
    raise ValueError(WORKSPACE_RECEIPT_LIMIT_ERROR)


def run_workspace_turns(editor, ctx, prompt, max_rounds, *, operation, manifest_parser=None):
    """Return a final reply and staged edits, or record a rejected manifest and return no delivery."""
    limits = editor.limits
    state = {}
    reads = {}
    reference_results = set()
    manifest_problem = None
    for index in range(max_rounds):
        remaining = max_rounds - index - 1
        inventory = [path for path in editor.paths() if not editor.is_reference(path)]
        step = json.dumps(
            dict(
                round=index + 1,
                remaining=remaining,
                inventory=inventory[: limits["inventory_paths"]],
                read_progress=reads,
                next_step=WORKSPACE_CONTINUE if remaining else WORKSPACE_FINALIZE,
                **state,
            ),
            ensure_ascii=False,
        )
        output, _ = invoke_worker(
            ctx,
            f"ahe-workspace-round-{index}",
            operation=operation,
            instruction=prompt + WORKSPACE_STATE_HEADER + step,
            require_native=True,
            omit_files=True,
        )
        # A manifest may accompany actions. A read from those actions is not
        # evidence the Worker has seen until a later turn receives its excerpt.
        editor.delivered_reference_reads.update(reference_results)
        try:
            reply = json.loads(output)
            if not isinstance(reply, dict):
                raise ValueError("Expected a JSON object")
            manifest = reply.get("manifest")
            action_failed = False
            if "actions" in reply or not isinstance(manifest, dict):
                actions = reply["actions"]
                if not isinstance(actions, list) or not 1 <= len(actions) <= MAX_WORKSPACE_ACTIONS:
                    raise ValueError("Invalid number of workspace actions")
                results = []
                reference_results = set()
                for action in actions:
                    try:
                        result = editor.act(action)
                        rendered = _fit_receipt(result, action, limits["result_chars"])
                        if action["op"] == "read":
                            path = result["path"]
                            if path in editor.reference_files and result["excerpt"]:
                                reference_results.add(path)
                            if path in reads or len(reads) < limits["tracked_reads"]:
                                reads[path] = result["next_start"]
                    except (ValueError, TypeError, KeyError) as exc:
                        rendered = json.dumps(dict(error=str(exc)[: limits["error_chars"]]), ensure_ascii=False)
                        if len(rendered) > limits["result_chars"]:
                            rendered = json.dumps(dict(error=WORKSPACE_RECEIPT_LIMIT_ERROR))
                        action_failed = True
                    results.append(rendered)
                state = dict(
                    note=str(reply.get("note") or state.get("note", ""))[: limits["note_chars"]],
                    changed_paths=sorted(editor.changes()),
                    results=results,
                )
            if isinstance(manifest, dict) and not action_failed:
                output = json.dumps(manifest, ensure_ascii=False)
                if manifest_parser is not None:
                    manifest_parser(output)
                return output, editor.changes()
        except ManifestError as exc:
            manifest_problem = str(exc)
            state.update(
                error=f"Correct the rejected manifest. {manifest_problem[: limits['error_chars']]}",
                changed_paths=sorted(editor.changes()),
            )
        except (ValueError, TypeError, KeyError, RecursionError):
            # Each Worker call starts with only this state. Keep the last usable
            # tool results so a malformed reply does not discard its source excerpt.
            state.update(error=WORKSPACE_INVALID_REPLY, changed_paths=sorted(editor.changes()))
    if manifest_problem is not None:
        decline = dict(problem=manifest_problem)
        if not editor.changes():
            decline = dict(
                problem="the harness was left unchanged",
                attempt_reason=f"The editor delivered no changes and an invalid manifest ({manifest_problem}).",
            )
        record_decline(ctx, **decline)
        return None, {}
    return "", {}

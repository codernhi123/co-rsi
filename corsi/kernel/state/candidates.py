# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Attempt tree reconstructed from committed archive facts, including failed proposals."""

import copy
import json

from corsi.kernel.dispatch.worker import decode
from corsi.substrate.storage._archive_storage import read_regular


class CandidateTree:
    """A read-only projection; the archive remains the persistence authority.

    Nodes identify attempts, not content hashes: identical candidates, failures
    and no-change attempts must remain distinct search observations.
    """

    def __init__(self, archive, *, events=None):
        self.events = (
            list(events)
            if events is not None
            else [r["event"] for r in archive.history() if r["event"].get("metadata", {}).get("invocation") != "manual"]
        )
        self.nodes = {}
        roots = [
            e["snapshot"]["snapshot_id"]
            for e in self.events
            if e["kind"] == "snapshot_recorded" and "attempt_id" not in e
        ]
        self.root_id = roots[0] if roots else None
        self.nodes["root"] = dict(
            node_id="root",
            attempt_id=None,
            parent_node_id=None,
            parent_snapshot_id=None,
            snapshot_id=self.root_id,
            status="root",
            evaluations=[],
            record_ids=[],
            artifacts=[],
            stages={},
            call_schema_version=1,
            calls=[],
        )
        self.inherited_tree_nodes = set()
        inherited_tree = False
        for event in self.events:
            # The inherited nodes keep evaluations attached to their original attempts.
            inherited = inherited_tree or event.get("attempt_id") in self.inherited_tree_nodes
            if inherited and event["kind"] == "evaluation_recorded":
                if event.get("metadata", {}).get("imported_from"):
                    continue
            if event["kind"] == "checkpoint_imported" and event.get("artifacts"):
                method = event["metadata"].get("method")
                inherited_tree = method == "tree_exploration"
                inherited_lineage = inherited_tree or method == "opro"
                path = event["artifacts"][0]["path"]
                for node in json.loads(read_regular(archive.directory, path)):
                    if node["node_id"] == "root" and not inherited_tree:
                        continue
                    if inherited_lineage:
                        self.inherited_tree_nodes.add(node["node_id"])
                    self.nodes[node["node_id"]] = dict(
                        node,
                        record_ids=[],
                        artifacts=[],
                        stages={},
                        calls=[],
                        call_schema_version=1,
                    )
            attempt = event.get("attempt_id")
            if attempt is None and event["kind"] == "runtime_recorded":
                key = event.get("metadata", {}).get("key", "")
                attempt = key.split(":", 1)[0] if key.startswith("attempt-") else None
            if attempt is None:
                if event["kind"] == "version_promoted":
                    for node in self.nodes.values():
                        if node["snapshot_id"] == event["snapshot"]["snapshot_id"]:
                            node["promoted"] = True
                            break
                if event["kind"] == "evaluation_recorded" and event["snapshot"]["snapshot_id"] == self.root_id:
                    self._evaluation(self.nodes["root"], event)
                continue
            node = self.nodes.setdefault(
                attempt,
                dict(
                    node_id=attempt,
                    attempt_id=attempt,
                    parent_node_id=None,
                    parent_snapshot_id=None,
                    snapshot_id=None,
                    status="running",
                    evaluations=[],
                    record_ids=[],
                    artifacts=[],
                    stages={},
                    call_schema_version=1,
                    calls=[],
                ),
            )
            if event.get("metadata", {}).get("evolution_round") is not None:
                node["evolution_round"] = event["metadata"]["evolution_round"]
            if event.get("metadata", {}).get("control"):
                node["control"] = True
            node["record_ids"].append(event["record_id"])
            node["artifacts"].extend(event.get("artifacts", []))
            if event["kind"] == "runtime_recorded" and event.get("metadata", {}).get("key") == f"{attempt}:batch":
                ref = event["artifacts"][0]
                node.update(json.loads(read_regular(archive.directory, ref["path"])))
            if event["kind"] == "attempt_started":
                if "parent" in event:
                    node["parent_snapshot_id"] = event["parent"]["snapshot_id"]
                if "round" in event.get("metadata", {}):
                    node["round"] = event["metadata"]["round"]
            if event["kind"] == "runtime_recorded" and event.get("metadata", {}).get("key") == f"{attempt}:parent":
                ref = event["artifacts"][0]
                node["parent_snapshot_id"] = json.loads(read_regular(archive.directory, ref["path"]))["snapshot_id"]
            if event["kind"] in ("stage_result", "call_result"):
                metadata = event.get("metadata", {})
                stage = event["stage"] if event["kind"] == "stage_result" else metadata.get("stage", "")
                role = metadata.get("role", stage)
                if role:
                    node["stages"][role] = event["record_id"]
                default_step = (
                    event["record_id"]
                    .removesuffix(":stage-result")
                    .removesuffix(":stage-failure")
                    .removesuffix(":call-result")
                )
                step_id = metadata.get("step_id", default_step)
                call = next((item for item in node["calls"] if item["step_id"] == step_id), None)
                if call is None:
                    call = dict(step_id=step_id)
                    node["calls"].append(call)
                new_artifacts = event.get("artifacts", [])
                call.update(
                    stage=stage,
                    role=role,
                    status=event["status"],
                    record_id=event["record_id"],
                )
                if new_artifacts or "artifacts" not in call:
                    call["artifacts"] = new_artifacts
                if event["status"] == "completed" and event["kind"] == "stage_result" and stage in (
                    "select",
                    "diagnose",
                    "optimize",
                ):
                    ref = event["artifacts"][0]
                    fact = json.loads(read_regular(archive.directory, ref["path"]))
                    value = decode(fact["value"])
                    if stage == "select":
                        if hasattr(value, "parent_ids"):
                            node["selected_parents"] = list(value.parent_ids)
                            call["selected_parents"] = list(value.parent_ids)
                        else:
                            node["parent_snapshot_id"] = value.parent_id
                            call["parent_snapshot_id"] = value.parent_id
                    elif stage == "diagnose":
                        text = getattr(value, "summary", None)
                        if text is None:
                            text = getattr(value, "instruction", "")
                        node["direction"] = str(text)[:4000]
                    else:
                        node["snapshot_id"] = value["snapshot_id"]
                        call["snapshot_id"] = value["snapshot_id"]
                elif event["status"] == "completed" and event["kind"] == "call_result":
                    if metadata.get("op_kind") == "edit" and "snapshot_id" in metadata:
                        call["snapshot_id"] = metadata["snapshot_id"]
            if event["kind"] == "snapshot_recorded":
                node["snapshot_id"] = event["snapshot"]["snapshot_id"]
                if "generation" in event:
                    node["generation"] = event["generation"]
                    node["parent_snapshot_id"] = event["generation"]["edit_base"]["snapshot_id"]
                elif node["parent_snapshot_id"] is None:
                    node["parent_snapshot_id"] = archive.load_snapshot(event["snapshot"]).parent_id
            if event["kind"] == "attempt_finished":
                node.update(status=event["status"], reason=event["reason"])
                if "evaluation_refs" in event:
                    node["decision_evaluations"] = event["evaluation_refs"]
                if "search_decision" in event:
                    node["search_decision"] = event["search_decision"]
                node["parent_snapshot_id"] = event.get("parent", {}).get("snapshot_id", node["parent_snapshot_id"])
                node["snapshot_id"] = event.get("candidate", {}).get("snapshot_id", node["snapshot_id"])
            if event["kind"] == "evaluation_recorded":
                self._evaluation(node, event)
        producers = {self.root_id: "root"} if self.root_id else {}
        for node in self.nodes.values():
            if node["snapshot_id"] is not None:
                producers.setdefault(node["snapshot_id"], node["node_id"])
        for node in self.nodes.values():
            for call in node["calls"]:
                if call.get("snapshot_id") is not None:
                    producers.setdefault(call["snapshot_id"], node["node_id"])
        for node in self.nodes.values():
            parent = node["parent_snapshot_id"]
            if parent is not None:
                node["parent_node_id"] = producers.get(parent)
                if node["snapshot_id"] is not None and hasattr(archive, "run_id"):
                    node.setdefault(
                        "generation",
                        dict(
                            edit_base=dict(run_id=archive.run_id, snapshot_id=parent),
                            additional_sources=[],
                            reference_evaluations=[],
                        ),
                    )

    @staticmethod
    def _evaluation(node, event):
        if event["purpose"] not in ("train", "val"):
            return
        node["evaluations"].append(
            dict(
                evaluation_id=event["evaluation_id"],
                snapshot_id=event["snapshot"]["snapshot_id"],
                purpose=event["purpose"],
                complete=event.get("metadata", {}).get("complete", False),
                metrics=event.get("metrics", {}),
                conditions=event.get("conditions"),
            )
        )

    def resolve(self, anchor):
        if anchor in self.nodes:
            return anchor
        matches = [n["node_id"] for n in self.nodes.values() if n["snapshot_id"] == anchor]
        if not matches:
            raise ValueError("Unknown candidate anchor")
        return matches[0]  # deterministic first-producing attempt for snapshot aliases

    def committed_nodes(self):
        """Preserve the original order of observations that may guide future selection."""
        prefix, suffix = "evolution-round:", ":commit"
        committed = set()
        for event in self.events:
            if event["kind"] != "runtime_recorded":
                continue
            key = event.get("metadata", {}).get("key", "")
            if key.startswith(prefix) and key.endswith(suffix):
                committed.add(key.removeprefix(prefix).removesuffix(suffix))

        nodes = []
        for node in self.nodes.values():
            if node.get("control"):
                continue
            round_id = node.get("evolution_round")
            if not round_id or round_id in committed or node["node_id"] in self.inherited_tree_nodes:
                nodes.append(node)
        return nodes

    def summary(
        self,
        *,
        primary_metric=None,
        eligible_ids=(),
        committed_only=True,
        score_split="val",
        score_conditions=None,
        selected_evaluation=None,
    ):
        """Project public search evidence for selection, with pending rounds opt-in."""
        nodes = (
            self.committed_nodes()
            if committed_only
            else [node for node in self.nodes.values() if not node.get("control")]
        )
        children = {n["node_id"]: [] for n in nodes}
        for node in nodes:
            if node["parent_node_id"] in children:
                children[node["parent_node_id"]].append(node)
        by_id = {n["node_id"]: n for n in nodes}
        scores = {}
        for node in nodes:
            score = None
            preferred = [row for row in node["evaluations"] if row["evaluation_id"] == selected_evaluation]
            for evaluation in preferred or reversed(node["evaluations"]):
                if evaluation["snapshot_id"] != node["snapshot_id"] or evaluation["purpose"] != score_split:
                    continue
                if (
                    score_conditions is not None
                    and (evaluation.get("conditions") or {}).get("task_set_id") != score_conditions
                ):
                    continue
                if evaluation["complete"]:
                    score = evaluation["metrics"].get(primary_metric)
                    break
            scores[node["node_id"]] = score
        result = []
        for node in nodes:
            cursor, seen = node, set()
            while cursor.get("parent_node_id") in by_id:
                if cursor["node_id"] in seen:
                    raise ValueError("Candidate ancestry contains a cycle")
                seen.add(cursor["node_id"])
                cursor = by_id.get(cursor["parent_node_id"])
            relatives = children.get(node["node_id"], [])
            score = scores.get(node["node_id"])
            parent_score = scores.get(node["parent_node_id"])
            result.append(
                dict(
                    node_id=node["node_id"],
                    snapshot_id=node["snapshot_id"],
                    parent_snapshot_id=node["parent_snapshot_id"],
                    parent_node_id=node["parent_node_id"],
                    status=node["status"],
                    eligible=node["snapshot_id"] in eligible_ids,
                    direction=node.get("direction"),
                    selection_reason=node.get("selection_reason"),
                    evolution_round=node.get("evolution_round"),
                    slot=node.get("slot"),
                    depth=len(seen),
                    children_count=len(relatives),
                    visits=len(relatives),
                    failed_children=sum(n["status"] in ("failed", "rejected_filter") for n in relatives),
                    score=score,
                    improvement=(
                        score - parent_score
                        if type(score) in (int, float) and type(parent_score) in (int, float)
                        else None
                    ),
                    **{
                        key: node[key]
                        for key in ("generation", "decision_evaluations", "search_decision")
                        if key in node
                    },
                    evaluations=[
                        dict(
                            evaluation_id=e["evaluation_id"],
                            snapshot_id=e["snapshot_id"],
                            purpose=e["purpose"],
                            complete=e["complete"],
                            metrics=e["metrics"],
                        )
                        for e in node["evaluations"]
                    ],
                )
            )
        import hashlib

        revision = hashlib.sha256(json.dumps(result, sort_keys=True, allow_nan=False).encode()).hexdigest()
        return dict(
            schema_version=1,
            revision=revision,
            root_snapshot_id=self.root_id,
            primary_metric=primary_metric,
            nodes=result,
        )

    def query(self, *, scope="all", anchor=None, status=None):
        """Return chronological nodes; ancestors excludes anchor, siblings includes it."""
        if scope not in ("all", "ancestors", "successful", "parent_and_siblings"):
            raise ValueError("Unknown candidate scope")
        selected = list(self.nodes)
        if scope in ("ancestors", "parent_and_siblings"):
            if anchor is None:
                raise ValueError("This candidate scope requires an anchor")
            key = self.resolve(anchor)
            parent = self.nodes[key]["parent_node_id"]
            if scope == "ancestors":
                selected = []
                while parent is not None:
                    selected.append(parent)
                    parent = self.nodes[parent]["parent_node_id"]
            else:
                selected = [
                    k
                    for k, n in self.nodes.items()
                    if k == key or (parent is not None and n["parent_node_id"] == parent)
                ]
        if scope == "successful":
            successful = []
            for node_key in selected:
                if node_key == "root":
                    continue
                node = self.nodes[node_key]
                if node["status"] == "promoted" or node.get("promoted", False):
                    successful.append(node_key)
            selected = successful
        keys = set(selected)
        return copy.deepcopy(
            [n for k, n in self.nodes.items() if k in keys and (status is None or n["status"] == status)]
        )

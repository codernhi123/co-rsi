# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Sampling and widening for HGM's binary-evidence tree."""


def evidence(node):
    return [score for score in node["observations"].values() if score is not None]


def clade_counts(nodes, own_cap):
    descendants, counts = {}, {}
    # Attempt keys increase along each edge; journal serialization sorts mappings.
    for key in (*sorted((key for key in nodes if key != "root"), reverse=True), "root"):
        scores = evidence(nodes[key])
        wins = sum(scores)
        size = len(scores)
        child_wins, child_size = descendants.get(key, (0, 0))
        weight = own_cap / size if size > own_cap else 1
        counts[key] = child_wins + wins * weight, child_size - child_wins + (size - wins) * weight
        parent = nodes[key]["parent"]
        if parent is not None:
            parent_wins, parent_size = descendants.get(parent, (0, 0))
            descendants[parent] = parent_wins + child_wins + wins, parent_size + child_size + size
    return counts


def expansion_parent(nodes, rng, own_cap):
    counts = clade_counts(nodes, own_cap)
    eligible = [key for key, node in nodes.items() if 1 in evidence(node)]
    return max(eligible, key=lambda key: rng.betavariate(1 + counts[key][0], 1 + counts[key][1]), default=None)


def evaluation_pair(nodes, task_ids, rng, random_level):
    available = {
        key: [task for task in task_ids if task not in node["observations"]]
        for key, node in nodes.items()
    }

    def draw(key):
        scores = evidence(nodes[key])
        wins = sum(scores)
        return rng.betavariate(1 + wins, 1 + len(scores) - wins)

    key = max((key for key, tasks in available.items() if tasks), key=draw, default=None)
    if key is None:
        return None
    tasks = available.get(key)
    if not tasks:
        return None
    return key, rng.choice(tasks) if rng.random() < random_level else tasks[0]


def final_rank(node):
    scores = evidence(node)
    return (1 + sum(scores)) / (2 + len(scores)), len(scores)

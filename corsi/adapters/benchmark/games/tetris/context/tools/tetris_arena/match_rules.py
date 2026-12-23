"""Tetris match settings and terminal standings."""

LANES = {
    "expectimax": "Build a chance-node lookahead based on possible future pieces.",
    "monte-carlo": "Use bounded rollouts with common future piece and garbage samples.",
    "tactics": "Use a tactical state machine with distinct placement modes.",
    "adaptive": "Adapt tactics to observable opponents and incoming garbage using per-match state.",
    "distillation": "Explore a compact policy that approximates a search teacher.",
    "self-play": "Explore policy learning from local arena outcomes and match history.",
}
RULES = {"maxTicks": 18000, "decisionMs": 100, "bedrockMs": 10000}


def standings(end, eliminations, winner):
    if type(end) is not int or not 0 <= end <= RULES["maxTicks"]:
        raise ValueError("Invalid terminal tick")
    if any(t is not None and (type(t) is not int or not 0 <= t <= end) for t in eliminations.values()):
        raise ValueError("Invalid elimination tick")
    if winner is not None and (winner not in eliminations or eliminations[winner] is not None):
        raise ValueError("Invalid winner")
    result = {}
    for player, eliminated in eliminations.items():
        # A real winner outranks surviving players at the safety cap.
        category = (2, end) if player == winner else ((1, end) if eliminated is None else (0, eliminated))
        result[player] = {"survival_ticks": end if eliminated is None else eliminated, "category": category}
    for row in result.values():
        key = row["category"]
        row["rank"] = (
            1
            + sum(p["category"] > key for p in result.values())
            + (sum(p["category"] == key for p in result.values()) - 1) / 2
        )
    for row in result.values():
        del row["category"]
    return result

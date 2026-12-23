"""Shared final-Test and spectator policy for Game-based runs."""


def selected_game(directory, result):
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

    selected = result.get("selected_version")
    if not selected:
        return False
    store = SnapshotStore(directory, FileRules(lambda _: True, "final-game-policy"), create=False)
    return "context/game.json" in store.load(selected).files


def showcase(directory, snapshot):
    from corsi.adapters.target.games.showcase import create
    from corsi.kernel.evaluation.evaluator import ExecutionUncertain

    try:
        return create(directory, snapshot, reuse=True)
    except ExecutionUncertain:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        return dict(status="failed", reason=str(exc))

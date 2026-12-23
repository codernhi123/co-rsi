"""Load the initial harness for a Werewolf seat."""

from pathlib import Path

from corsi.adapters.benchmark.games.werewolf.context.game.harness import load

SEED = Path(__file__).resolve().parents[1] / "seed"


def baseline(lane):
    return load(SEED / "agents" / lane["id"])

"""Kitchen practice tool exposed through the host-managed game service."""

from dataclasses import replace

from corsi.adapters.target.games.practice import PracticeTool


class KitchenPracticeTool(PracticeTool):
    spec = replace(
        PracticeTool.spec,
        description=(
            "Test your submitted policy in the configured Kitchen lineup. "
            "Returns team standing, sample observations from the requested seat "
            "and a private file with that seat's complete trace."
        ),
    )

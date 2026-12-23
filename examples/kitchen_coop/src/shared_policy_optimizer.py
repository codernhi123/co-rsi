"""Optimize a single policy shared by all four kitchen seats."""

from corsi.orchestration.operator.optimize.artifact import ArtifactAgent


class SelfPlayArtifactAgent(ArtifactAgent):
    # Practice receipts are private training evidence, not candidate changes.
    benchmark_tools_for_filter = False

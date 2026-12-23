# CO-RSI game interface (`corsi-game/1`)

Read `context/ACTION_GUIDE.md`, `context/LOCAL_RULES.md` and `context/OBJECTIVE.md`. The guide explains required action preconditions and failure feedback.
Inspect `context/game.json` for player IDs, policy paths, observation/action spaces and practice limits.
Implement synchronous `act(observation, actionSpace)` (export `act` in ES modules). Return
`{action: gameAction}`; movement, use, picking, dropping and signals follow the action schema.
Observations contain only player-visible state. Do not change readonly rules or engine files.

Inspect: `python context/probe.py --describe`
Test: `python context/probe.py --output <new-directory> --seed 17 --seat 0`
Use `--policy <declared-policy-path>` if several policies are visible. Full-game submission checks
must follow your objective; short probes are useful for debugging but do not replace them.

`practice.json` records completeness, role, seed, standing, your observation/action decisions and
process lifecycle. Private practice does not expose opponent sources or spectator replays.
Seed 17 is public development data; formal Validation/Test seeds are forbidden for tuning.
Each round starts a fresh isolated Worker with readonly own history. Save training code and weights
under your owned player directory and temporary work under your own TMPDIR.

Submit `agents/<role>/metadata.json` with `{"display_name":"actual algorithm name"}` alongside the
policy. Update the label when the algorithm changes; formal player IDs and score keys remain stable.

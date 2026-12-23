# Configure multi-agent games

Use this guide to replace a starting policy, choose fixed worlds for evaluation, or inspect archived matches in Tank, Tetris, Kitchen and Werewolf.

## Prerequisites

Prepare the game runtime, including Node or the Werewolf backend, and any model credentials. Follow the setup instructions for [Tank](../../../../examples/tank_arena/README.md), [Tetris](../../../../examples/tetris_group/README.md), [Kitchen](../../../../examples/kitchen_coop/README.md) or [Werewolf](../../../../examples/werewolf_arena/README.md).

## Prepare policies and game resources

Tank, Tetris and Werewolf take players from `target.source` and game resources from `target.context`. The official resources live in `corsi/adapters/benchmark/games/<game>/context/`. Preparation combines both into one snapshot. Kitchen includes its own `context/` under `target.source`. Keep the original player paths when replacing policies and mark game resources read-only. Resume uses the captured snapshot.

Declare the players, policy paths, observations and action space in `context/game.json` using `corsi-game/1`. JavaScript policies implement `act(observation, actionSpace)` and return `{action: gameAction}`. Werewolf uses a native Harness with text decisions.

Read `context/GAME_API.md`, the rules and the objective. Kitchen also provides `context/ACTION_GUIDE.md`. In an exported workspace, run `python context/probe.py --describe` to inspect the interface. Use `--output <new-directory> --seed 17` for a trial. See the Werewolf example for short matches.

## Set fixed evaluation worlds

Give each split a nonempty list of unique seeds. The lists must be disjoint. Preparation freezes Validation and Test.

```yaml
evaluation:
  benchmark:
    use: kitchen
    variant: team
    config:
      seed_sets:
        train: [17]
        val: [101, 211, 307]
        test: [1009]
```

| Default group recipe | Validation worlds / matches | Test worlds / matches |
| --- | --- | --- |
| Tank, 4 seats | 3 / 12 | 3 / 12 |
| Tetris, 6 seats | 3 / 18 | 3 / 18 |
| Kitchen, 4 seats | 3 / 12 | 1 / 4 |
| Werewolf, 1 cohort of 6 | 1 / 6 | 1 / 6 |

Tank, Tetris and Kitchen use Validation seeds 101, 211 and 307. Tank and Tetris use Test seeds 1009, 2017 and 3011. Kitchen uses 1009 and also offers a single-policy control. Werewolf uses 101 and 1009 respectively and supports configurable cohorts.

Seed 17 is public development data. Use held-out worlds for reporting. The task seed determines the world. The separate `evaluation_seed: 17` fixes the seat schedule across rounds.

Group evolution freezes teammates within a round and compares each replacement with its own parent. Accepting several replacements can reduce the combined score. Validation determines admission. The standard Recipe and Experiment entry points run Test on the final selection only.

## Practice privately

The official Tank and Tetris JiuwenSwarm workers can call `benchmark_practice` with policy source, seed, seat and a tick limit. Training scripts can use `corsi.adapters.target.games.client.practice`. Each role has 32 requests per round by default, charged on receipt. The service suggests `17001 + round_index` and rejects official Validation and Test seeds.

Practice uses frozen opponents. Each worker sees its own observations, actions, outcome and lifecycle. The tool returns a summary and samples, with the full trace in a private file. Managed evaluation scores the policy separately. Werewolf uses `context/worker.json` for short trials and full rules with seat rotation for scoring.

## Read results and replays

Validation and Test retain scores, identities, rules, seeds, lifecycle and usage. Training keeps learning traces. A separate showcase uses a persisted random seed and `purpose=showcase`. Opening RSI Lab reads the selected snapshot's replay without starting a match.

The schema 2 manifest records the size and SHA-256 of `game-rollouts/<snapshot>/<execution>/replay.json.gz`. HTML is generated on demand. Schema 1 replays remain readable. Each worker receives its three latest full attempts and practices plus a summary of all attempts.

RSI Lab shows team scores for cooperative games and per-agent Validation curves for group evolution. Train and Test appear on metric cards. Pending Test scores remain pending. Usage combines framework and native records without duplicates. Local matches report zero model calls. Werewolf reports actual usage, marking incomplete data when needed.

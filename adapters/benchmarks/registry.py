"""Official Benchmark names, variants and implementation references."""

from corsi.adapters.benchmarks.registration import Registration

BENCHMARKS = {
    "automationbench": Registration(
        "adapters.benchmarks.automationbench.benchmark",
        "AutomationBench",
        "interactive_env",
    ),
    "alfworld": Registration(
        "adapters.benchmarks.alfworld.benchmark",
        "ALFWorldBenchmark",
        "interactive_env",
        dataset="adapters.benchmarks.alfworld.data:DATASET",
    ),
    "polyglot": Registration(
        "adapters.benchmarks.polyglot.benchmark",
        "PolyglotBenchmark",
        "text",
        dataset="adapters.benchmarks.polyglot.data:DATASET",
    ),
    "spreadsheetbench": Registration(
        "adapters.benchmarks.spreadsheetbench.benchmark",
        "SpreadsheetBench",
        "text",
        dataset="adapters.benchmarks.spreadsheetbench.data:DATASET",
    ),
    "appworld": Registration(
        "adapters.benchmarks.appworld.benchmark",
        "AppWorldBenchmark",
        "interactive_env",
        dataset="adapters.benchmarks.appworld.data:DATASET",
    ),
    "configured": Registration("adapters.benchmarks.configured.benchmark", "ConfiguredBenchmark"),
    "hello_world": Registration(
        "adapters.benchmarks.hello_world.benchmark",
        "HelloWorld",
        "text",
        dataset="adapters.benchmarks.hello_world.benchmark:HelloWorld",
    ),
    "aime": Registration(
        "adapters.benchmarks.aime.benchmark",
        "AIME",
        "text",
        dataset="adapters.benchmarks.aime.data:DATASET",
    ),
    "searchqa": {
        "skillopt-hard-f1": Registration(
            "adapters.benchmarks.searchqa.benchmark",
            "SearchQA",
            "text",
            dataset="adapters.benchmarks.searchqa.data:SKILLOPT_DATASET",
        ),
        "text-em-f1": Registration(
            "adapters.benchmarks.searchqa.benchmark",
            "SearchQAText",
            "text",
            dataset="adapters.benchmarks.searchqa.data:TEXT_DATASET",
        ),
    },
    "swebench": Registration(
        "adapters.benchmarks.swebench.benchmark",
        "SWEBench",
        "repository_patch",
        dataset="adapters.benchmarks.swebench.data:SWEBENCH",
    ),
    "tau_bench": Registration("adapters.benchmarks.tau_bench.benchmark", "TauBench"),
    "terminal_bench_2": Registration("adapters.benchmarks.terminal_bench.benchmark", "TerminalBench2"),
    "harbor": Registration("adapters.benchmarks.harbor.benchmark", "HarborBenchmark"),
    "cannbench": {
        variant: Registration(
            "adapters.benchmarks.cannbench.benchmark",
            "CannBench",
            fixed_options=(("variant", variant),),
        )
        for variant in ("operator-split", "fixed-operator")
    },
    "jev": Registration(
        "adapters.benchmarks.jevbench.benchmark",
        "HarnessAndDataJevBenchmark",
    ),
    "paper": Registration("adapters.benchmarks.paper.benchmark", "PaperJudgeBenchmark"),
    "kitchen": {
        "team": Registration("adapters.benchmarks.games.kitchen.benchmark", "Benchmark"),
        "self-play": Registration("adapters.benchmarks.games.kitchen.benchmark", "SelfPlayBenchmark"),
    },
    "tank": Registration("adapters.benchmarks.games.tank.benchmark", "Benchmark"),
    "tetris": Registration("adapters.benchmarks.games.tetris.benchmark", "Benchmark"),
    "werewolf": Registration("adapters.benchmarks.games.werewolf.benchmark", "Benchmark"),
}

for _name, _class in (
    ("hotpotqa", "HotpotQA"),
    ("nq", "NaturalQuestions"),
    ("triviaqa", "TriviaQA"),
    ("musique", "MuSiQue"),
):
    BENCHMARKS[_name] = Registration(
        f"adapters.benchmarks.{_name}.benchmark",
        _class,
        "text",
        dataset=f"adapters.benchmarks.{_name}.data:DATASET",
    )

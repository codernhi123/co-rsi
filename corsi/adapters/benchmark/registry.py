"""Official Benchmark names, variants and implementation references."""

from corsi.adapters.benchmark.registration import Registration

BENCHMARKS = {
    "workbuddy_office": {
        "composite": Registration(
            "corsi.adapters.benchmark.workbuddy_office.benchmark",
            "CompositeOffice",
            "sandbox_artifacts",
            dataset="corsi.adapters.benchmark.workbuddy_office.dataset:COMPOSITE_DATASET",
        ),
        "rule": Registration(
            "corsi.adapters.benchmark.workbuddy_office.benchmark",
            "RuleOffice",
            "sandbox_artifacts",
            dataset="corsi.adapters.benchmark.workbuddy_office.dataset:DATASET",
        ),
    },
    "webarena_verified": Registration(
        "corsi.adapters.benchmark.webarena_verified.benchmark",
        "WebArenaVerifiedBenchmark",
        "interactive_env",
    ),
    "alfworld": Registration(
        "corsi.adapters.benchmark.alfworld.benchmark",
        "ALFWorldBenchmark",
        "interactive_env",
        dataset="corsi.adapters.benchmark.alfworld.data:DATASET",
    ),
    "scienceworld": Registration(
        "corsi.adapters.benchmark.scienceworld.benchmark",
        "ScienceWorldBenchmark",
        "interactive_env",
        dataset="corsi.adapters.benchmark.scienceworld.benchmark:ScienceWorldBenchmark",
    ),
    "polyglot": Registration(
        "corsi.adapters.benchmark.polyglot.benchmark",
        "PolyglotBenchmark",
        "text",
        dataset="corsi.adapters.benchmark.polyglot.data:DATASET",
    ),
    "spreadsheetbench": Registration(
        "corsi.adapters.benchmark.spreadsheetbench.benchmark",
        "SpreadsheetBench",
        "text",
        dataset="corsi.adapters.benchmark.spreadsheetbench.data:DATASET",
    ),
    "appworld": Registration(
        "corsi.adapters.benchmark.appworld.benchmark",
        "AppWorldBenchmark",
        "interactive_env",
        dataset="corsi.adapters.benchmark.appworld.data:DATASET",
    ),
    "hello_world": Registration(
        "corsi.adapters.benchmark.hello_world.benchmark",
        "HelloWorld",
        "text",
        dataset="corsi.adapters.benchmark.hello_world.benchmark:HelloWorld",
    ),
    "configured": Registration(
        "corsi.adapters.benchmark.configured.benchmark",
        "ConfiguredBenchmark",
    ),
    "hybrid": Registration(
        "corsi.adapters.benchmark.hybrid.benchmark",
        "HybridBenchmark",
    ),
    "personamem": Registration(
        "corsi.adapters.benchmark.personamem.benchmark",
        "PersonaMemBenchmark",
    ),
    "local_command": Registration(
        "corsi.adapters.benchmark.local_command.benchmark",
        "LocalCommandBenchmark",
    ),
    "aime": Registration(
        "corsi.adapters.benchmark.aime.benchmark",
        "AIME",
        "text",
        dataset="corsi.adapters.benchmark.aime.data:DATASET",
    ),
    "searchqa": {
        "skillopt-hard-f1": Registration(
            "corsi.adapters.benchmark.searchqa.benchmark",
            "SearchQA",
            "text",
            dataset="corsi.adapters.benchmark.searchqa.data:SKILLOPT_DATASET",
        ),
        "text-em-f1": Registration(
            "corsi.adapters.benchmark.searchqa.benchmark",
            "SearchQAText",
            "text",
            dataset="corsi.adapters.benchmark.searchqa.data:TEXT_DATASET",
        ),
    },
    "swebench": Registration(
        "corsi.adapters.benchmark.swebench.benchmark",
        "SWEBench",
        "repository_patch",
        dataset="corsi.adapters.benchmark.swebench.data:SWEBENCH",
    ),
    "terminal_bench_2": Registration(
        "corsi.adapters.benchmark.terminal_bench.benchmark", "TerminalBench2"
    ),
    "harbor": Registration("corsi.adapters.benchmark.harbor.benchmark", "HarborBenchmark"),
    "cannbench": {
        variant: Registration(
            "corsi.adapters.benchmark.cannbench.benchmark",
            "CannBench",
            fixed_options=(("variant", variant),),
        )
        for variant in ("operator-split", "fixed-operator")
    },
    "jev": Registration(
        "corsi.adapters.benchmark.jevbench.benchmark",
        "HarnessAndDataJevBenchmark",
    ),
    "paper": Registration("corsi.adapters.benchmark.paper.benchmark", "PaperJudgeBenchmark"),
    "kitchen": {
        "team": Registration("corsi.adapters.benchmark.games.kitchen.benchmark", "Benchmark"),
        "self-play": Registration("corsi.adapters.benchmark.games.kitchen.benchmark", "SelfPlayBenchmark"),
    },
    "tank": Registration("corsi.adapters.benchmark.games.tank.benchmark", "Benchmark"),
    "tetris": Registration("corsi.adapters.benchmark.games.tetris.benchmark", "Benchmark"),
    "werewolf": Registration("corsi.adapters.benchmark.games.werewolf.benchmark", "Benchmark"),
    "tau_bench": Registration("corsi.adapters.benchmark.tau_bench.benchmark", "TauBench"),
}

for _name, _class in (
    ("hotpotqa", "HotpotQA"),
    ("mbpp", "MBPP"),
    ("gpqa", "GPQA"),
    ("nq", "NaturalQuestions"),
    ("triviaqa", "TriviaQA"),
    ("musique", "MuSiQue"),
):
    BENCHMARKS[_name] = Registration(
        f"corsi.adapters.benchmark.{_name}.benchmark",
        _class,
        "text",
        dataset=f"corsi.adapters.benchmark.{_name}.data:DATASET",
    )

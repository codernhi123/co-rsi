"""Deterministic receipt fixture for real-process billing/recovery integration."""

from corsi.adapters.benchmark.configured.benchmark import ConfiguredBenchmark


class MeteredNative(ConfiguredBenchmark):
    def grade(self, task, result, *, timeout):
        out = super().grade(task, result, timeout=timeout)
        with (self.context.directory / "native-grade.log").open("a") as f:
            f.write(task.task_id + "\n")
        out["token_usage"] = dict(
            provider="fixture",
            model="native-model",
            complete=True,
            call_count=1,
            usage=dict(input_tokens=10, output_tokens=5, cache_read_tokens=0, cache_write_tokens=0),
        )
        return out

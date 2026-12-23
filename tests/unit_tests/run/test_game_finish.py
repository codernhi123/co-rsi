import pytest


def test_showcase_never_hides_uncertain_cleanup(monkeypatch, tmp_path):
    import importlib

    from corsi.adapters.target.games.finish import showcase

    module = importlib.import_module("corsi.adapters.target.games.showcase")
    from corsi.kernel.evaluation.evaluator import ExecutionUncertain

    def uncertain(*args, **kwargs):
        raise ExecutionUncertain("scope still active")

    monkeypatch.setattr(module, "create", uncertain)
    with pytest.raises(ExecutionUncertain):
        showcase(tmp_path, "a" * 64)

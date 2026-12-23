# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES, ROLES


def test_local_probe_exposes_records_without_native_session_storage(tmp_path, monkeypatch, capsys):
    import json
    import runpy
    from pathlib import Path

    from corsi.adapters.benchmark.games.werewolf.context.tools import match

    context = tmp_path / "context"
    context.mkdir()
    (context / "runtime.json").write_text(json.dumps(dict(decision_seconds=10, game_seconds=60)))
    created = []

    async def fake_match(request):
        output = Path(request["output"])
        created.append(output)
        (output / "private-session.json").write_text('{"session_id":"PRIVATE-NATIVE-ID"}')
        replay = dict(
            seed=1,
            roles=list(ROLES),
            lineup=LANES,
            winner="wolf",
            reason="fixture",
            events=[
                dict(
                    kind="decision",
                    visibility="public",
                    action=dict(target=4),
                    evidence=dict(session_id="PRIVATE-NATIVE-ID"),
                )
            ],
        )
        path = output / "replay.json"
        path.write_text(json.dumps(replay))
        agent = LANES[0]["id"]
        return dict(replay=str(path), winner="wolf", development_metrics={agent + ".development_score": 0.5})

    monkeypatch.setattr(match, "match", fake_match)
    monkeypatch.setenv("CORSI_ACTIVE_AGENT", LANES[0]["id"])
    monkeypatch.chdir(tmp_path)
    runpy.run_module("corsi.adapters.benchmark.games.werewolf.context.tools.probe", run_name="__main__")
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["training_record"]["events"][0]["action"] == dict(target=4)
    assert "PRIVATE-NATIVE-ID" not in output and "replay" not in result
    assert all(not path.exists() for path in created)

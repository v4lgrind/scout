import pytest

import test_pipeline
from fakes import FakeLB
from music_recommander import cli
from music_recommander.db import connect


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    for key, value in test_pipeline.ENV.items():
        monkeypatch.setenv(key, value)
    return tmp_path / "data"


def fake_build_deps(captured):
    def build(conn, settings, prompt_dir=None, model_override=None):
        captured.update(prompt_dir=prompt_dir, model_override=model_override)
        deps = test_pipeline.make_deps(conn)
        captured["lb"] = deps.lb
        return deps

    return build


def test_cli_eval_prints_rates(env, monkeypatch, capsys):
    captured = {}
    monkeypatch.setattr(cli, "build_deps", fake_build_deps(captured))

    code = cli.main(["eval", "--model", "other-model", "--prompts", "/tmp/prompts"])

    out = capsys.readouterr().out
    assert code == 0
    lines = dict(line.split(": ", 1) for line in out.strip().splitlines())
    assert list(lines) == [
        "proposals", "accepted", "valid_rate", "rejections", "fallbacks",
        "llm_calls", "rounds", "final_tracks", "status", "duration_s",
    ]
    assert lines["valid_rate"] == "78.1"
    assert lines["status"] == "success"
    assert lines["final_tracks"] == "50"
    assert captured["model_override"] == "other-model"
    assert str(captured["prompt_dir"]) == "/tmp/prompts"
    assert captured["lb"].write_calls() == []
    conn = connect(env / "app.db")
    assert conn.execute("SELECT trigger FROM runs").fetchone()[0] == "eval"


def test_cli_run_publishes(env, monkeypatch, capsys):
    captured = {}
    monkeypatch.setattr(cli, "build_deps", fake_build_deps(captured))

    assert cli.main(["run"]) == 0

    assert "status: success" in capsys.readouterr().out
    assert [c[0] for c in captured["lb"].write_calls()] == ["create_playlist"]


def test_cli_failed_run_exits_1(env, monkeypatch, capsys):
    def build(conn, settings, prompt_dir=None, model_override=None):
        return test_pipeline.make_deps(conn, lb=FakeLB(listens=[]))

    monkeypatch.setattr(cli, "build_deps", build)

    assert cli.main(["eval"]) == 1
    assert "status: failed" in capsys.readouterr().out


def test_cli_requires_configuration(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    for key in test_pipeline.ENV:
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(SystemExit, match="not configured"):
        cli.main(["run"])


def test_cli_run_closes_deps(env, monkeypatch):
    closed = []

    def build(conn, settings, prompt_dir=None, model_override=None):
        deps = test_pipeline.make_deps(conn)
        deps.close = lambda: closed.append(True)
        return deps

    monkeypatch.setattr(cli, "build_deps", build)
    cli.main(["run"])
    assert closed == [True]


class FakeScheduler:
    def __init__(self):
        self.events = []

    def start(self):
        self.events.append("start")

    def shutdown(self, wait=True):
        self.events.append("shutdown")


def test_cli_serve_starts_scheduler_and_web_app(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    for key in test_pipeline.ENV:
        monkeypatch.delenv(key, raising=False)  # serve must start even when unconfigured
    scheduler = FakeScheduler()
    built, served = {}, {}

    def build_scheduler(runner, settings):
        built["runner"] = runner
        return scheduler

    def run(app, host, port):
        assert scheduler.events == ["start"]
        served.update(app=app, host=host, port=port)

    monkeypatch.setattr(cli, "build_scheduler", build_scheduler)
    monkeypatch.setattr(cli.uvicorn, "run", run)

    assert cli.main(["serve", "--host", "127.0.0.1", "--port", "9999"]) == 0

    assert (served["host"], served["port"]) == ("127.0.0.1", 9999)
    state = served["app"].state
    assert state.runner is built["runner"] and state.scheduler is scheduler
    assert scheduler.events == ["start", "shutdown"]
    assert (tmp_path / "app.db").exists()
    assert not built["runner"].is_running()

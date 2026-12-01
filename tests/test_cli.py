import pytest

import test_pipeline
from fakes import FakeLB
from scout import cli
from scout.db import connect, migrate
from scout.pipeline import create_run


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
        "llm_calls", "llm_failed", "tool_calls", "rounds", "mb_unavailable", "lb_matched", "final_tracks", "status", "duration_s",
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


def _stale_run(conn_path):
    conn = connect(conn_path)
    migrate(conn)
    run_id = create_run(conn, "scheduled", 1, 100)
    conn.close()
    return run_id


def _status(conn_path, run_id):
    conn = connect(conn_path)
    try:
        return tuple(conn.execute("SELECT status, error FROM runs WHERE id = ?", (run_id,)).fetchone())
    finally:
        conn.close()


def test_cli_serve_fails_stale_runs_before_scheduler_starts(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    stale = _stale_run(tmp_path / "app.db")
    seen = {}

    def build_scheduler(runner, settings):
        seen["status"] = _status(tmp_path / "app.db", stale)
        return FakeScheduler()

    monkeypatch.setattr(cli, "build_scheduler", build_scheduler)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, host, port: None)
    assert cli.main(["serve"]) == 0
    assert seen["status"] == ("failed", "interrupted (process restarted)")


def test_cli_run_fails_stale_runs(env, monkeypatch, capsys):
    env.mkdir(parents=True)
    stale = _stale_run(env / "app.db")
    monkeypatch.setattr(cli, "build_deps", fake_build_deps({}))
    assert cli.main(["run"]) == 0
    assert _status(env / "app.db", stale) == ("failed", "interrupted (process restarted)")


def test_cli_prefetch_prints_counts(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "build_deps", fake_build_deps({}))

    assert cli.main(["prefetch"]) == 0

    lines = dict(line.split(": ", 1) for line in capsys.readouterr().out.strip().splitlines())
    assert list(lines) == ["synced", "artists", "errors", "purged"]
    assert lines["synced"] == "200" and lines["errors"] == "0"


def seed_recommendations(path, status="success"):
    conn = connect(path)
    migrate(conn)
    conn.execute("INSERT INTO runs (trigger, started_at, status) VALUES ('manual', 1, ?)", (status,))
    conn.commit()
    conn.close()


def run_count(path):
    return connect(path).execute("SELECT count(*) FROM runs").fetchone()[0]


def test_cli_reset_without_yes_deletes_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    seed_recommendations(tmp_path / "app.db")

    assert cli.main(["reset"]) == 1

    assert "--yes" in capsys.readouterr().out
    assert run_count(tmp_path / "app.db") == 1


def test_cli_reset_with_yes_clears_recommendations(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    seed_recommendations(tmp_path / "app.db")

    assert cli.main(["reset", "--yes"]) == 0

    assert "runs: 1" in capsys.readouterr().out
    assert run_count(tmp_path / "app.db") == 0


def test_cli_reset_refuses_while_a_run_is_in_progress(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    seed_recommendations(tmp_path / "app.db", status="running")

    assert cli.main(["reset", "--yes"]) == 1

    assert "in progress" in capsys.readouterr().out
    conn = connect(tmp_path / "app.db")
    assert conn.execute("SELECT status FROM runs").fetchone()[0] == "running"

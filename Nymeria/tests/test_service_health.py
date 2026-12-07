import json
import os
from datetime import datetime, timedelta, timezone

from nymeria.core import service_health


def test_service_heartbeat_accepts_fresh_ok_status(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("NYMERIA_SERVICE_HEALTH_DIR", str(tmp_path))

    service_health.write_service_heartbeat(
        "worker",
        details={"ticker_running": True},
    )

    assert service_health.check_heartbeat("worker", max_age_seconds=30) == []


def test_service_heartbeat_rejects_unhealthy_status(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("NYMERIA_SERVICE_HEALTH_DIR", str(tmp_path))

    service_health.write_service_heartbeat("discord-bot", status="unhealthy")

    errors = service_health.check_heartbeat("discord-bot", max_age_seconds=30)

    assert any("status is 'unhealthy'" in error for error in errors)


def test_service_heartbeat_rejects_stale_timestamp(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("NYMERIA_SERVICE_HEALTH_DIR", str(tmp_path))
    path = service_health.heartbeat_path("telegram-bot")
    path.parent.mkdir(parents=True, exist_ok=True)
    stale = datetime.now(timezone.utc) - timedelta(minutes=10)
    path.write_text(
        json.dumps(
            {
                "service": "telegram-bot",
                "status": "ok",
                "pid": os.getpid(),
                "timestamp": stale.isoformat(),
            }
        ),
        encoding="utf-8",
    )

    errors = service_health.check_heartbeat("telegram-bot", max_age_seconds=30)

    assert any("heartbeat is stale" in error for error in errors)


def test_a_heartbeat_from_a_process_that_exited_is_rejected(tmp_path, monkeypatch) -> None:
    import subprocess
    import sys

    monkeypatch.setenv("NYMERIA_SERVICE_HEALTH_DIR", str(tmp_path))
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=30)
    path = service_health.heartbeat_path("worker")
    path.write_text(
        json.dumps(
            {
                "service": "worker",
                "status": "ok",
                "pid": child.pid,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    errors = service_health.check_heartbeat("worker", max_age_seconds=30)

    assert errors == ["worker: heartbeat PID is not alive"]


def test_the_liveness_probe_never_signals_the_process(monkeypatch) -> None:
    # On Windows ``os.kill(pid, 0)`` is not a probe: signal 0 is CTRL_C_EVENT,
    # delivered to everything on the console. The first test in this file
    # used to end the whole test run that way.
    import sys

    import pytest

    from nymeria.core.process_liveness import pid_alive

    if sys.platform != "win32":
        pytest.skip("signal 0 is a harmless probe off Windows, and the one used there")

    def forbidden(*_args):
        raise AssertionError("os.kill must not be called on Windows")

    monkeypatch.setattr(os, "kill", forbidden)

    assert pid_alive(os.getpid()) is True


def test_only_a_positive_integer_names_a_process() -> None:
    from nymeria.core.process_liveness import pid_alive

    assert [pid_alive(value) for value in (0, -1, None, "123", True)] == [False] * 5


class _StubSettings:
    def __init__(self, *, database_backend="sqlite", redis_enabled=False):
        self.database_backend = database_backend
        self.redis_enabled = redis_enabled
        self.postgres_uri = None
        self.redis_url = None


def test_check_service_worker_loads_settings_once(monkeypatch) -> None:
    calls = {"n": 0}

    def _fake_load():
        calls["n"] += 1
        return _StubSettings()

    monkeypatch.setattr(service_health, "_load_settings", _fake_load)
    monkeypatch.setattr(service_health, "check_heartbeat", lambda *a, **k: [])

    errors = service_health.check_service("worker")

    assert errors == []
    # Previously _check_postgres and _check_redis each loaded settings.
    assert calls["n"] == 1


def test_check_service_worker_reports_postgres_misconfig(monkeypatch) -> None:
    monkeypatch.setattr(
        service_health,
        "_load_settings",
        lambda: _StubSettings(database_backend="postgres"),
    )
    monkeypatch.setattr(service_health, "check_heartbeat", lambda *a, **k: [])

    errors = service_health.check_service("worker")

    # Confirms the single shared settings object reaches _check_postgres.
    assert any("POSTGRES_URI is unset" in error for error in errors)

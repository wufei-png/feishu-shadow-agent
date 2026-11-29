from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import pytest
from fastapi.testclient import TestClient

from feishu_shadow_agent.cli import main
from feishu_shadow_agent.config import ConfigService
from feishu_shadow_agent.console_api import console_static_ready, create_console_app
from feishu_shadow_agent.coworker_store import CoworkerStore
from feishu_shadow_agent.operator_commands import CommandResult
from feishu_shadow_agent.operator_query import OperatorQueryService
from feishu_shadow_agent.store.sqlite_store import SQLiteStore


def _write_config(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = tmp_path / "config.yaml"
    config.write_text(
        """
owner:
  open_id: ou_owner
  name: Owner
storage:
  sqlite_path: agent.sqlite3
logging:
  jsonl_path: agent.jsonl
lifecycle:
  approval_timeout_hours: 12
""".lstrip(),
        encoding="utf-8",
    )
    return config


def _store(tmp_path: Path) -> SQLiteStore:
    return SQLiteStore(tmp_path / "agent.sqlite3")


def _static_dir(tmp_path: Path) -> Path:
    static_dir = tmp_path / "console_static"
    assets_dir = static_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    (static_dir / "index.html").write_text(
        '<!doctype html><div id="root"></div><script type="module" src="/assets/app.js"></script>',
        encoding="utf-8",
    )
    (assets_dir / "app.js").write_text("console.log('console');", encoding="utf-8")
    return static_dir


def _client(
    tmp_path: Path,
    *,
    token: str = "test-token",
    host: str = "127.0.0.1",
    readback_marker: Any | None = None,
    execution_mode: Literal["production", "dry_run"] = "production",
) -> TestClient:
    config = ConfigService().load(_write_config(tmp_path))
    app = create_console_app(
        loaded_config=config,
        store=_store(tmp_path),
        token=token,
        host=host,
        port=8765,
        static_dir=_static_dir(tmp_path),
        readback_marker=readback_marker,
        execution_mode=execution_mode,
    )
    return TestClient(app, base_url="http://127.0.0.1:8765")


def _auth(token: str = "test-token") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_coworker_console_is_read_only_when_store_missing(tmp_path: Path) -> None:
    client = _client(tmp_path)
    response = client.get("/api/coworker", headers=_auth())
    assert response.status_code == 200
    assert response.json()["available"] is False
    assert not (tmp_path / "agent.sqlite3").exists()


def test_console_shows_effective_legacy_memory_policy(tmp_path: Path) -> None:
    client = _client(tmp_path)
    path = tmp_path / "config.yaml"
    with path.open("a", encoding="utf-8") as output:
        output.write("\ncoworker:\n  enabled: true\n  chat_id: oc_test\n")
    store = _store(tmp_path)
    store.import_product_policy_from_config(ConfigService().load(path).config)
    with store.connect() as conn:
        conn.execute(
            "UPDATE product_policies SET policy_json = json_remove(policy_json, '$.memory_maintenance') WHERE key = 'ai_coworker'"
        )
    coworker = client.get("/api/coworker", headers=_auth()).json()
    assert coworker["policy"]["memory_maintenance"] is True
    assert coworker["config"]["memory_maintenance"] is False
    policy = client.get("/api/policy/status", headers=_auth()).json()
    assert policy["policy_import_diff"]["changed_coworker"] is True


def test_coworker_console_policy_updates_and_config_drift(tmp_path: Path) -> None:
    client = _client(tmp_path)
    path = tmp_path / "config.yaml"
    with path.open("a", encoding="utf-8") as output:
        output.write("\ncoworker:\n  enabled: true\n  chat_id: oc_test\n")
    loaded = ConfigService().load(path)
    store = _store(tmp_path)
    store.import_product_policy_from_config(loaded.config)

    before = client.get("/api/policy/status", headers=_auth()).json()
    assert before["policy_import_diff"]["status"] == "matches"
    response = client.patch(
        "/api/coworker/policy",
        headers=_auth(),
        json={"memory_maintenance_time": "01:30"},
    )
    assert response.status_code == 200 and response.json()["changed"] is True
    snapshot = client.get("/api/coworker", headers=_auth()).json()
    assert snapshot["config"]["memory_maintenance_time"] == "00:00"
    assert snapshot["policy"]["memory_maintenance_time"] == "01:30"
    after = client.get("/api/policy/status", headers=_auth()).json()
    assert after["policy_import_diff"]["changed_coworker"] is True
    assert store.list_policy_audits()[0]["policy_key"] == "ai_coworker"
    assert (
        client.patch(
            "/api/coworker/policy",
            headers=_auth(),
            json={"memory_maintenance_time": "25:00"},
        ).status_code
        == 400
    )
    assert (
        client.patch(
            "/api/coworker/policy", headers=_auth(), json={"send_mode": "invalid"}
        ).status_code
        == 400
    )

    with path.open("a", encoding="utf-8") as output:
        output.write("  memory_maintenance_time: '01:30'\n")
    refreshed = client.get("/api/coworker", headers=_auth()).json()
    assert refreshed["config"]["memory_maintenance_time"] == "01:30"
    assert (
        client.get("/api/policy/status", headers=_auth()).json()["policy_import_diff"][
            "status"
        ]
        == "matches"
    )
    store.record_run_start(run_id="run_fixed", dry_run=False)
    assert (
        client.patch(
            "/api/coworker/policy", headers=_auth(), json={"send_mode": "project"}
        ).status_code
        == 409
    )
    store.record_run_finish(run_id="run_fixed", status="stopped")
    assert (
        client.patch(
            "/api/coworker/policy", headers=_auth(), json={"send_mode": "project"}
        ).status_code
        == 200
    )
    assert (
        client.get("/api/coworker", headers=_auth()).json()["policy"]["send_mode"]
        == "project"
    )


def test_coworker_memory_recovery_requires_stopped_daemon(tmp_path: Path) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    store.initialize()
    store.set_checkpoint(
        "coworker.memory_maintenance",
        {"state": "needs_review", "last_scheduled_date": "2026-11-18"},
    )
    store.record_run_start(run_id="run_active", dry_run=False)
    response = client.post("/api/coworker/memory/reset", headers=_auth())
    assert response.status_code == 409
    store.record_run_finish(run_id="run_active", status="stopped")
    assert client.post("/api/coworker/memory/reset", headers=_auth()).status_code == 200
    checkpoint = store.get_checkpoint("coworker.memory_maintenance")
    assert (
        checkpoint
        and checkpoint["state"] == "idle"
        and checkpoint["last_scheduled_date"] == "2026-11-18"
    )


def test_stale_coworker_recovery_requires_operator_to_confirm_process_stopped(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    store.record_run_start(run_id="run_lost", dry_run=False)
    store.set_checkpoint("coworker.memory_maintenance", {"state": "needs_review"})
    with store.connect() as conn:
        conn.execute(
            "UPDATE runs SET last_heartbeat_at = '2020-01-01T00:00:00Z' WHERE run_id = 'run_lost'"
        )
    assert client.post("/api/coworker/memory/reset", headers=_auth()).status_code == 409
    assert (
        client.post(
            "/api/coworker/memory/reset",
            headers=_auth(),
            json={"confirm_stopped": True},
        ).status_code
        == 200
    )


def test_coworker_recovery_allowed_after_startup_failure(tmp_path: Path) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    store.record_run_start(run_id="run_failed", dry_run=False)
    store.set_checkpoint("coworker.memory_maintenance", {"state": "needs_review"})
    store.record_run_finish(run_id="run_failed", status="health_failed")
    assert (
        client.get("/api/coworker", headers=_auth()).json()["liveness"]["status"]
        == "startup_failed"
    )
    assert client.post("/api/coworker/memory/reset", headers=_auth()).status_code == 200


def test_coworker_console_only_displays_runtime_for_matching_live_run(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    store.record_run_start(run_id="run_live", dry_run=False)
    store.record_run_tick_started(run_id="run_live", dry_run=False)
    store.set_checkpoint(
        "runtime.business_mode",
        {
            "run_id": "run_live",
            "business_mode": "coworker",
            "coworker_runtime": "native",
            "reply_mode": "auto",
            "send_mode": "project",
            "chat_id": "group",
            "provider": "codex",
        },
    )
    running = client.get("/api/coworker", headers=_auth()).json()
    assert running["liveness"]["status"] == "live"
    assert running["runtime"]["business_mode"] == "coworker"
    assert running["runtime"]["coworker_runtime"] == "native"
    assert running["runtime"]["reply_mode"] == "auto"
    assert running["runtime"]["send_mode"] == "project"
    store.set_checkpoint(
        "runtime.business_mode", {"run_id": "run_old", "business_mode": "shadow"}
    )
    assert client.get("/api/coworker", headers=_auth()).json()["runtime"] is None


def test_coworker_console_groups_native_work_and_only_copies_production_handoffs(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.initialize()
    with store.connect() as conn:
        conn.executescript("""
            INSERT INTO coworker_sessions
                (id, app_id, chat_id, thread_id, provider, backend_session_id,
                 agent_working_dir, created_at, updated_at)
            VALUES
                (1, 'app', 'group', 'topic', 'codex', 'thread-one',
                 '/tmp/first', '2026-11-20', '2026-11-20'),
                (2, 'other-app', 'group', 'topic', 'codex', 'thread-two',
                 '/tmp/project with space', '2026-11-20', '2026-11-20');
            INSERT INTO coworker_events
                (id, app_id, chat_id, topic_key, message_id, runtime, status, received_at, updated_at)
            VALUES
                (1, 'app', 'group', 'topic', 'source-one', 'native', 'completed',
                 '2026-11-20', '2026-11-20'),
                (2, 'app', 'group', 'topic', 'source-two', 'native', 'completed',
                 '2026-11-20', '2026-11-20');
            INSERT INTO coworker_native_deliveries
                (id, event_id, session_id, purpose, source_revision, source_message_id,
                 target_message_id, text, idempotency_key, status,
                 sent_message_id, thread_id, error, created_at, updated_at)
            VALUES
                (1, 1, 1, 'topic', 1, 'source-one', 'target-one', 'stored reply text',
                 'dedup-one', 'needs_review', 'receipt-one', 'receipt-topic',
                 'topic_not_verified', '2026-11-20', '2026-11-20'),
                (2, 2, 1, 'reply', 1, 'source-two', 'target-two', 'other stored text',
                 'dedup-two', 'sent', 'receipt-two', NULL, NULL, '2026-11-20', '2026-11-20');
            INSERT INTO coworker_native_handoffs (session_id, status, updated_at)
            VALUES (1, 'pause_requested', '2026-11-20'), (2, 'ready', '2026-11-20');
            INSERT INTO coworker_native_watches
                (app_id, chat_id, topic_key, owner_open_id, expires_at, updated_at)
            VALUES
                ('app', 'group', 'topic', 'owner', '2099-11-20', '2026-11-20'),
                ('other-app', 'group', 'topic', 'owner', '2000-11-20', '2026-11-20'),
                ('app', 'group', 'unbound', 'owner', '2099-11-20', '2026-11-20');
        """)

    client = _client(tmp_path)
    assert client.get("/api/coworker").status_code == 401
    response = client.get("/api/coworker", headers=_auth())
    assert response.status_code == 200
    assert "stored reply text" not in response.text
    assert "dedup-one" not in response.text
    groups = {row["session_id"]: row for row in response.json()["native_sessions"]}
    assert set(groups) == {1, 2, None}
    assert groups[1]["deliveries"] == [
        {
            "id": 1,
            "purpose": "topic",
            "target_message_id": "target-one",
            "sent_message_id": "receipt-one",
            "receipt_thread_id": "receipt-topic",
            "error": "topic_not_verified",
            "updated_at": "2026-11-20",
        }
    ]
    assert groups[1]["watch_expires_at"] == "2099-11-20"
    assert groups[1]["handoff"]["status"] == "pause_requested"
    assert groups[1]["handoff"]["operator_command"] is None
    assert groups[2]["deliveries"] == []
    assert groups[2]["watch_expires_at"] is None
    assert groups[None]["topic_key"] == "unbound"
    assert groups[None]["watch_expires_at"] == "2099-11-20"
    command = groups[2]["handoff"]["operator_command"]
    assert (
        command == "cd '/tmp/project with space' && codex --no-daemon resume thread-two"
    )
    cli_handoffs = {
        row["session_id"]: row
        for row in CoworkerStore(store).status()["native_handoffs"]
    }
    assert command == cli_handoffs[2]["operator_command"]

    dry_run = _client(tmp_path, execution_mode="dry_run")
    dry_status = dry_run.get("/api/coworker", headers=_auth()).json()
    assert dry_status["runtime_mode"] == "dry_run"
    dry_groups = {row["session_id"]: row for row in dry_status["native_sessions"]}
    assert dry_groups[2]["handoff"]["status"] == "ready"
    assert dry_groups[2]["handoff"]["operator_command"] is None
    bounded = OperatorQueryService(store).coworker_status(limit=1)
    assert bounded["native_sessions"][0]["deliveries"][0]["id"] == 1


def test_coworker_console_shows_legacy_policy_with_runtime_defaults(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    store.initialize()
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO product_policies(key, policy_json, updated_at) VALUES (?, ?, ?)",
            (
                "ai_coworker",
                json.dumps(
                    {
                        "enabled": True,
                        "chat_id": "group",
                        "memory_maintenance_interval_seconds": 21600,
                    }
                ),
                "2026-11-18T00:00:00Z",
            ),
        )
    policy = client.get("/api/coworker", headers=_auth()).json()["policy"]
    assert policy["send_mode"] == "project"
    assert policy["memory_maintenance_time"] == "00:00"


def test_coworker_console_does_not_treat_invalid_policy_as_matching(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    config = ConfigService().load(tmp_path / "config.yaml")
    store.import_product_policy_from_config(config.config)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO product_policies(key, policy_json, updated_at) VALUES (?, ?, ?)",
            ("ai_coworker", "not-json", "2026-11-18T00:00:00Z"),
        )
    snapshot = client.get("/api/coworker", headers=_auth()).json()
    assert snapshot["policy"] is None and snapshot["policy_invalid"] is True
    diff = client.get("/api/policy/status", headers=_auth()).json()[
        "policy_import_diff"
    ]
    assert diff["status"] == "differs" and diff["changed_coworker"] is True


def test_console_help_shows_console_command(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["console", "--help"])

    assert exc.value.code == 0
    output = capsys.readouterr().out
    assert "--host" in output
    assert "--port" in output


def test_console_command_defaults_to_loopback_and_prints_token_url(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    config = _write_config(tmp_path)
    called: dict[str, object] = {}

    monkeypatch.setattr(
        "feishu_shadow_agent.cli.console_static_ready", lambda static_dir: True
    )
    monkeypatch.setattr(
        "feishu_shadow_agent.cli.generate_console_token", lambda: "fixed-token"
    )
    monkeypatch.setattr(
        "feishu_shadow_agent.cli._run_console_server",
        lambda app, *, host, port: called.update(
            {"app": app, "host": host, "port": port}
        ),
    )

    assert main(["console", "--config", str(config)]) == 0

    assert called["host"] == "127.0.0.1"
    assert called["port"] == 8765
    assert "http://127.0.0.1:8765/#token=fixed-token" in capsys.readouterr().out


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.1", "example.com"])  # noqa: S104
def test_console_rejects_non_loopback_bind_before_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, host: str
) -> None:
    config = _write_config(tmp_path)
    started: list[str] = []
    monkeypatch.setattr(
        "feishu_shadow_agent.cli._run_console_server",
        lambda app, *, host, port: started.append(host),
    )

    assert main(["console", "--config", str(config), "--host", host]) == 2

    assert "loopback" in capsys.readouterr().err
    assert started == []
    assert not (tmp_path / "agent.sqlite3").exists()


def test_dashboard_rejects_missing_and_invalid_token(tmp_path: Path) -> None:
    client = _client(tmp_path)

    missing = client.get("/api/dashboard")
    invalid = client.get("/api/dashboard", headers=_auth("wrong-token"))

    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthorized"
    assert invalid.status_code == 401
    assert invalid.json()["error"]["code"] == "unauthorized"


def test_host_validation_rejects_unexpected_host(tmp_path: Path) -> None:
    client = _client(tmp_path)

    response = client.get("/api/dashboard", headers={**_auth(), "Host": "example.com"})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden_origin_or_host"


@pytest.mark.parametrize(
    "host_header", ["example.com:8765", "localhost.evil.test:8765", "127.0.0.1:8766"]
)
def test_disallowed_host_cannot_change_policy(tmp_path: Path, host_header: str) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    imported = client.post("/api/policy/import-config", headers=_auth(), json={})
    assert imported.status_code == 200
    before = store.get_product_policy()
    audits_before = store.list_policy_audits()
    assert before is not None and before["reply_policy"]["p2p_auto_reply"] is True

    response = client.patch(
        "/api/policy/global",
        headers={**_auth(), "Host": host_header},
        json={"p2p_auto_reply": False},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden_origin_or_host"
    assert store.get_product_policy() == before
    assert store.list_policy_audits() == audits_before


def test_unknown_api_routes_still_require_token(tmp_path: Path) -> None:
    client = _client(tmp_path)

    missing_token = client.get("/api/not-found")
    valid_token = client.get("/api/not-found", headers=_auth())

    assert missing_token.status_code == 401
    assert missing_token.json()["error"]["code"] == "unauthorized"
    assert valid_token.status_code == 404
    assert valid_token.json()["error"]["code"] == "not_found"


def test_dashboard_returns_operator_query_dto_with_valid_token(tmp_path: Path) -> None:
    client = _client(tmp_path)

    response = client.get("/api/dashboard", headers=_auth())

    assert response.status_code == 200
    payload = response.json()
    assert payload["daemon_liveness"]["status"] == "not_started"
    assert payload["policy_status"]["initialized"] is False
    assert payload["attention_summary"]["total_item_count"] == 0
    assert payload["attention_tasks"] == []
    assert "policy_audits" not in payload


def test_feedback_overview_api_defaults_to_production_windows(tmp_path: Path) -> None:
    client = _client(tmp_path)

    response = client.get("/api/feedback/overview", headers=_auth())

    assert response.status_code == 200
    payload = response.json()
    assert payload["execution_mode"] == "production"
    assert [window["days"] for window in payload["windows"]] == [7, 30]
    assert payload["recent"] == []


def test_feedback_api_validates_window_and_mode(tmp_path: Path) -> None:
    client = _client(tmp_path)

    bad_days = client.get("/api/feedback?days=0", headers=_auth())
    bad_mode = client.get("/api/feedback?execution_mode=invalid", headers=_auth())

    assert bad_days.status_code == 400
    assert bad_days.json()["error"]["code"] == "validation_failed"
    assert bad_mode.status_code == 400
    assert bad_mode.json()["error"]["code"] == "validation_failed"


def test_dashboard_redacts_failed_approval_command_body(tmp_path: Path) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    store.initialize()
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO approval_commands(message_id, command, status, result_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "cmd_dashboard_secret",
                "/send t_dashboard highly sensitive final reply",
                "failed",
                json.dumps({"error": "active send action already exists"}),
                "2026-07-01T10:00:00+08:00",
                "2026-07-01T10:00:00+08:00",
            ),
        )

    response = client.get("/api/dashboard", headers=_auth())
    payload = response.json()
    serialized = json.dumps(payload, ensure_ascii=False)

    assert response.status_code == 200
    assert "highly sensitive final reply" not in serialized
    assert payload["recent_errors"][0]["message"] == "/send t_dashboard"
    assert payload["failed_approval_commands"][0]["label"] == "/send t_dashboard"


def test_dashboard_redacts_health_warning_paths(tmp_path: Path) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    store.initialize()
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO health_checks(run_id, check_name, severity, status, message, details_json, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                None,
                "hermes",
                "warning",
                "failed",
                "Hermes failed at /tmp/secret/hermes.log",
                "{}",
                "2026-07-01T10:00:00+08:00",
            ),
        )

    response = client.get("/api/dashboard", headers=_auth())
    payload = response.json()
    serialized = json.dumps(payload, ensure_ascii=False)

    assert response.status_code == 200
    assert "/tmp/secret" not in serialized
    assert payload["recent_health_warnings"][0]["message"] == "Hermes failed at [path]"


def test_settings_catalog_and_runtime_routes_are_readonly_product_maps(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)

    catalog = client.get("/api/settings/catalog", headers=_auth()).json()
    runtime = client.get("/api/settings/runtime", headers=_auth()).json()

    keys = {entry["key"] for entry in catalog["entries"]}
    assert "policy.global.p2p_auto_reply" in keys
    assert "lifecycle.approval_timeout_hours" in keys
    assert "agent_backend.max_attempts" in keys
    assert "debug.save_full_agent_io" in keys
    assert runtime["values"]["lifecycle.approval_timeout_hours"] == 12
    assert runtime["values"]["agent_backend.max_attempts"] == 3
    assert runtime["values"]["policy.status.initialized"] is False
    assert runtime["policy_status"]["policy_import_diff"]["status"] == "differs"


def test_static_renderer_assets_are_served(tmp_path: Path) -> None:
    client = _client(tmp_path)

    index = client.get("/")
    asset = client.get("/assets/app.js")

    assert console_static_ready(_static_dir(tmp_path))
    assert index.status_code == 200
    assert '<div id="root"></div>' in index.text
    assert asset.status_code == 200
    assert "console.log" in asset.text
    for response in (index, asset):
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


def test_console_security_headers_cover_api_errors(tmp_path: Path) -> None:
    client = _client(tmp_path)

    unauthorized = client.get("/api/dashboard")
    invalid_host = client.get(
        "/api/dashboard", headers={**_auth(), "Host": "example.com"}
    )

    for response in (unauthorized, invalid_host):
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["permissions-policy"] == (
            "camera=(), microphone=(), geolocation=()"
        )


def test_incomplete_static_assets_fail_ready_check_and_do_not_fall_back_to_index(
    tmp_path: Path,
) -> None:
    static_dir = tmp_path / "broken_static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text(
        '<!doctype html><div id="root"></div><script type="module" src="/assets/missing.js"></script>',
        encoding="utf-8",
    )
    config = ConfigService().load(_write_config(tmp_path))
    app = create_console_app(
        loaded_config=config,
        store=_store(tmp_path),
        token="test-token",
        host="127.0.0.1",
        port=8765,
        static_dir=static_dir,
    )
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    response = client.get("/assets/missing.js")

    assert console_static_ready(static_dir) is False
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_message_detail_reports_store_unavailable_separately_from_missing_message(
    tmp_path: Path,
) -> None:
    unavailable_client = _client(tmp_path / "unavailable")
    unavailable = unavailable_client.get(
        "/api/messages/om_missing/detail", headers=_auth()
    )

    ready_tmp = tmp_path / "ready"
    ready_tmp.mkdir()
    _store(ready_tmp).initialize()
    ready_client = _client(ready_tmp)
    missing = ready_client.get("/api/messages/om_missing/detail", headers=_auth())

    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "store_unavailable"
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


def test_message_detail_api_is_service_backed_and_read_only(tmp_path: Path) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    store.initialize()
    with store.connect() as conn:
        task_id = conn.execute(
            """
            INSERT INTO tasks(short_id, status, chat_id, chat_type, root_message_id, task_label, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "t_msg",
                "watching",
                "oc_1",
                "p2p",
                "om_1",
                "message detail",
                "now",
                "now",
            ),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO messages(message_id, chat_id, chat_type, sender_id, sender_role, sent_at, text, raw_json, inserted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "om_1",
                "oc_1",
                "p2p",
                "ou_external",
                "external_user_message",
                "2026-06-22T10:00:00+08:00",
                "hello",
                json.dumps({"message_id": "om_1"}),
                "now",
            ),
        )
        conn.execute(
            "INSERT INTO task_messages(task_id, message_id, role, created_at) VALUES (?, ?, ?, ?)",
            (task_id, "om_1", "root", "now"),
        )
        conn.execute(
            """
            INSERT INTO routing_audits(message_id, task_id, route, route_reason, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("om_1", task_id, "new_task", "new task", "now"),
        )
        conn.execute(
            """
            INSERT INTO approvals(short_id, task_id, kind, status, payload_json, preview, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "a_msg",
                task_id,
                "send_reply",
                "pending",
                json.dumps({"reply_target_message_id": "om_1", "text": "reply"}),
                "reply",
                "now",
                None,
            ),
        )
    assert task_id is not None
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_1",
        payload={
            "reply_target_message_id": "om_1",
            "text": "reply",
            "identity": "user",
        },
    )
    assert action_id is not None
    before = _message_detail_state(store, action_id)

    response = client.get("/api/messages/om_1/detail", headers=_auth())

    assert response.status_code == 200
    payload = response.json()
    assert payload["message"]["message_id"] == "om_1"
    assert payload["task_ids"] == [task_id]
    assert payload["task_summaries"][0]["task_id"] == "t_msg"
    assert payload["routing_audits"][0]["route"] == "new_task"
    assert payload["approvals"][0]["approval_id"] == "a_msg"
    assert payload["actions"][0]["action_id"] == action_id
    assert payload["recorded_dispatch_outcomes"][0]["attempts"] == []
    assert payload["recommended_actions"] == ["review_pending_approvals"]
    assert _message_detail_state(store, action_id) == before


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/coworker"),
        ("PATCH", "/api/coworker/policy"),
        ("POST", "/api/coworker/events/1/discard"),
        ("POST", "/api/coworker/sessions/1/reset"),
        ("POST", "/api/coworker/memory/reset"),
        ("GET", "/api/approvals"),
        ("GET", "/api/approvals/a_missing"),
        ("GET", "/api/tasks"),
        ("GET", "/api/tasks/t_missing"),
        ("GET", "/api/dispatch/actions"),
        ("GET", "/api/dispatch/actions/1"),
        ("POST", "/api/approvals/a_missing/approve"),
        ("POST", "/api/approvals/a_missing/reject"),
        ("POST", "/api/approvals/a_missing/send"),
        ("POST", "/api/tasks/t_missing/send"),
        ("POST", "/api/tasks/t_missing/close"),
        ("POST", "/api/tasks/t_missing/reopen"),
        ("PATCH", "/api/tasks/t_missing/background"),
        ("POST", "/api/maintenance/expire-approvals"),
        ("POST", "/api/maintenance/doctor"),
        ("POST", "/api/maintenance/config-validate"),
        ("POST", "/api/maintenance/retention-prune"),
        ("POST", "/api/maintenance/reply-style-refresh"),
        ("POST", "/api/messages/om_missing/replay"),
        ("POST", "/api/messages/om_missing/processing/task_session/retry"),
        ("POST", "/api/dispatch/actions/1/retry"),
        ("POST", "/api/dispatch/actions/1/cancel"),
        ("POST", "/api/dispatch/actions/1/mark-sent"),
        ("GET", "/api/policy/status"),
        ("GET", "/api/policy/audits"),
        ("POST", "/api/policy/import-config"),
        ("PATCH", "/api/policy/global"),
        ("POST", "/api/policy/global/preview"),
        ("PATCH", "/api/policy/chats/oc_policy"),
        ("POST", "/api/policy/chats/oc_policy/preview"),
        ("POST", "/api/policy/chats/oc_policy/delete-preview"),
        ("DELETE", "/api/policy/chats/oc_policy"),
        ("GET", "/api/health/issues"),
    ],
)
def test_core_console_routes_require_token(
    tmp_path: Path, method: str, path: str
) -> None:
    client = _client(tmp_path)

    response = client.request(method, path, json={})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


def test_core_read_routes_use_operator_query_filters_and_details(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    task_id = _seed_task_with_message(store)
    approval_id = store.create_send_reply_approval(
        task_id=task_id,
        preview="draft reply",
        payload={
            "reply_target_message_id": "om_1",
            "text": "draft reply",
            "identity": "user",
        },
        approval_timeout_hours=None,
    )
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_1",
        payload={
            "reply_target_message_id": "om_1",
            "text": "draft reply",
            "identity": "user",
        },
        approval_id=approval_id,
    )
    assert action_id is not None
    with store.connect() as conn:
        approval_short_id = conn.execute(
            "SELECT short_id FROM approvals WHERE id = ?",
            (approval_id,),
        ).fetchone()["short_id"]
        task_short_id = conn.execute(
            "SELECT short_id FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()["short_id"]

    approvals = client.get(
        "/api/approvals?status=pending&limit=10&offset=0", headers=_auth()
    )
    approval_detail = client.get(f"/api/approvals/{approval_short_id}", headers=_auth())
    tasks = client.get("/api/tasks?status=watching&chat_id=oc_1", headers=_auth())
    task_detail = client.get(f"/api/tasks/{task_short_id}", headers=_auth())
    actions = client.get("/api/dispatch/actions?status=pending", headers=_auth())
    action_detail = client.get(f"/api/dispatch/actions/{action_id}", headers=_auth())

    assert approvals.status_code == 200
    assert approvals.json()[0]["approval_id"] == approval_short_id
    assert "payload" not in approvals.json()[0]
    assert approval_detail.status_code == 200
    assert approval_detail.json()["payload"]["text"] == "draft reply"
    assert tasks.status_code == 200
    assert tasks.json()[0]["task_id"] == task_short_id
    assert task_detail.status_code == 200
    assert task_detail.json()["recent_messages"][0]["message_id"] == "om_1"
    assert actions.status_code == 200
    assert actions.json()[0]["action_id"] == action_id
    assert action_detail.status_code == 200
    assert action_detail.json()["action"]["payload"]["text"] == "draft reply"


@pytest.mark.parametrize(
    "path",
    [
        "/api/approvals?status=waiting_approval",
        "/api/tasks?status=waiting_approval",
        "/api/dispatch/actions?status=unknown",
        "/api/approvals?limit=101",
        "/api/tasks?offset=-1",
    ],
)
def test_core_read_routes_return_standard_validation_errors(
    tmp_path: Path, path: str
) -> None:
    client = _client(tmp_path)

    response = client.get(path, headers=_auth())

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_failed"


def test_dry_run_console_approvals_create_only_dry_run_actions(tmp_path: Path) -> None:
    client = _client(tmp_path, execution_mode="dry_run")
    store = _store(tmp_path)
    task_id = _seed_task_with_message(store, task_short_id="t_dry")
    approval_id = store.create_send_reply_approval(
        task_id=task_id,
        preview="draft",
        approval_timeout_hours=None,
        payload={
            "reply_target_message_id": "om_1",
            "text": "draft",
            "identity": "user",
        },
    )
    with store.connect() as conn:
        short_id = conn.execute(
            "SELECT short_id FROM approvals WHERE id = ?", (approval_id,)
        ).fetchone()["short_id"]
    response = client.post(
        f"/api/approvals/{short_id}/approve",
        headers=_auth(),
        json={
            "expected_task_id": task_id,
            "expected_source_message_id": "om_1",
            "expected_source_revision": 1,
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "applied"
    assert (
        client.get("/api/dashboard", headers=_auth()).json()["runtime_mode"]
        == "dry_run"
    )
    with store.connect() as conn:
        modes = [
            row["execution_mode"]
            for row in conn.execute(
                "SELECT execution_mode FROM actions WHERE kind = 'send_reply'"
            )
        ]
    assert modes == ["dry_run"]
    assert (
        client.post(
            "/api/maintenance/doctor", headers=_auth(), json={"send_test": True}
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/maintenance/reply-style-refresh",
            headers=_auth(),
            json={"dry_run": False},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/dispatch/actions/1/mark-sent",
            headers=_auth(),
            json={"sent_message_id": "om_sent"},
        ).status_code
        == 400
    )


def test_approval_and_task_command_routes_return_command_results(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    task_id = _seed_task_with_message(store, task_short_id="t_api_cmd")
    approval_id = store.create_send_reply_approval(
        task_id=task_id,
        preview="approve me",
        payload={
            "reply_target_message_id": "om_1",
            "text": "approve me",
            "identity": "user",
        },
        approval_timeout_hours=None,
    )
    with store.connect() as conn:
        approval_short_id = conn.execute(
            "SELECT short_id FROM approvals WHERE id = ?",
            (approval_id,),
        ).fetchone()["short_id"]

    approve = client.post(
        f"/api/approvals/{approval_short_id}/approve",
        headers=_auth(),
        json={
            "reason": "reviewed",
            "command_id": "cmd_approve_api",
            "expected_task_id": task_id,
            "expected_source_message_id": "om_1",
            "expected_source_revision": 1,
        },
    )
    send = client.post(
        "/api/tasks/t_api_cmd/send",
        headers=_auth(),
        json={
            "final_reply": "operator final",
            "reason": "manual close",
            "command_id": "cmd_send_api",
        },
    )
    invalid_send = client.post(
        "/api/tasks/t_api_cmd/send", headers=_auth(), json={"final_reply": "   "}
    )

    assert approve.status_code == 200
    approve_payload = approve.json()
    assert approve_payload["status"] == "applied"
    assert approve_payload["command"] == "approval.approve"
    assert approve_payload["actor"] == "local_console"
    assert approve_payload["reason"] == "reviewed"

    _seed_task_with_message(store, task_short_id="t_api_send", message_id="om_send")
    assert send.status_code == 200
    send_payload = send.json()
    assert send_payload["status"] == "conflict"
    conflict = send_payload
    send = client.post(
        "/api/tasks/t_api_send/send",
        headers=_auth(),
        json={
            "final_reply": "operator final",
            "reason": "manual close",
            "command_id": "cmd_send_api_2",
        },
    )
    close = client.post(
        "/api/tasks/t_api_send/close", headers=_auth(), json={"reason": "done"}
    )
    reopen = client.post(
        "/api/tasks/t_api_send/reopen", headers=_auth(), json={"reason": "again"}
    )
    send_payload = send.json()
    assert conflict["status"] == "conflict"
    assert send_payload["status"] == "applied"
    assert send_payload["command"] == "approval.send"
    assert send_payload["actor"] == "local_console"
    assert send_payload["result"]["approval_command_status"] == "applied"
    assert close.status_code == 200
    assert close.json()["status"] == "applied"
    assert close.json()["command"] == "task.close"
    assert close.json()["actor"] == "local_console"
    assert reopen.status_code == 200
    assert reopen.json()["status"] == "applied"
    assert reopen.json()["command"] == "task.reopen"
    assert invalid_send.status_code == 400
    assert invalid_send.json()["error"]["code"] == "validation_failed"


def test_approval_command_api_requires_and_enforces_target_binding(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    task_id = _seed_task_with_message(
        store, task_short_id="t_bound", message_id="om_bound"
    )
    first_id = store.create_send_reply_approval(
        task_id=task_id,
        preview="first draft",
        payload={
            "reply_target_message_id": "om_bound",
            "text": "first draft",
            "identity": "user",
            "source_message_id": "om_bound",
            "source_revision": 1,
        },
        approval_timeout_hours=None,
    )
    second_id = store.create_send_reply_approval(
        task_id=task_id,
        preview="second draft",
        payload={
            "reply_target_message_id": "om_bound",
            "text": "second draft",
            "identity": "user",
            "source_message_id": "om_bound",
            "source_revision": 1,
        },
        approval_timeout_hours=None,
    )
    with store.connect() as conn:
        first_short_id = conn.execute(
            "SELECT short_id FROM approvals WHERE id = ?", (first_id,)
        ).fetchone()["short_id"]

    missing_binding = client.post(
        f"/api/approvals/{first_short_id}/send",
        headers=_auth(),
        json={"final_reply": "edited first"},
    )
    wrong_binding = client.post(
        f"/api/approvals/{first_short_id}/send",
        headers=_auth(),
        json={
            "command_id": "cmd_wrong_binding",
            "final_reply": "edited first",
            "expected_task_id": task_id,
            "expected_source_message_id": "om_bound",
            "expected_source_revision": 2,
        },
    )

    assert missing_binding.status_code == 400
    assert missing_binding.json()["error"]["code"] == "validation_failed"
    assert wrong_binding.status_code == 200
    assert wrong_binding.json()["status"] == "conflict"
    assert "target is stale" in wrong_binding.json()["result"]["error"]
    with store.connect() as conn:
        assert (
            conn.execute(
                "SELECT status FROM approvals WHERE id = ?", (first_id,)
            ).fetchone()["status"]
            == "pending"
        )
        assert conn.execute("SELECT COUNT(*) AS c FROM actions").fetchone()["c"] == 0

    bound_send = client.post(
        f"/api/approvals/{first_short_id}/send",
        headers=_auth(),
        json={
            "command_id": "cmd_correct_binding",
            "final_reply": "edited first",
            "expected_task_id": task_id,
            "expected_source_message_id": "om_bound",
            "expected_source_revision": 1,
        },
    )

    assert bound_send.status_code == 200
    assert bound_send.json()["status"] == "applied"
    assert bound_send.json()["result"]["approval_id"] == first_short_id
    with store.connect() as conn:
        statuses = {
            row["id"]: row["status"]
            for row in conn.execute(
                "SELECT id, status FROM approvals WHERE id IN (?, ?)",
                (first_id, second_id),
            ).fetchall()
        }
    assert statuses == {first_id: "approved", second_id: "pending"}


def test_maintenance_doctor_target_uses_loaded_owner(tmp_path: Path) -> None:
    client = _client(tmp_path, execution_mode="dry_run")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(config_path.read_text().replace("ou_owner", "ou_other"))

    assert client.get("/api/maintenance/doctor-target").status_code == 401
    response = client.get("/api/maintenance/doctor-target", headers=_auth())

    assert response.status_code == 200
    assert response.json() == {
        "open_id": "ou_owner",
        "name": "Owner",
        "can_send_test": False,
    }


def test_maintenance_and_dispatch_command_routes_return_command_results(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    task_id = _seed_task_with_message(store)
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_1",
        payload={
            "reply_target_message_id": "om_1",
            "text": "recover me",
            "identity": "user",
        },
    )
    assert action_id is not None
    store.finish_action(action_id, status="failed", result={"error_stage": "send"})

    retry = client.post(
        f"/api/dispatch/actions/{action_id}/retry",
        headers=_auth(),
        json={"reason": "try again"},
    )
    cancel = client.post(
        f"/api/dispatch/actions/{action_id}/cancel",
        headers=_auth(),
        json={"reason": "stop"},
    )
    expire = client.post(
        "/api/maintenance/expire-approvals", headers=_auth(), json={"reason": "sweep"}
    )

    assert retry.status_code == 200
    assert retry.json()["status"] == "applied"
    assert retry.json()["command"] == "dispatch.retry"
    assert retry.json()["actor"] == "local_console"
    assert cancel.status_code == 200
    assert cancel.json()["status"] == "applied"
    assert cancel.json()["command"] == "dispatch.cancel"
    assert expire.status_code == 200
    assert expire.json()["command"] == "maintenance.expire_approvals"
    assert expire.json()["actor"] == "local_console"


def test_maintenance_routes_call_in_process_command_service(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    class FakeMaintenanceCommandService:
        def __init__(self, **_: object) -> None:
            pass

        def doctor(
            self, *, send_test: bool, actor: str, reason: str | None
        ) -> CommandResult:
            calls.append(
                (
                    "doctor",
                    {"send_test": send_test, "actor": actor, "reason": reason},
                )
            )
            return _test_command_result(
                "maintenance.doctor_send_test" if send_test else "maintenance.doctor",
                actor=actor,
                reason=reason,
                changed=send_test,
                result={"send_test": send_test},
            )

        def config_validate(self, *, actor: str, reason: str | None) -> CommandResult:
            calls.append(("config_validate", {"actor": actor, "reason": reason}))
            return _test_command_result(
                "maintenance.config_validate", actor=actor, reason=reason
            )

        def retention_prune(
            self, *, dry_run: bool, actor: str, reason: str | None
        ) -> CommandResult:
            calls.append(
                (
                    "retention_prune",
                    {"dry_run": dry_run, "actor": actor, "reason": reason},
                )
            )
            return _test_command_result(
                "maintenance.retention_prune",
                actor=actor,
                reason=reason,
                changed=not dry_run,
                result={"dry_run": dry_run},
            )

        def reply_style_refresh(
            self, *, dry_run: bool, actor: str, reason: str | None
        ) -> CommandResult:
            calls.append(
                (
                    "reply_style_refresh",
                    {"dry_run": dry_run, "actor": actor, "reason": reason},
                )
            )
            return _test_command_result(
                "maintenance.reply_style_refresh",
                actor=actor,
                reason=reason,
                changed=not dry_run,
                result={"dry_run": dry_run},
            )

    monkeypatch.setattr(
        "feishu_shadow_agent.console_api.MaintenanceCommandService",
        FakeMaintenanceCommandService,
    )
    client = _client(tmp_path)

    doctor = client.post(
        "/api/maintenance/doctor",
        headers=_auth(),
        json={"send_test": True, "reason": "owner smoke test"},
    )
    config = client.post(
        "/api/maintenance/config-validate",
        headers=_auth(),
        json={"reason": "preflight"},
    )
    retention = client.post(
        "/api/maintenance/retention-prune",
        headers=_auth(),
        json={"dry_run": False, "reason": "cleanup"},
    )
    reply_style = client.post(
        "/api/maintenance/reply-style-refresh",
        headers=_auth(),
        json={"dry_run": True, "reason": "preview"},
    )

    assert doctor.status_code == 200
    assert doctor.json()["command"] == "maintenance.doctor_send_test"
    assert doctor.json()["actor"] == "local_console"
    assert doctor.json()["result"] == {"send_test": True}
    assert config.status_code == 200
    assert config.json()["command"] == "maintenance.config_validate"
    assert retention.status_code == 200
    assert retention.json()["changed"] is True
    assert retention.json()["result"] == {"dry_run": False}
    assert reply_style.status_code == 200
    assert reply_style.json()["changed"] is False
    assert calls == [
        (
            "doctor",
            {
                "send_test": True,
                "actor": "local_console",
                "reason": "owner smoke test",
            },
        ),
        ("config_validate", {"actor": "local_console", "reason": "preflight"}),
        (
            "retention_prune",
            {"dry_run": False, "actor": "local_console", "reason": "cleanup"},
        ),
        (
            "reply_style_refresh",
            {"dry_run": True, "actor": "local_console", "reason": "preview"},
        ),
    ]


def test_message_replay_route_returns_dry_run_command_result(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[str] = []

    def fake_replay_message_dry_run(**kwargs: object) -> dict[str, object] | None:
        message_id = kwargs["message_id"]
        calls.append(str(message_id))
        if message_id == "om_found":
            return {
                "message_id": message_id,
                "state": {"message": {"message_id": message_id}},
                "dispatch_preview": {"processed": 0, "actions": []},
                "mutated_real_db": False,
            }
        return None

    monkeypatch.setattr(
        "feishu_shadow_agent.console_api.replay_message_dry_run",
        fake_replay_message_dry_run,
    )
    client = _client(tmp_path)

    found = client.post("/api/messages/om_found/replay", headers=_auth(), json={})
    missing = client.post("/api/messages/om_missing/replay", headers=_auth(), json={})

    assert found.status_code == 200
    assert found.json()["status"] == "no_change"
    assert found.json()["command"] == "message.replay_dry_run"
    assert found.json()["changed"] is False
    assert found.json()["result"]["message_id"] == "om_found"
    assert found.json()["result"]["mutated_real_db"] is False
    assert missing.status_code == 200
    assert missing.json()["status"] == "not_found"
    assert missing.json()["command"] == "message.replay_dry_run"
    assert calls == ["om_found", "om_missing"]


def test_processing_retry_route_queues_operator_command(tmp_path: Path) -> None:
    store = _store(tmp_path)
    task_id = _seed_task_with_message(store, message_id="om_retry")
    store.record_message_processing(
        message_id="om_retry",
        task_id=task_id,
        stage="resource_download",
        status="blocked_waiting_external",
        terminal_reason="bot_not_joined",
    )
    client = _client(tmp_path)

    response = client.post(
        "/api/messages/om_retry/processing/resource_download/retry",
        headers=_auth(),
        json={"reason": "bot re-added"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "applied"
    assert payload["command"] == "processing.retry"
    assert payload["actor"] == "local_console"
    assert payload["result"]["attempt"]["stage"] == "resource_download"


def test_task_background_route_versions_and_clears_owner_context(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    _seed_task_with_message(store, task_short_id="t_background")
    client = _client(tmp_path)

    created = client.patch(
        "/api/tasks/t_background/background",
        headers=_auth(),
        json={"content": "Customer requires a Friday release.", "reason": "owner note"},
    )
    cleared = client.patch(
        "/api/tasks/t_background/background",
        headers=_auth(),
        json={"content": None, "reason": "obsolete"},
    )

    assert created.status_code == 200
    assert created.json()["command"] == "task.background.update"
    assert created.json()["actor"] == "local_console"
    assert created.json()["result"]["background"]["version"] == 1
    assert cleared.status_code == 200
    assert cleared.json()["result"]["background"]["version"] == 2
    assert cleared.json()["result"]["background"]["operation"] == "clear"


def test_dispatch_mark_sent_route_uses_readback_marker(tmp_path: Path) -> None:
    store = _store(tmp_path)
    task_id = _seed_task_with_message(store)
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_1",
        payload={
            "reply_target_message_id": "om_1",
            "text": "sent already",
            "identity": "user",
        },
    )
    assert action_id is not None
    store.finish_action(
        action_id, status="failed_needs_review", result={"error_stage": "send"}
    )

    class FakeReadbackMarker:
        calls: list[dict[str, Any]]

        def __init__(self) -> None:
            self.calls = []

        def mark_action_sent_after_readback(
            self,
            action_id: int,
            *,
            sent_message_id: str,
            run_id: str,
        ) -> dict[str, Any]:
            self.calls.append(
                {
                    "action_id": action_id,
                    "sent_message_id": sent_message_id,
                    "run_id": run_id,
                }
            )
            store.mark_action_sent_after_evidence(
                action_id,
                sent_message_id=sent_message_id,
                result={
                    "readback": {"ok": True, "message_id": sent_message_id},
                    "warnings": [],
                },
                run_id=run_id,
            )
            return {
                "status": "sent",
                "action_id": action_id,
                "sent_message_id": sent_message_id,
            }

    marker = FakeReadbackMarker()
    client = _client(tmp_path, readback_marker=marker)

    response = client.post(
        f"/api/dispatch/actions/{action_id}/mark-sent",
        headers=_auth(),
        json={"sent_message_id": "om_sent", "reason": "verified in Feishu"},
    )
    missing = client.post(
        f"/api/dispatch/actions/{action_id}/mark-sent", headers=_auth(), json={}
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "applied"
    assert payload["command"] == "dispatch.mark_sent"
    assert payload["actor"] == "local_console"
    assert payload["reason"] == "verified in Feishu"
    assert payload["result"]["sent_message_id"] == "om_sent"
    assert marker.calls[0]["action_id"] == action_id
    assert marker.calls[0]["sent_message_id"] == "om_sent"
    assert store.get_action(action_id).status == "sent"  # type: ignore[union-attr]
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "validation_failed"


def test_policy_routes_use_command_facade_and_settings_runtime_read_model(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)

    initial_status = client.get("/api/policy/status", headers=_auth())
    imported = client.post(
        "/api/policy/import-config",
        headers=_auth(),
        json={"reason": "seed local console policy"},
    )
    updated_global = client.patch(
        "/api/policy/global",
        headers=_auth(),
        json={"p2p_auto_reply": False, "reason": "pause p2p"},
    )
    updated_chat = client.patch(
        "/api/policy/chats/oc_console",
        headers=_auth(),
        json={
            "name": "Console group",
            "auto_reply": True,
            "bot_joined": True,
            "reply_identity": "bot",
            "allow_user_fallback": False,
            "resource_download": False,
            "reason": "open console test chat",
        },
    )
    audits = client.get("/api/policy/audits?limit=10&scope=chat", headers=_auth())
    runtime = client.get("/api/settings/runtime", headers=_auth())

    assert initial_status.status_code == 200
    assert initial_status.json()["initialized"] is False
    assert imported.status_code == 200
    imported_payload = imported.json()
    assert imported_payload["status"] == "applied"
    assert imported_payload["command"] == "policy.import_config"
    assert imported_payload["actor"] == "local_console"
    assert imported_payload["reason"] == "seed local console policy"
    assert imported_payload["policy_import_diff"]["status"] == "matches"
    assert updated_global.status_code == 200
    global_payload = updated_global.json()
    assert global_payload["command"] == "policy.update_global"
    assert global_payload["actor"] == "local_console"
    assert global_payload["new_policy"]["reply_policy"]["p2p_auto_reply"] is False
    assert updated_chat.status_code == 200
    chat_payload = updated_chat.json()
    assert chat_payload["command"] == "policy.update_chat"
    assert chat_payload["target"] == {"type": "chat_policy", "chat_id": "oc_console"}
    assert chat_payload["new_policy"]["reply_identity"] == "bot"
    assert audits.status_code == 200
    assert audits.json()[0]["actor"] == "local_console"
    assert audits.json()[0]["reason"] == "open console test chat"
    assert runtime.status_code == 200
    runtime_payload = runtime.json()
    assert runtime_payload["global_policy"]["reply_policy"]["p2p_auto_reply"] is False
    assert runtime_payload["values"]["policy.global.p2p_auto_reply"] is False
    assert runtime_payload["chat_policies"][0]["chat_id"] == "oc_console"
    assert runtime_payload["policy_audit_history"][0]["scope"] == "chat"
    chat_policy = store.get_chat_product_policy("oc_console")
    assert chat_policy is not None
    assert chat_policy["auto_reply"] is True


def test_policy_preview_routes_return_deterministic_impact_without_audit(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    imported = client.post("/api/policy/import-config", headers=_auth(), json={})
    created = client.patch(
        "/api/policy/chats/oc_console",
        headers=_auth(),
        json={
            "name": "Console group",
            "auto_reply": True,
            "bot_joined": True,
            "resource_download": True,
        },
    )
    audit_count = len(store.list_policy_audits(limit=10))

    global_preview = client.post(
        "/api/policy/global/preview",
        headers=_auth(),
        json={"unknown_group_auto_reply": True, "bot_joined": True},
    )
    chat_preview = client.post(
        "/api/policy/chats/oc_console/preview",
        headers=_auth(),
        json={"resource_download": False, "reply_identity": "bot"},
    )
    delete_preview = client.post(
        "/api/policy/chats/oc_console/delete-preview",
        headers=_auth(),
        json={},
    )

    assert imported.status_code == 200
    assert created.status_code == 200
    assert global_preview.status_code == 200
    global_payload = global_preview.json()
    assert global_payload["scope"] == "global"
    assert global_payload["operation"] == "update"
    assert {
        change["field"]: change["after"] for change in global_payload["field_changes"]
    } == {"unknown_group_auto_reply": True, "bot_joined": True}
    assert global_payload["effective_before"]["unknown_group"]["auto_reply"] is False
    assert global_payload["effective_after"]["unknown_group"]["auto_reply"] is True
    assert global_payload["affected_summary"]["explicit_chat_policy_count"] == 1
    assert global_payload["affected_summary"]["explicit_chat_policies_changed"] is False
    assert "risk_level" not in global_payload
    assert "confirmation_required" not in global_payload

    assert chat_preview.status_code == 200
    chat_payload = chat_preview.json()
    assert chat_payload["target"] == {
        "type": "chat_policy",
        "chat_id": "oc_console",
    }
    assert chat_payload["effective_before"]["policy_source"] == "explicit_chat"
    assert chat_payload["effective_after"]["resource_download"] is False
    assert {
        change["field"]: change["after"] for change in chat_payload["field_changes"]
    } == {"reply_identity": "bot", "resource_download": False}
    assert "risk_level" not in chat_payload
    assert "confirmation_required" not in chat_payload

    assert delete_preview.status_code == 200
    delete_payload = delete_preview.json()
    assert delete_payload["operation"] == "delete"
    assert delete_payload["effective_before"]["policy_source"] == "explicit_chat"
    assert delete_payload["effective_after"]["policy_source"] == "unknown_group"
    assert (
        delete_payload["affected_summary"]["fallback_policy_source"] == "unknown_group"
    )
    assert len(store.list_policy_audits(limit=10)) == audit_count


def test_console_policy_delete_chat_removes_override_and_updates_runtime(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)
    store = _store(tmp_path)
    imported = client.post("/api/policy/import-config", headers=_auth(), json={})
    created = client.patch(
        "/api/policy/chats/oc_console",
        headers=_auth(),
        json={"auto_reply": True, "reason": "open chat"},
    )

    deleted = client.request(
        "DELETE",
        "/api/policy/chats/oc_console",
        headers=_auth(),
        json={"reason": "remove override"},
    )
    audits = client.get(
        "/api/policy/audits?limit=1&scope=chat&policy_key=chat:oc_console",
        headers=_auth(),
    )
    runtime = client.get("/api/settings/runtime", headers=_auth())

    assert imported.status_code == 200
    assert created.status_code == 200
    assert deleted.status_code == 200
    payload = deleted.json()
    assert payload["status"] == "applied"
    assert payload["command"] == "policy.delete_chat"
    assert payload["old_policy"]["auto_reply"] is True
    assert payload["new_policy"] is None
    assert payload["audit_count"] == 1
    assert audits.status_code == 200
    assert audits.json()[0]["new_summary"] == {}
    assert runtime.status_code == 200
    assert runtime.json()["chat_policies"] == []
    assert store.get_chat_product_policy("oc_console") is None


def test_policy_routes_return_standard_validation_errors(tmp_path: Path) -> None:
    client = _client(tmp_path)

    invalid_audit_limit = client.get("/api/policy/audits?limit=101", headers=_auth())
    invalid_patch_field = client.patch(
        "/api/policy/global",
        headers=_auth(),
        json={"config_drift": True},
    )

    assert invalid_audit_limit.status_code == 400
    assert invalid_audit_limit.json()["error"]["code"] == "validation_failed"
    assert invalid_patch_field.status_code == 400
    assert invalid_patch_field.json()["error"]["code"] == "validation_failed"


def test_health_issues_route_returns_normalized_store_issue(tmp_path: Path) -> None:
    client = _client(tmp_path / "missing")

    response = client.get("/api/health/issues", headers=_auth())

    assert response.status_code == 200
    payload = response.json()
    assert payload["summary"]["highest_severity"] == "critical"
    assert payload["summary"]["open_issue_count"] == 1
    assert payload["runtime"]["store"]["status"] == "missing"
    assert payload["issues"][0]["category"] == "store"
    assert payload["issues"][0]["severity"] == "critical"
    assert "agent.sqlite3" not in payload["issues"][0]["detail"]


def test_health_issues_route_validates_limit(tmp_path: Path) -> None:
    client = _client(tmp_path)

    response = client.get("/api/health/issues?limit=101", headers=_auth())

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_failed"


def test_dispatch_mark_sent_route_reports_marker_construction_failure(
    tmp_path: Path, monkeypatch
) -> None:
    store = _store(tmp_path)
    task_id = _seed_task_with_message(store)
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_1",
        payload={
            "reply_target_message_id": "om_1",
            "text": "sent already",
            "identity": "user",
        },
    )
    assert action_id is not None
    store.finish_action(
        action_id, status="failed_needs_review", result={"error_stage": "send"}
    )
    monkeypatch.setattr(
        "feishu_shadow_agent.console_api._build_dispatch_readback_marker",
        lambda **_: (_ for _ in ()).throw(OSError("log path unavailable")),
    )
    client = _client(tmp_path)

    response = client.post(
        f"/api/dispatch/actions/{action_id}/mark-sent",
        headers=_auth(),
        json={"sent_message_id": "om_sent", "reason": "verified in Feishu"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "failed"
    assert payload["command"] == "dispatch.mark_sent"
    assert payload["actor"] == "local_console"
    assert payload["changed"] is False
    assert "readback marker unavailable" in payload["result"]["error"]
    assert store.get_action(action_id).status == "failed_needs_review"  # type: ignore[union-attr]


def _test_command_result(
    command: str,
    *,
    actor: str,
    reason: str | None,
    changed: bool = False,
    result: dict[str, object] | None = None,
) -> CommandResult:
    return CommandResult(
        status="applied" if changed else "no_change",
        command=command,
        actor=actor,
        reason=reason,
        target={"type": "test"},
        changed=changed,
        result=result or {},
    )


def _seed_task_with_message(
    store: SQLiteStore,
    *,
    task_short_id: str = "t_api",
    message_id: str = "om_1",
) -> int:
    store.initialize()
    with store.connect() as conn:
        task_id = conn.execute(
            """
            INSERT INTO tasks(short_id, status, chat_id, chat_type, root_message_id, task_label, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_short_id,
                "watching",
                "oc_1",
                "p2p",
                message_id,
                "api task",
                "2026-06-22T10:00:00+08:00",
                "2026-06-22T10:00:00+08:00",
            ),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO messages(message_id, chat_id, chat_type, sender_id, sender_role, sent_at, text, raw_json, inserted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message_id,
                "oc_1",
                "p2p",
                "ou_external",
                "external_user_message",
                "2026-06-22T10:00:00+08:00",
                "hello",
                json.dumps({"message_id": message_id}),
                "2026-06-22T10:00:00+08:00",
            ),
        )
        conn.execute(
            "INSERT INTO task_messages(task_id, message_id, role, created_at) VALUES (?, ?, ?, ?)",
            (task_id, message_id, "root", "2026-06-22T10:00:00+08:00"),
        )
    assert task_id is not None
    return int(task_id)


def _message_detail_state(store: SQLiteStore, action_id: int) -> dict[str, object]:
    with store.connect() as conn:
        approval = conn.execute(
            "SELECT status, resolved_at FROM approvals WHERE short_id = ?", ("a_msg",)
        ).fetchone()
        action = conn.execute(
            "SELECT status, result_json FROM actions WHERE id = ?", (action_id,)
        ).fetchone()
        attempts = conn.execute(
            "SELECT COUNT(*) AS count FROM dispatch_attempts WHERE action_id = ?",
            (action_id,),
        ).fetchone()
    return {
        "approval_status": approval["status"],
        "approval_resolved_at": approval["resolved_at"],
        "action_status": action["status"],
        "action_result_json": action["result_json"],
        "attempt_count": attempts["count"],
    }

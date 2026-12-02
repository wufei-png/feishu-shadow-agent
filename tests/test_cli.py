from __future__ import annotations

import argparse
import io
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml

from feishu_shadow_agent.cli import main
from feishu_shadow_agent.store.sqlite_store import SQLiteStore
from feishu_shadow_agent.types import LarkCliResult, MessagePage


def test_coworker_hermes_launcher_uses_profile_without_loading_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], *, check: bool) -> object:
        assert not check
        calls.append(argv)
        return type("Result", (), {"returncode": 0})()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("feishu_shadow_agent.cli.subprocess.run", run)
    assert main(["coworker", "run", "--runtime", "hermes"]) == 0
    assert calls == [["hermes", "-p", "coworker", "gateway", "start"]]
    assert list(tmp_path.iterdir()) == []


def test_coworker_hermes_dry_run_does_not_start_gateway(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Hermes must not start during dry-run")

    monkeypatch.setattr("feishu_shadow_agent.cli.subprocess.run", unexpected)
    assert main(["coworker", "run", "--runtime", "hermes", "--dry-run"]) == 2
    assert "no dry-run mode" in capsys.readouterr().err


def test_coworker_codex_launcher_reuses_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, bool]] = []

    def daemon(args: argparse.Namespace) -> int:
        calls.append((args.runtime, args.dry_run))
        return 7

    monkeypatch.setattr("feishu_shadow_agent.cli._handle_daemon", daemon)
    assert main(["coworker", "run", "--runtime", "codex", "--dry-run"]) == 7
    assert calls == [("codex", True)]


def test_codex_runtime_selects_native_worker_and_daemon_keeps_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from feishu_shadow_agent.config import (
        AppConfig,
        ChatPolicyConfig,
        CoworkerConfig,
        LoadedConfig,
        OwnerConfig,
    )
    from feishu_shadow_agent.coworker import CoworkerService
    from feishu_shadow_agent.coworker_native import NativeCoworkerService
    from feishu_shadow_agent.jsonl import JSONLLogger

    config = AppConfig(
        owner=OwnerConfig(open_id="owner"),
        coworker=CoworkerConfig(enabled=True, chat_id="group"),  # type: ignore[arg-type]
        chats={
            "group": ChatPolicyConfig(
                auto_reply=True, bot_joined=True, reply_identity="bot"
            )
        },
    )
    loaded = LoadedConfig(
        config=config, path=tmp_path / "config.yaml", base_dir=tmp_path, raw={}
    )
    store = SQLiteStore(tmp_path / "db.sqlite3")
    store.import_product_policy_from_config(config)
    logger = JSONLLogger(tmp_path / "log.jsonl")
    observed: list[object] = []

    class FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def get_chat_layout(self, *, chat_id: str) -> str:
            return "group"

    class FakeDaemon:
        def __init__(self, **_kwargs: object) -> None:
            self.coworker_worker: Any = None

        def runtime_health_allows_card_actions(self) -> bool:
            return True

        def wake(self) -> None:
            pass

        def run_forever(self) -> int:
            observed.append(self.coworker_worker.service)
            return 0

    monkeypatch.setenv(config.interactive_cards.app_id_env, "app")
    monkeypatch.setattr(
        "feishu_shadow_agent.cli._load_runtime",
        lambda *_a, **_k: (loaded, store, logger),
    )
    monkeypatch.setattr("feishu_shadow_agent.cli.LarkCliClient", FakeClient)
    monkeypatch.setattr(
        "feishu_shadow_agent.cli.HealthSuite", lambda **_kwargs: object()
    )
    monkeypatch.setattr("feishu_shadow_agent.cli.Daemon", FakeDaemon)
    monkeypatch.setattr(
        "feishu_shadow_agent.cli.CodexAppServer", lambda **_kwargs: object()
    )
    monkeypatch.setattr(
        "feishu_shadow_agent.cli.create_card_action_connection",
        lambda **_kwargs: object(),
    )
    assert (
        main(
            [
                "coworker",
                "run",
                "--runtime",
                "codex",
                "--reply-mode",
                "topic",
                "--dry-run",
            ]
        )
        == 0
    )
    assert (
        isinstance(observed[-1], NativeCoworkerService)
        and observed[-1].reply_mode == "topic"
    )
    assert main(["daemon", "--dry-run"]) == 0
    assert type(observed[-1]) is CoworkerService


def _write_config(tmp_path: Path) -> Path:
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
""".lstrip(),
        encoding="utf-8",
    )
    return config


def _store(tmp_path: Path) -> SQLiteStore:
    return SQLiteStore(tmp_path / "agent.sqlite3")


def _insert_task(store: SQLiteStore, short_id: str, root_message_id: str) -> int:
    store.initialize()
    with store.connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO tasks(short_id, status, chat_id, root_message_id, task_label, created_at, updated_at, chat_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                short_id,
                "watching",
                "oc_1",
                root_message_id,
                "label",
                "now",
                "now",
                "p2p",
            ),
        )
    assert cursor.lastrowid is not None
    if store.get_message(root_message_id) is None:
        _insert_message(store, root_message_id)
    return cursor.lastrowid


def _insert_message(store: SQLiteStore, message_id: str) -> None:
    store.initialize()
    with store.connect() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO messages(message_id, chat_id, chat_type, sender_id, sent_at, text, raw_json, inserted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message_id,
                "oc_1",
                "p2p",
                "ou_a",
                "2026-06-22T10:00:00+08:00",
                "hello",
                json.dumps({"message_id": message_id}),
                "now",
            ),
        )


def test_send_preserves_multiword_text_and_local_command_id_is_unique(
    tmp_path: Path,
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    _insert_task(store, "t_1", "om_root")

    assert main(["send", "--config", str(config), "t_1", "hello", "world"]) == 0
    assert main(["reject", "--config", str(config), "a_missing"]) == 2
    assert main(["reject", "--config", str(config), "a_missing"]) == 2

    with store.connect() as conn:
        action = conn.execute(
            "SELECT payload_json FROM actions WHERE kind = 'send_reply'"
        ).fetchone()
        commands = conn.execute(
            "SELECT message_id, status FROM approval_commands ORDER BY id"
        ).fetchall()
    payload = json.loads(action["payload_json"])
    assert payload["text"] == "hello world"
    assert len(commands) == 3
    assert len({row["message_id"] for row in commands}) == 3
    assert commands[1]["status"] == "failed"
    assert commands[2]["status"] == "failed"


def test_send_can_read_exact_text_from_stdin(tmp_path: Path, monkeypatch) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    _insert_task(store, "t_2", "om_root_2")
    monkeypatch.setattr("sys.stdin", io.StringIO("line 1\n    line 2\n"))

    assert main(["send", "--config", str(config), "--stdin", "t_2"]) == 0

    with store.connect() as conn:
        action = conn.execute(
            "SELECT payload_json FROM actions WHERE kind = 'send_reply'"
        ).fetchone()
    payload = json.loads(action["payload_json"])
    assert payload["text"] == "line 1\n    line 2\n"


def test_task_background_cli_sets_and_clears_versioned_context(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    task_id = _insert_task(store, "t_background", "om_background")

    assert (
        main(
            [
                "task",
                "set-background",
                "--config",
                str(config),
                "--task-id",
                "t_background",
                "Customer",
                "requires",
                "Friday",
            ]
        )
        == 0
    )
    assert store.get_task_background(task_id) == "Customer requires Friday"
    assert (
        main(
            [
                "task",
                "clear-background",
                "--config",
                str(config),
                "--task-id",
                "t_background",
            ]
        )
        == 0
    )
    assert store.get_task_background(task_id) is None
    with store.connect() as conn:
        versions = conn.execute(
            "SELECT version, operation FROM task_background_versions ORDER BY version"
        ).fetchall()
    assert [(row["version"], row["operation"]) for row in versions] == [
        (1, "set"),
        (2, "clear"),
    ]


def test_approve_and_reject_emit_operator_command_result(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    approve_task_id = _insert_task(store, "t_approve", "om_approve_root")
    reject_task_id = _insert_task(store, "t_reject", "om_reject_root")
    approve_id = store.create_send_reply_approval(
        task_id=approve_task_id,
        preview="approved reply",
        payload={
            "reply_target_message_id": "om_approve_root",
            "text": "approved reply",
            "identity": "user",
            "source": "approval_request",
        },
        approval_timeout_hours=None,
    )
    reject_id = store.create_send_reply_approval(
        task_id=reject_task_id,
        preview="rejected reply",
        payload={
            "reply_target_message_id": "om_reject_root",
            "text": "rejected reply",
            "identity": "user",
            "source": "approval_request",
        },
        approval_timeout_hours=None,
    )
    with store.connect() as conn:
        approve_short_id = conn.execute(
            "SELECT short_id FROM approvals WHERE id = ?", (approve_id,)
        ).fetchone()["short_id"]
        reject_short_id = conn.execute(
            "SELECT short_id FROM approvals WHERE id = ?", (reject_id,)
        ).fetchone()["short_id"]

    assert main(["approve", "--config", str(config), approve_short_id]) == 0
    approve_output = yaml.safe_load(capsys.readouterr().out)
    assert approve_output["status"] == "applied"
    assert approve_output["command"] == "approval.approve"
    assert approve_output["actor"] == "local_cli"
    assert approve_output["target"] == {
        "type": "approval_or_task",
        "id": approve_short_id,
    }
    assert approve_output["changed"] is True
    assert approve_output["result"]["approval_command_status"] == "applied"
    assert approve_output["next_actions"][0]["command"] == "dispatch.inspect"

    assert main(["reject", "--config", str(config), reject_short_id]) == 0
    reject_output = yaml.safe_load(capsys.readouterr().out)
    assert reject_output["status"] == "applied"
    assert reject_output["command"] == "approval.reject"
    assert reject_output["actor"] == "local_cli"
    assert reject_output["target"] == {
        "type": "approval_or_task",
        "id": reject_short_id,
    }
    assert reject_output["changed"] is True
    assert reject_output["result"]["approval_command_status"] == "applied"
    assert reject_output["next_actions"] == []

    with store.connect() as conn:
        approvals = {
            row["id"]: row["status"]
            for row in conn.execute(
                "SELECT id, status FROM approvals WHERE id IN (?, ?)",
                (approve_id, reject_id),
            )
        }
        approved_actions = conn.execute(
            "SELECT COUNT(*) AS c FROM actions WHERE kind = 'send_reply' AND approval_id = ?",
            (approve_id,),
        ).fetchone()["c"]
    assert approvals == {approve_id: "approved", reject_id: "rejected"}
    assert approved_actions == 1


def test_daemon_help_describes_dry_run_without_obsolete_notification_flag(
    capsys,
) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["daemon", "--help"])

    assert exc.value.code == 0
    output = " ".join(capsys.readouterr().out.split())
    assert "run the daemon" in output
    assert "no-op daemon skeleton" not in output
    assert "do not send external replies" in output
    assert "record local state and dispatch previews" in output
    assert "--send-owner-notifications" not in output


def test_daemon_rejects_obsolete_owner_notification_flag(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["daemon", "--dry-run", "--send-owner-notifications"])

    assert exc.value.code == 2
    assert (
        "unrecognized arguments: --send-owner-notifications" in capsys.readouterr().err
    )


def test_config_schema_outputs_json_schema(capsys) -> None:
    assert main(["config", "schema"]) == 0

    schema = json.loads(capsys.readouterr().out)
    assert schema["additionalProperties"] is False
    assert schema["properties"]["tool_permissions"]["enum"] == [
        "read_only",
        "full_access",
        "inherit",
    ]
    assert "description" in schema["properties"]["reply_policy"]
    assert (
        schema["$defs"]["ChatPolicyConfig"]["properties"]["reply_identity"][
            "description"
        ]
        == "Reply identity for this chat: prefer bot with fallback, require bot, or send as user."
    )


def test_config_validate_returns_zero_for_valid_config(tmp_path: Path, capsys) -> None:
    config = _write_config(tmp_path)

    assert main(["config", "validate", "--config", str(config)]) == 0

    assert capsys.readouterr().out == f"config ok: {config}\n"


def test_config_validate_returns_two_for_invalid_config(tmp_path: Path, capsys) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("tool_permissions: read_only\n", encoding="utf-8")

    assert main(["config", "validate", "--config", str(config)]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "config error:" in captured.err
    assert "owner" in captured.err


def test_config_validate_reports_invalid_yaml_without_traceback(
    tmp_path: Path, capsys
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("owner:\n  open_id: [unterminated\n", encoding="utf-8")

    assert main(["config", "validate", "--config", str(config)]) == 2

    captured = capsys.readouterr()
    assert "config error: invalid YAML at" in captured.err
    assert str(config) in captured.err
    assert "Traceback" not in captured.err


def test_status_includes_failed_approval_commands(tmp_path: Path, capsys) -> None:
    config = _write_config(tmp_path)
    assert main(["reject", "--config", str(config), "a_missing"]) == 2
    capsys.readouterr()

    assert main(["status", "--config", str(config)]) == 0

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["failed_approval_commands"][0]["status"] == "failed"
    assert output["failed_approval_commands"][0]["command"] == "/reject a_missing"
    assert output["policy_status"]["initialized"] is False
    assert output["policy_status"]["policy_import_diff"]["status"] == "differs"
    assert "policy_audits" not in output


@pytest.mark.parametrize("mode", ["production", "dry-run"])
def test_status_does_not_create_missing_store_or_log_files(
    tmp_path: Path, capsys, mode: str
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        """
owner:
  open_id: ou_owner
  name: Owner
storage:
  sqlite_path: data/missing.sqlite3
logging:
  jsonl_path: logs/agent.jsonl
""".lstrip(),
        encoding="utf-8",
    )

    assert main(["status", "--config", str(config), "--mode", mode]) == 0

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["daemon_liveness"]["status"] == "not_started"
    assert output["policy_status"]["initialized"] is False
    assert output["policy_status"]["policy_import_diff"]["status"] == "differs"
    assert output["store_status"]["status"] == "missing"
    assert set(tmp_path.iterdir()) == {config}


@pytest.mark.parametrize("command", [["status"], ["coworker", "status"]])
def test_status_leaves_uninitialized_database_empty(
    tmp_path: Path, capsys, command: list[str]
) -> None:
    config = _write_config(tmp_path)
    path = tmp_path / "agent.sqlite3"
    path.touch()
    assert main([*command, "--config", str(config)]) == 0
    snapshot = yaml.safe_load(capsys.readouterr().out)
    assert snapshot.get("store_status", snapshot)["status"] == "schema_uninitialized"
    assert path.read_bytes() == b""


@pytest.mark.parametrize("mode", ["production", "dry-run"])
@pytest.mark.parametrize(
    "command",
    [
        ["replay", "--dry-run", "--message-id", "om_missing"],
        ["dispatch", "inspect", "--action-id", "1"],
    ],
)
def test_inspecting_missing_records_leaves_data_directory_untouched(
    tmp_path: Path, command: list[str], mode: str
) -> None:
    config = _write_config(tmp_path)
    assert main([*command, "--config", str(config), "--mode", mode]) == 2
    assert set(tmp_path.iterdir()) == {config}


def test_dry_run_coworker_cannot_confirm_real_receipt(tmp_path: Path, capsys) -> None:
    config = _write_config(tmp_path)
    assert (
        main(
            [
                "coworker",
                "resolve-delivery",
                "--config",
                str(config),
                "--mode",
                "dry-run",
                "--delivery-id",
                "1",
                "--sent-message-id",
                "om_receipt",
                "--daemon-stopped",
            ]
        )
        == 2
    )
    assert "dry-run" in capsys.readouterr().err
    assert set(tmp_path.iterdir()) == {config}


@pytest.mark.parametrize(
    "command", [["coworker", "status"], ["dispatch", "inspect", "--action-id", "1"]]
)
def test_unreadable_store_produces_cli_diagnostic(
    tmp_path: Path, capsys, command: list[str]
) -> None:
    config = _write_config(tmp_path)
    database = tmp_path / "agent.sqlite3"
    database.write_bytes(b"invalid SQLite file")
    assert main([*command, "--config", str(config)]) == 2
    assert "database error" in capsys.readouterr().err
    assert database.read_bytes() == b"invalid SQLite file"


def test_status_active_tasks_excludes_expired_watch_windows(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    _insert_task(store, "t_expired", "om_expired")
    _insert_task(store, "t_active", "om_active")
    with store.connect() as conn:
        conn.execute(
            "UPDATE tasks SET watch_until = ? WHERE short_id = ?",
            ("2000-01-01T00:00:00+00:00", "t_expired"),
        )
        conn.execute(
            "UPDATE tasks SET watch_until = ? WHERE short_id = ?",
            ("2999-01-01T00:00:00+00:00", "t_active"),
        )

    assert main(["status", "--config", str(config)]) == 0

    output = yaml.safe_load(capsys.readouterr().out)
    active_task_ids = {task["short_id"] for task in output["active_tasks"]}
    assert "t_active" in active_task_ids
    assert "t_expired" not in active_task_ids


def test_status_shows_overdue_pending_approvals_without_expiring_real_db(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    pending_task_id = _insert_task(store, "t_pending", "om_pending")
    expired_task_id = _insert_task(store, "t_overdue", "om_overdue")
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO approvals(short_id, task_id, kind, status, payload_json, preview, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "a_pending",
                pending_task_id,
                "send_reply",
                "pending",
                json.dumps(
                    {"reply_target_message_id": "om_pending", "text": "pending reply"}
                ),
                "pending reply",
                "2026-06-22T08:00:00+08:00",
                "2999-01-01T00:00:00+00:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO approvals(short_id, task_id, kind, status, payload_json, preview, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "a_overdue",
                expired_task_id,
                "send_reply",
                "pending",
                json.dumps(
                    {"reply_target_message_id": "om_overdue", "text": "overdue reply"}
                ),
                "overdue reply",
                "2026-06-22T08:00:00+08:00",
                "2000-01-01T00:00:00+00:00",
            ),
        )

    assert main(["status", "--config", str(config)]) == 0

    output = yaml.safe_load(capsys.readouterr().out)
    approvals = {
        approval["short_id"]: approval for approval in output["pending_approvals"]
    }
    assert set(approvals) == {"a_pending", "a_overdue"}
    assert approvals["a_pending"]["status"] == "pending"
    assert approvals["a_pending"]["is_overdue"] is False
    assert approvals["a_pending"]["overdue_seconds"] == 0
    assert approvals["a_pending"]["recommended_action"] == "review"
    assert approvals["a_overdue"]["status"] == "pending"
    assert approvals["a_overdue"]["is_overdue"] is True
    assert approvals["a_overdue"]["overdue_seconds"] > 0
    assert approvals["a_overdue"]["recommended_action"] == "expire"
    assert output["recent_expired_approvals"] == []
    with store.connect() as conn:
        rows = {
            row["short_id"]: row
            for row in conn.execute(
                "SELECT short_id, status, resolved_at FROM approvals ORDER BY short_id"
            ).fetchall()
        }
    assert rows["a_pending"]["status"] == "pending"
    assert rows["a_pending"]["resolved_at"] is None
    assert rows["a_overdue"]["status"] == "pending"
    assert rows["a_overdue"]["resolved_at"] is None


def test_policy_import_config_uses_defaults_when_reply_policy_is_omitted(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)

    assert main(["policy", "import-config", "--config", str(config)]) == 0

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["status"] == "applied"
    assert output["command"] == "policy.import_config"
    assert output["actor"] == "local_cli"
    assert output["changed"] is True
    assert "risk_level" not in output
    assert "confirmation_required" not in output
    assert output["audit_count"] == 1
    assert output["policy_import_diff"]["status"] == "matches"
    assert output["result"]["used_defaults"] is True
    assert output["result"]["inserted"]["global"] == ["reply_policy"]
    assert output["result"]["audit_count"] == 1
    assert output["result"]["initialization"] == {"initialized": True, "missing": []}
    product_policy = store.get_product_policy()
    assert product_policy is not None
    assert product_policy["reply_policy"] == {
        "p2p_auto_reply": True,
        "unknown_group_auto_reply": False,
    }


def test_policy_import_config_replace_updates_config_listed_chats(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    config.write_text(
        config.read_text(encoding="utf-8")
        + """
chats:
  oc_replace:
    name: Before
    auto_reply: true
  oc_absent:
    name: Not in replacement
    auto_reply: true
""",
        encoding="utf-8",
    )
    assert main(["policy", "import-config", "--config", str(config)]) == 0
    capsys.readouterr()

    config.write_text(
        """
owner:
  open_id: ou_owner
  name: Owner
storage:
  sqlite_path: agent.sqlite3
logging:
  jsonl_path: agent.jsonl
reply_policy:
  p2p_auto_reply: false
  unknown_group_auto_reply: true
chats:
  oc_replace:
    name: After
    auto_reply: false
""".lstrip(),
        encoding="utf-8",
    )

    assert main(["policy", "import-config", "--config", str(config), "--replace"]) == 0

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["status"] == "applied"
    assert output["command"] == "policy.import_config"
    assert output["result"]["used_defaults"] is False
    assert output["result"]["replaced"]["global"] == ["reply_policy"]
    assert output["result"]["replaced"]["chats"] == ["oc_replace"]
    assert output["policy_import_diff"]["status"] == "matches"
    store = _store(tmp_path)
    product_policy = store.get_product_policy()
    assert product_policy is not None
    assert product_policy["reply_policy"] == {
        "p2p_auto_reply": False,
        "unknown_group_auto_reply": True,
    }
    replaced_chat = store.get_chat_product_policy("oc_replace")
    absent_chat = store.get_chat_product_policy("oc_absent")
    assert replaced_chat is not None
    assert absent_chat is not None
    assert replaced_chat["name"] == "After"
    assert absent_chat["name"] == "Not in replacement"


def test_policy_update_global_expansion_applies_directly(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    config.write_text(
        config.read_text(encoding="utf-8")
        + """
reply_policy:
  p2p_auto_reply: false
  unknown_group_auto_reply: false
""",
        encoding="utf-8",
    )
    store = _store(tmp_path)
    assert main(["policy", "import-config", "--config", str(config)]) == 0
    capsys.readouterr()

    assert (
        main(
            [
                "policy",
                "update-global",
                "--config",
                str(config),
                "--p2p-auto-reply",
                "true",
                "--reason",
                "enable p2p trial",
            ]
        )
        == 0
    )

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["status"] == "applied"
    assert output["command"] == "policy.update_global"
    assert output["actor"] == "local_cli"
    assert output["changed"] is True
    assert output["warnings"] == []
    assert "risk_level" not in output
    assert "confirmation_required" not in output
    assert output["audit_count"] == 1
    product_policy = store.get_product_policy()
    assert product_policy is not None
    assert product_policy["reply_policy"]["p2p_auto_reply"] is True
    audit = store.list_policy_audits(limit=1)[0]
    assert audit["actor"] == "local_cli"
    assert audit["reason"] == "enable p2p trial"


def test_policy_update_chat_narrowing_change_writes_audit(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    config.write_text(
        config.read_text(encoding="utf-8")
        + """
chats:
  oc_policy:
    name: Policy group
    auto_reply: true
    resource_download: true
""",
        encoding="utf-8",
    )
    store = _store(tmp_path)
    assert main(["policy", "import-config", "--config", str(config)]) == 0
    capsys.readouterr()

    assert (
        main(
            [
                "policy",
                "update-chat",
                "--config",
                str(config),
                "--chat-id",
                "oc_policy",
                "--auto-reply",
                "false",
                "--reason",
                "pause chat",
            ]
        )
        == 0
    )

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["status"] == "applied"
    assert output["command"] == "policy.update_chat"
    assert output["warnings"] == []
    assert "risk_level" not in output
    assert "confirmation_required" not in output
    assert output["audit_count"] == 1
    chat_policy = store.get_chat_product_policy("oc_policy")
    assert chat_policy is not None
    assert chat_policy["auto_reply"] is False
    audit = store.list_policy_audits(limit=1)[0]
    assert audit["actor"] == "local_cli"
    assert audit["reason"] == "pause chat"


def test_policy_delete_chat_removes_override_and_writes_audit(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    config.write_text(
        config.read_text(encoding="utf-8")
        + """
chats:
  oc_policy:
    name: Policy group
    auto_reply: true
""",
        encoding="utf-8",
    )
    store = _store(tmp_path)
    assert main(["policy", "import-config", "--config", str(config)]) == 0
    capsys.readouterr()

    assert (
        main(
            [
                "policy",
                "delete-chat",
                "--config",
                str(config),
                "--chat-id",
                "oc_policy",
                "--reason",
                "remove override",
            ]
        )
        == 0
    )

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["status"] == "applied"
    assert output["command"] == "policy.delete_chat"
    assert output["target"] == {"type": "chat_policy", "chat_id": "oc_policy"}
    assert output["old_policy"]["auto_reply"] is True
    assert output["new_policy"] is None
    assert output["audit_count"] == 1
    assert store.get_chat_product_policy("oc_policy") is None
    audit = store.list_policy_audits(limit=1)[0]
    assert audit["actor"] == "local_cli"
    assert audit["reason"] == "remove override"
    assert audit["new_json"] is None


def test_policy_update_chat_bot_joined_expansion_applies_directly(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    config.write_text(
        config.read_text(encoding="utf-8")
        + """
chats:
  oc_policy:
    name: Policy group
    auto_reply: true
    bot_joined: false
    reply_identity: bot_preferred
    resource_download: true
""",
        encoding="utf-8",
    )
    store = _store(tmp_path)
    assert main(["policy", "import-config", "--config", str(config)]) == 0
    capsys.readouterr()

    assert (
        main(
            [
                "policy",
                "update-chat",
                "--config",
                str(config),
                "--chat-id",
                "oc_policy",
                "--bot-joined",
                "true",
            ]
        )
        == 0
    )

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["status"] == "applied"
    assert output["changed"] is True
    assert output["warnings"] == []
    assert "risk_level" not in output
    assert "confirmation_required" not in output
    chat_policy = store.get_chat_product_policy("oc_policy")
    assert chat_policy is not None
    assert chat_policy["bot_joined"] is True


def test_replay_explains_current_state_without_real_db_mutation(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    _insert_message(store, "om_1")

    assert (
        main(["replay", "--config", str(config), "--message-id", "om_1", "--dry-run"])
        == 0
    )

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["message_id"] == "om_1"
    assert output["mutated_real_db"] is False
    with store.connect() as conn:
        action_count = conn.execute("SELECT COUNT(*) AS c FROM actions").fetchone()["c"]
    assert action_count == 0


def test_replay_reads_committed_messages_in_an_open_wal(tmp_path: Path, capsys) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    store.initialize()
    with closing(sqlite3.connect(store.path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO messages(message_id, raw_json, inserted_at) VALUES (?, '{}', 'now')",
            ("om_in_wal",),
        )
        writer.commit()
        assert Path(str(store.path) + "-wal").stat().st_size > 0
        assert (
            main(
                [
                    "replay",
                    "--config",
                    str(config),
                    "--message-id",
                    "om_in_wal",
                    "--dry-run",
                ]
            )
            == 0
        )
    output = yaml.safe_load(capsys.readouterr().out)
    assert output["state"]["message"]["message_id"] == "om_in_wal"


def test_replay_shows_overdue_pending_approvals_without_mutation(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    _insert_message(store, "om_expired")
    task_id = _insert_task(store, "t_expired", "om_expired")
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO task_messages(task_id, message_id, role, created_at) VALUES (?, ?, ?, ?)",
            (task_id, "om_expired", "root", "2026-06-22T08:00:00+08:00"),
        )
        conn.execute(
            """
            INSERT INTO approvals(
              short_id, task_id, kind, status, payload_json, preview, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "a_expired",
                task_id,
                "send_reply",
                "pending",
                json.dumps({"reply_target_message_id": "om_expired", "text": "reply"}),
                "reply",
                "2026-06-22T08:00:00+08:00",
                "2026-06-22T09:00:00+08:00",
            ),
        )

    assert (
        main(
            [
                "replay",
                "--config",
                str(config),
                "--message-id",
                "om_expired",
                "--dry-run",
            ]
        )
        == 0
    )

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["mutated_real_db"] is False
    assert output["state"]["approvals"][0]["status"] == "pending"
    assert output["state"]["approvals"][0]["is_overdue"] is True
    assert output["state"]["approvals"][0]["overdue_seconds"] > 0
    assert output["state"]["approvals"][0]["recommended_action"] == "expire"
    with store.connect() as conn:
        approval = conn.execute(
            "SELECT status, resolved_at FROM approvals WHERE short_id = ?",
            ("a_expired",),
        ).fetchone()
    assert approval["status"] == "pending"
    assert approval["resolved_at"] is None


def test_maintenance_expire_approvals_expires_overdue_and_reports_count(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    task_id = _insert_task(store, "t_expire", "om_expire")
    with store.connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO approvals(
              short_id, task_id, kind, status, payload_json, preview, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "a_expire",
                task_id,
                "send_reply",
                "pending",
                json.dumps({"reply_target_message_id": "om_expire", "text": "reply"}),
                "reply",
                "2026-06-22T08:00:00+08:00",
                "2000-01-01T00:00:00+00:00",
            ),
        )
        assert cursor.lastrowid is not None
        approval_id = cursor.lastrowid
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_expire",
        payload={
            "reply_target_message_id": "om_expire",
            "text": "reply",
            "identity": "user",
        },
        approval_id=approval_id,
    )
    assert action_id is not None

    assert main(["maintenance", "expire-approvals", "--config", str(config)]) == 0

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["status"] == "applied"
    assert output["command"] == "maintenance.expire_approvals"
    assert output["actor"] == "local_cli"
    assert output["changed"] is True
    assert output["result"] == {"expired_approvals": 1}
    with store.connect() as conn:
        approval = conn.execute(
            "SELECT status, resolved_at FROM approvals WHERE id = ?",
            (approval_id,),
        ).fetchone()
        action = conn.execute(
            "SELECT status FROM actions WHERE id = ?", (action_id,)
        ).fetchone()
    assert approval["status"] == "expired"
    assert approval["resolved_at"] is not None
    assert action["status"] == "cancelled"


def test_replay_previews_only_related_pending_actions(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    _insert_message(store, "om_1")
    related_task_id = _insert_task(store, "t_related", "om_1")
    unrelated_task_id = _insert_task(store, "t_unrelated", "om_other")
    related_action_id = store.create_send_reply_action(
        task_id=related_task_id,
        target_message_id="om_1",
        payload={
            "reply_target_message_id": "om_1",
            "text": "related",
            "identity": "user",
        },
    )
    unrelated_action_id = store.create_send_reply_action(
        task_id=unrelated_task_id,
        target_message_id="om_other",
        payload={
            "reply_target_message_id": "om_other",
            "text": "unrelated",
            "identity": "user",
        },
    )
    assert related_action_id is not None and unrelated_action_id is not None
    calls = []

    class FakeReplayClient:
        def __init__(self, **kwargs):
            pass

        def reply_message(self, **kwargs):
            calls.append(kwargs)
            return LarkCliResult(
                ["dry"], 0, json_data={"api": [{"message_id": kwargs["message_id"]}]}
            )

    monkeypatch.setattr("feishu_shadow_agent.cli.LarkCliClient", FakeReplayClient)

    assert (
        main(["replay", "--config", str(config), "--message-id", "om_1", "--dry-run"])
        == 0
    )

    output = yaml.safe_load(capsys.readouterr().out)
    previews = output["dispatch_preview"]["actions"]
    assert output["dispatch_preview"]["processed"] == 1
    assert [preview["action_id"] for preview in previews] == [related_action_id]
    assert previews[0]["result"]["dry_run"]["json"]["api"][0]["message_id"] == "om_1"
    assert [call["message_id"] for call in calls] == ["om_1"]
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT id, result_json FROM actions ORDER BY id"
        ).fetchall()
    assert [(row["id"], row["result_json"]) for row in rows] == [
        (related_action_id, None),
        (unrelated_action_id, None),
    ]


def test_dispatch_inspect_is_read_only_and_shows_attempts(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    task_id = _insert_task(store, "t_dispatch", "om_root")
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_root",
        payload={
            "reply_target_message_id": "om_root",
            "text": "reply",
            "identity": "user",
        },
    )
    assert action_id is not None
    assert store.claim_action_for_dispatch(action_id, run_id="run_1") is not None
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO approvals(
              short_id, task_id, kind, status, payload_json, preview, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "a_dispatch_overdue",
                task_id,
                "send_reply",
                "pending",
                json.dumps({"reply_target_message_id": "om_root", "text": "reply"}),
                "reply",
                "2026-06-22T08:00:00+08:00",
                "2000-01-01T00:00:00+00:00",
            ),
        )

    assert (
        main(
            [
                "dispatch",
                "inspect",
                "--config",
                str(config),
                "--action-id",
                str(action_id),
            ]
        )
        == 0
    )

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["status"] == "no_change"
    assert output["command"] == "dispatch.inspect"
    assert output["changed"] is False
    assert output["result"]["action"]["id"] == action_id
    assert output["result"]["action"]["status"] == "sending"
    assert output["result"]["attempts"][0]["status"] == "started"
    action = store.get_action(action_id)
    assert action is not None
    assert action.status == "sending"
    with store.connect() as conn:
        approval = conn.execute(
            "SELECT status, resolved_at FROM approvals WHERE short_id = ?",
            ("a_dispatch_overdue",),
        ).fetchone()
    assert approval["status"] == "pending"
    assert approval["resolved_at"] is None


def test_dispatch_retry_requeues_failed_actions_and_preserves_idempotency(
    tmp_path: Path, capsys
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    task_id = _insert_task(store, "t_retry", "om_root")
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_root",
        payload={
            "reply_target_message_id": "om_root",
            "text": "reply",
            "identity": "user",
        },
    )
    assert action_id is not None
    original_key = store.get_action(action_id).idempotency_key  # type: ignore[union-attr]
    store.finish_action(
        action_id, status="failed_needs_review", result={"error_stage": "send"}
    )

    assert (
        main(
            [
                "dispatch",
                "retry",
                "--config",
                str(config),
                "--action-id",
                str(action_id),
            ]
        )
        == 0
    )

    output = yaml.safe_load(capsys.readouterr().out)
    action = store.get_action(action_id)
    assert output["status"] == "applied"
    assert output["command"] == "dispatch.retry"
    assert output["changed"] is True
    assert output["result"]["action"]["status"] == "pending"
    assert output["next_actions"] == [
        {
            "command": "dispatch.inspect",
            "target": {"type": "dispatch_action", "action_id": action_id},
        }
    ]
    assert action is not None
    assert action.status == "pending"
    assert action.idempotency_key == original_key
    assert action.result == {}


def test_dispatch_retry_rejects_sending_actions(tmp_path: Path, capsys) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    task_id = _insert_task(store, "t_retry_sending", "om_root")
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_root",
        payload={
            "reply_target_message_id": "om_root",
            "text": "reply",
            "identity": "user",
        },
    )
    assert action_id is not None
    assert store.claim_action_for_dispatch(action_id) is not None

    assert (
        main(
            [
                "dispatch",
                "retry",
                "--config",
                str(config),
                "--action-id",
                str(action_id),
            ]
        )
        == 2
    )

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["status"] == "validation_failed"
    assert "only accepts failed or failed_needs_review" in output["result"]["error"]
    action = store.get_action(action_id)
    assert action is not None
    assert action.status == "sending"


def test_dispatch_cancel_releases_active_send_target(tmp_path: Path, capsys) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    task_id = _insert_task(store, "t_cancel", "om_root")
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_root",
        payload={
            "reply_target_message_id": "om_root",
            "text": "reply",
            "identity": "user",
        },
    )
    assert action_id is not None
    assert store.claim_action_for_dispatch(action_id) is not None

    assert (
        main(
            [
                "dispatch",
                "cancel",
                "--config",
                str(config),
                "--action-id",
                str(action_id),
            ]
        )
        == 0
    )

    output = yaml.safe_load(capsys.readouterr().out)
    assert output["status"] == "applied"
    assert output["command"] == "dispatch.cancel"
    assert output["changed"] is True
    assert output["result"]["action"]["status"] == "cancelled"
    action = store.get_action(action_id)
    assert action is not None
    assert action.status == "cancelled"
    replacement = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_root",
        payload={
            "reply_target_message_id": "om_root",
            "text": "different",
            "identity": "user",
        },
    )
    assert replacement is not None
    assert replacement != action_id


def test_dispatch_mark_sent_requires_readback_evidence(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    task_id = _insert_task(store, "t_mark_sent", "om_root")
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_root",
        payload={
            "reply_target_message_id": "om_root",
            "text": "reply",
            "identity": "user",
        },
    )
    assert action_id is not None
    claim = store.claim_action_for_dispatch(action_id, run_id="run_1")
    assert claim is not None
    store.update_dispatch_attempt(
        claim.attempt.id, status="uncertain", error_stage="send"
    )
    store.finish_action(
        action_id, status="failed_needs_review", result={"error_stage": "send"}
    )

    class FakeMarkSentClient:
        def __init__(self, **kwargs):
            pass

        def get_messages(self, **kwargs):
            return MessagePage(
                [
                    {
                        "message_id": "om_sent",
                        "chat_id": "oc_1",
                        "chat_type": "p2p",
                        "sender_id": "ou_bot",
                        "sender_type": "bot",
                        "create_time": "2026-06-22T10:00:00+08:00",
                        "reply_to_message_id": "om_root",
                        "content": {"text": "reply"},
                    }
                ]
            )

    monkeypatch.setattr("feishu_shadow_agent.cli.LarkCliClient", FakeMarkSentClient)

    assert (
        main(
            [
                "dispatch",
                "mark-sent",
                "--config",
                str(config),
                "--action-id",
                str(action_id),
                "--sent-message-id",
                "om_sent",
            ]
        )
        == 0
    )

    output = yaml.safe_load(capsys.readouterr().out)
    action = store.get_action(action_id)
    attempts = store.list_dispatch_attempts(action_id)
    assert output["status"] == "applied"
    assert output["command"] == "dispatch.mark_sent"
    assert output["changed"] is True
    assert output["result"]["status"] == "sent"
    assert output["result"]["sent_message_id"] == "om_sent"
    assert action is not None
    assert action.status == "sent"
    assert action.result["sent_message_id"] == "om_sent"
    assert action.result["readback"]["text"] == "reply"
    assert attempts[-1].status == "readback_ok"
    assert attempts[-1].error_stage is None
    assert attempts[-1].readback_result is not None
    assert attempts[-1].readback_result["ok"] is True


@pytest.mark.parametrize(
    ("payload", "message_overrides", "expected_error"),
    [
        (
            {"reply_target_message_id": "om_root", "text": "reply", "identity": "user"},
            {"reply_to_message_id": "om_other", "content": {"text": "reply"}},
            "reply_to_message_id",
        ),
        (
            {"reply_target_message_id": "om_root", "text": "reply", "identity": "user"},
            {"reply_to_message_id": "om_root", "content": {"text": "different"}},
            "text",
        ),
        (
            {
                "reply_target_message_id": "om_root",
                "text": '<at user_id="ou_expected">Alice</at> reply',
                "identity": "user",
            },
            {
                "reply_to_message_id": "om_root",
                "content": {"text": "reply", "mentions": [{"open_id": "ou_other"}]},
            },
            "mentions",
        ),
    ],
)
def test_dispatch_mark_sent_rejects_unverified_send_reply_evidence(
    tmp_path: Path,
    capsys,
    monkeypatch,
    payload: dict[str, object],
    message_overrides: dict[str, object],
    expected_error: str,
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    task_id = _insert_task(store, "t_mark_sent_strict", "om_root")
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_root",
        payload=payload,
    )
    assert action_id is not None
    claim = store.claim_action_for_dispatch(action_id, run_id="run_1")
    assert claim is not None
    store.update_dispatch_attempt(
        claim.attempt.id, status="uncertain", error_stage="send"
    )
    store.finish_action(
        action_id, status="failed_needs_review", result={"error_stage": "send"}
    )

    class FakeMarkSentClient:
        def __init__(self, **kwargs):
            pass

        def get_messages(self, **kwargs):
            message = {
                "message_id": "om_sent",
                "chat_id": "oc_1",
                "chat_type": "p2p",
                "sender_id": "ou_bot",
                "sender_type": "bot",
                "create_time": "2026-06-22T10:00:00+08:00",
                **message_overrides,
            }
            return MessagePage([message])

    monkeypatch.setattr("feishu_shadow_agent.cli.LarkCliClient", FakeMarkSentClient)

    assert (
        main(
            [
                "dispatch",
                "mark-sent",
                "--config",
                str(config),
                "--action-id",
                str(action_id),
                "--sent-message-id",
                "om_sent",
            ]
        )
        == 2
    )

    output = yaml.safe_load(capsys.readouterr().out)
    action = store.get_action(action_id)
    attempts = store.list_dispatch_attempts(action_id)
    assert output["status"] == "validation_failed"
    assert expected_error in output["result"]["error"]
    assert action is not None
    assert action.status == "failed_needs_review"
    assert attempts[-1].status == "uncertain"
    assert attempts[-1].error_stage == "send"
    with store.connect() as conn:
        message_count = conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE message_id = ?",
            ("om_sent",),
        ).fetchone()["c"]
        task_message_count = conn.execute(
            "SELECT COUNT(*) AS c FROM task_messages WHERE task_id = ? AND message_id = ?",
            (task_id, "om_sent"),
        ).fetchone()["c"]
    assert message_count == 0
    assert task_message_count == 0


def test_dispatch_mark_sent_cancel_race_does_not_persist_readback_context(
    tmp_path: Path,
    capsys,
    monkeypatch,
) -> None:
    config = _write_config(tmp_path)
    store = _store(tmp_path)
    task_id = _insert_task(store, "t_mark_sent_cancelled", "om_root")
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_root",
        payload={
            "reply_target_message_id": "om_root",
            "text": "reply",
            "identity": "user",
        },
    )
    assert action_id is not None
    claim = store.claim_action_for_dispatch(action_id, run_id="run_1")
    assert claim is not None
    store.update_dispatch_attempt(
        claim.attempt.id, status="uncertain", error_stage="send"
    )
    store.finish_action(
        action_id, status="failed_needs_review", result={"error_stage": "send"}
    )

    class FakeMarkSentClient:
        def __init__(self, **kwargs):
            pass

        def get_messages(self, **kwargs):
            return MessagePage(
                [
                    {
                        "message_id": "om_sent",
                        "chat_id": "oc_1",
                        "chat_type": "p2p",
                        "sender_id": "ou_bot",
                        "sender_type": "bot",
                        "create_time": "2026-06-22T10:00:00+08:00",
                        "reply_to_message_id": "om_root",
                        "content": {"text": "reply"},
                    }
                ]
            )

    original_mark_sent = SQLiteStore.mark_action_sent_after_evidence

    def cancel_before_mark_sent(self, action_id, **kwargs):
        self.cancel_dispatch_action(action_id)
        return original_mark_sent(self, action_id, **kwargs)

    monkeypatch.setattr("feishu_shadow_agent.cli.LarkCliClient", FakeMarkSentClient)
    monkeypatch.setattr(
        SQLiteStore, "mark_action_sent_after_evidence", cancel_before_mark_sent
    )

    assert (
        main(
            [
                "dispatch",
                "mark-sent",
                "--config",
                str(config),
                "--action-id",
                str(action_id),
                "--sent-message-id",
                "om_sent",
            ]
        )
        == 2
    )

    output = yaml.safe_load(capsys.readouterr().out)
    action = store.get_action(action_id)
    assert output["status"] == "conflict"
    assert "cancelled actions cannot be marked sent" in output["result"]["error"]
    assert action is not None
    assert action.status == "cancelled"
    with store.connect() as conn:
        message_count = conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE message_id = ?",
            ("om_sent",),
        ).fetchone()["c"]
        task_message_count = conn.execute(
            "SELECT COUNT(*) AS c FROM task_messages WHERE task_id = ? AND message_id = ?",
            (task_id, "om_sent"),
        ).fetchone()["c"]
    assert message_count == 0
    assert task_message_count == 0


def test_dispatch_mark_sent_requires_sent_message_id() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["dispatch", "mark-sent", "--action-id", "1"])

    assert exc.value.code == 2

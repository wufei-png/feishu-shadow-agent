from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from ..config import AppConfig
from ..reply_destination import POSITION_FIELDS, candidate_from_message, position_value
from ..revision import message_semantic_hash
from ..time_utils import (
    format_instant,
    normalize_instant,
    parse_instant_or_none,
    shift_instant,
    utc_now,
)
from ..types import (
    ActionKind,
    ActionRecord,
    ActionStatus,
    ApprovalKind,
    ApprovalOutcome,
    ApprovalStatus,
    ApprovalTargetBinding,
    BusinessMode,
    BusinessScope,
    CoworkerDelegationSpec,
    DispatchAttemptRecord,
    DispatchAttemptStatus,
    DispatchClaim,
    DispatchErrorStage,
    ExecutionMode,
    FeedbackReason,
    HealthCheckResult,
    LifecycleStatePolicy,
    MessageUpsertResult,
    NormalizedMessage,
    ResourceRef,
    RouteDecision,
    RouteName,
    RunTickStatus,
    TaskRecord,
    TaskStatus,
    new_run_id,
)
from ._common import cursor_lastrowid as _cursor_lastrowid
from ._common import json_row_dict as _json_row_dict
from ._common import loads_json as _loads_json
from ._common import loads_json_object as _loads_json_object
from ._common import row_dict as _row_dict
from .policy_store import PRODUCT_POLICY_KEY as PRODUCT_POLICY_KEY
from .policy_store import PolicyStore
from .schema import SQLITE_APPLICATION_ID as SQLITE_APPLICATION_ID
from .schema import SQLITE_SCHEMA_VERSION as SQLITE_SCHEMA_VERSION
from .schema import is_uninitialized_schema, require_current_schema, upgrade_v9_schema

SQLITE_BUSY_TIMEOUT_MS = 5000
RUN_HEARTBEAT_STALE_AFTER_SECONDS = 300
LATEST_NON_OK_HEALTH_CHECKS_SQL = """
SELECT hc.check_name, hc.severity, hc.status, hc.message, hc.checked_at
FROM health_checks hc
WHERE hc.status != 'ok'
  AND NOT EXISTS (
      SELECT 1
      FROM health_checks newer
      WHERE newer.check_name = hc.check_name
        AND (
            julianday(newer.checked_at) > julianday(hc.checked_at)
            OR (
                julianday(newer.checked_at) = julianday(hc.checked_at)
                AND newer.id > hc.id
            )
        )
  )
ORDER BY julianday(hc.checked_at) DESC, hc.id DESC
LIMIT ?
"""
LATEST_HEALTH_CHECK_STATUS_SQL = """
SELECT status
FROM health_checks
WHERE check_name = ?
ORDER BY julianday(checked_at) DESC, id DESC
LIMIT 1
"""
STALE_SENDING_ACTIONS_SQL = """
SELECT a.*
FROM actions a
WHERE a.status = 'sending'
  AND julianday(a.updated_at) <= julianday(?)
"""
ACTION_COWORKER_SQL = """(CASE json_extract(a.payload_json, '$.business_mode')
  WHEN 'coworker' THEN 1 WHEN 'shadow' THEN 0 ELSE (
  COALESCE(json_extract(a.payload_json, '$.source'), '') LIKE 'coworker%'
  OR EXISTS (
    SELECT 1 FROM approvals p WHERE p.id = a.approval_id
      AND (CASE json_extract(p.payload_json, '$.business_mode')
        WHEN 'coworker' THEN 1 WHEN 'shadow' THEN 0
        ELSE COALESCE(json_extract(p.payload_json, '$.source'), '') LIKE 'coworker%' END)
  )
  OR EXISTS (
    SELECT 1 FROM routing_audits r
    WHERE r.target_task_id = a.task_id AND r.route_reason = 'coworker_turn'
  )
) END)"""
_COWORKER_ACTION_CHAT = """
  AND (? IS NULL OR a.kind != 'send_reply' OR NOT EXISTS (
    SELECT 1 FROM tasks t
    WHERE t.id = a.task_id AND t.chat_type = 'group' AND t.chat_id != ?
  ))
"""
APPROVAL_COWORKER_SQL = """(CASE json_extract(p.payload_json, '$.business_mode')
  WHEN 'coworker' THEN 1 WHEN 'shadow' THEN 0 ELSE (
  COALESCE(json_extract(p.payload_json, '$.source'), '') LIKE 'coworker%'
  OR EXISTS (
    SELECT 1 FROM routing_audits r
    WHERE r.target_task_id = p.task_id AND r.route_reason = 'coworker_turn'
  )
) END)"""
EXPIRE_PENDING_APPROVALS_SQL = """
SELECT p.id
FROM approvals p
WHERE p.status = 'pending'
  AND p.expires_at IS NOT NULL
  AND julianday(p.expires_at) < julianday(?)
"""

PENDING_RETENTION_CTE = """
WITH pending_native_origins(event_id, delivery_id) AS (
  SELECT e.id, t.delivery_id FROM coworker_events e
    LEFT JOIN coworker_native_transfers t ON t.event_id = e.id
    WHERE e.status IN ('queued', 'processing', 'needs_review')
  UNION SELECT json_extract(e.raw_json, '$._internal.origin_event_id'),
               json_extract(e.raw_json, '$._internal.delivery_id')
    FROM coworker_events e WHERE e.status IN ('queued', 'processing', 'needs_review')
      AND json_valid(e.raw_json)
  UNION SELECT s.origin_event_id, t.delivery_id FROM coworker_subagents s
    LEFT JOIN coworker_native_transfers t ON t.event_id = s.origin_event_id
    WHERE s.status IN ('running', 'needs_review')
), pending_tasks(task_id) AS (
  SELECT task_id FROM actions WHERE task_id IS NOT NULL AND status IN ('pending', 'sending', 'failed_needs_review')
  UNION SELECT id FROM tasks WHERE status = 'watching' AND watch_until IS NULL
  UNION SELECT task_id FROM approvals WHERE task_id IS NOT NULL AND status = 'pending'
  UNION SELECT task_id FROM processing_retry_attempts WHERE task_id IS NOT NULL AND status IN ('queued', 'claimed')
  UNION SELECT t.id FROM tasks t JOIN coworker_events e ON e.message_id = t.root_message_id
    WHERE e.status IN ('queued', 'processing', 'needs_review')
  UNION SELECT tm.task_id FROM task_messages tm JOIN coworker_events e ON e.message_id = tm.message_id
    WHERE e.status IN ('queued', 'processing', 'needs_review')
), pending_messages(message_id) AS (
  SELECT t.root_message_id FROM tasks t JOIN pending_tasks p ON p.task_id = t.id WHERE t.root_message_id IS NOT NULL
  UNION SELECT tm.message_id FROM task_messages tm JOIN pending_tasks p ON p.task_id = tm.task_id
  UNION SELECT message_id FROM coworker_events WHERE status IN ('queued', 'processing', 'needs_review')
  UNION SELECT target_message_id FROM coworker_native_deliveries
    WHERE status IN ('pending', 'sending', 'needs_review')
  UNION SELECT source_message_id FROM coworker_native_deliveries
    WHERE status IN ('pending', 'sending', 'needs_review')
  UNION SELECT c.message_id FROM coworker_native_delivery_context c
    JOIN coworker_native_deliveries d ON d.id = c.delivery_id
    WHERE d.status IN ('pending', 'sending', 'needs_review')
  UNION SELECT c.message_id FROM pending_native_origins p
    JOIN coworker_native_deliveries d ON d.event_id = p.event_id OR d.id = p.delivery_id
    JOIN coworker_native_delivery_context c ON c.delivery_id = d.id
  UNION SELECT json_extract(e.raw_json, '$._runtime.quote.message_id') FROM pending_native_origins p
    JOIN coworker_events e ON e.id = p.event_id WHERE json_valid(e.raw_json)
  UNION SELECT e.message_id FROM pending_native_origins p
    JOIN coworker_native_steers s ON s.origin_event_id = p.event_id AND s.status = 'accepted'
    JOIN coworker_events e ON e.id = s.event_id
  UNION SELECT source_message_id FROM actions WHERE source_message_id IS NOT NULL AND status IN ('pending', 'sending', 'failed_needs_review')
  UNION SELECT target_message_id FROM actions WHERE target_message_id IS NOT NULL AND status IN ('pending', 'sending', 'failed_needs_review')
  UNION SELECT source_message_id FROM approvals WHERE source_message_id IS NOT NULL AND status = 'pending'
  UNION SELECT json_extract(payload_json, '$.coworker_quote.message_id') FROM approvals
    WHERE status = 'pending' AND json_valid(payload_json)
  UNION SELECT json_extract(payload_json, '$.reply_target_message_id') FROM approvals
    WHERE status = 'pending' AND json_valid(payload_json)
  UNION SELECT json_extract(payload_json, '$.coworker_quote.message_id') FROM actions
    WHERE status IN ('pending', 'sending', 'failed_needs_review') AND json_valid(payload_json)
  UNION SELECT message_id FROM processing_retry_attempts WHERE status IN ('queued', 'claimed')
  UNION SELECT e.message_id FROM coworker_subagents s
    JOIN coworker_events e ON e.id = s.origin_event_id WHERE s.status IN ('running', 'needs_review')
  UNION SELECT source.message_id FROM coworker_subagents s
    JOIN coworker_native_transfers t ON t.event_id = s.origin_event_id
    JOIN coworker_events source ON source.id = t.source_event_id WHERE s.status IN ('running', 'needs_review')
  UNION SELECT source.message_id FROM coworker_events e
    JOIN coworker_events source ON source.id = CASE WHEN json_valid(e.raw_json)
      THEN json_extract(e.raw_json, '$._internal.origin_event_id') END
    WHERE e.status IN ('queued', 'processing', 'needs_review')
  UNION SELECT source.message_id FROM coworker_events e
    JOIN coworker_events source ON source.id = CASE WHEN json_valid(e.raw_json)
      THEN json_extract(e.raw_json, '$._internal.source_event_id') END
    WHERE e.status IN ('queued', 'processing', 'needs_review')
), pending_actions(action_id) AS (
  SELECT id FROM actions WHERE status IN ('pending', 'sending', 'failed_needs_review')
  UNION SELECT a.id FROM actions a JOIN pending_tasks p ON p.task_id = a.task_id
), pending_approvals(approval_id) AS (
  SELECT id FROM approvals WHERE status = 'pending'
  UNION SELECT a.id FROM approvals a JOIN pending_tasks p ON p.task_id = a.task_id
)
"""
PENDING_RETENTION_GUARDS = {
    "messages": "NOT EXISTS (SELECT 1 FROM pending_messages p WHERE p.message_id = messages.message_id)",
    "tasks": "NOT EXISTS (SELECT 1 FROM pending_tasks p WHERE p.task_id = tasks.id)",
    "task_background_versions": "NOT EXISTS (SELECT 1 FROM pending_tasks p WHERE p.task_id = task_background_versions.task_id)",
    "task_watch_keys": "NOT EXISTS (SELECT 1 FROM pending_tasks p WHERE p.task_id = task_watch_keys.task_id)",
    "approvals": "NOT EXISTS (SELECT 1 FROM pending_approvals p WHERE p.approval_id = approvals.id)",
    "actions": "NOT EXISTS (SELECT 1 FROM pending_actions p WHERE p.action_id = actions.id)",
    "dispatch_attempts": "NOT EXISTS (SELECT 1 FROM pending_actions p WHERE p.action_id = dispatch_attempts.action_id)",
    "resources": "NOT EXISTS (SELECT 1 FROM pending_messages p WHERE p.message_id = resources.message_id)",
    "agent_audits": """NOT EXISTS (SELECT 1 FROM pending_tasks p WHERE p.task_id = agent_audits.task_id)
      AND NOT EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(agent_audits.input_message_ids_json)
        THEN agent_audits.input_message_ids_json ELSE '[]' END) j JOIN pending_messages p ON p.message_id = j.value)""",
    "approval_commands": """NOT EXISTS (SELECT 1 FROM approval_feedback f JOIN pending_tasks p ON p.task_id = f.task_id
      WHERE f.command_id = approval_commands.message_id)""",
    "approval_feedback": "NOT EXISTS (SELECT 1 FROM pending_tasks p WHERE p.task_id = approval_feedback.task_id)",
    "message_processing": """NOT EXISTS (SELECT 1 FROM pending_tasks p WHERE p.task_id = message_processing.task_id)
      AND NOT EXISTS (SELECT 1 FROM pending_messages p WHERE p.message_id = message_processing.message_id)""",
    "processing_retry_attempts": """NOT EXISTS (SELECT 1 FROM pending_tasks p WHERE p.task_id = processing_retry_attempts.task_id)
      AND NOT EXISTS (SELECT 1 FROM pending_messages p WHERE p.message_id = processing_retry_attempts.message_id)""",
}


def _scope_condition(scope: BusinessScope, coworker_expression: str) -> str:
    if scope == "all":
        return ""
    if scope == "coworker":
        return " AND " + coworker_expression
    if scope == "shadow":
        return " AND NOT " + coworker_expression
    raise ValueError("unknown business scope")


def _mark_coworker_payload(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    task_id: int | None,
    approval_id: int | None = None,
) -> dict[str, Any]:
    """Persist an explicit origin on new coworker work; retain legacy inference."""
    if (
        payload.get("business_mode") == "shadow"
        or payload.get("business_mode") == "coworker"
    ):
        return payload
    source = payload.get("source")
    is_coworker = isinstance(source, str) and source.startswith("coworker")
    if not is_coworker and approval_id is not None:
        query = "SELECT " + APPROVAL_COWORKER_SQL + " FROM approvals p WHERE p.id = ?"  # noqa: S608
        row = conn.execute(query, (approval_id,)).fetchone()
        is_coworker = row is not None and bool(row[0])
    if not is_coworker and task_id is not None:
        is_coworker = (
            conn.execute(
                "SELECT 1 FROM routing_audits WHERE target_task_id = ? AND route_reason = 'coworker_turn' LIMIT 1",
                (task_id,),
            ).fetchone()
            is not None
        )
    return {**payload, "business_mode": "coworker"} if is_coworker else payload


def _store_now_iso() -> str:
    return format_instant(utc_now())


class SQLiteStore:
    def __init__(self, path: str | Path, *, clock: Callable[[], str] = _store_now_iso):
        self.path = Path(path)
        self.clock = lambda: normalize_instant(clock())
        self._initialize_lock = threading.Lock()
        self._initialized = False
        self._policy_store = PolicyStore(
            initialize=lambda: self.initialize(),
            connect=lambda: self.connect(),
            clock=lambda: self.clock(),
        )

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        return conn

    def connect_readonly(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn

    def initialize(self) -> None:
        if self._initialized:
            return
        with self._initialize_lock:
            if self._initialized:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.connect() as conn:
                if not is_uninitialized_schema(conn):
                    upgrade_v9_schema(conn)
                    require_current_schema(conn)
                schema = Path(__file__).with_name("schema.sql")
                conn.executescript(schema.read_text(encoding="utf-8"))
            self._initialized = True

    def health_probe(self) -> None:
        with self.connect() as conn:
            conn.execute("SELECT 1").fetchone()

    def get_product_policy(
        self, key: str = PRODUCT_POLICY_KEY
    ) -> dict[str, Any] | None:
        return self._policy_store.get_product_policy(key)

    def update_coworker_policy(
        self, changes: dict[str, Any], *, actor: str, reason: str | None = None
    ) -> dict[str, Any]:
        return self._policy_store.update_coworker_policy(
            changes, actor=actor, reason=reason
        )

    def get_chat_product_policy(self, chat_id: str) -> dict[str, Any] | None:
        return self._policy_store.get_chat_product_policy(chat_id)

    def list_chat_policy_activations(self) -> list[dict[str, Any]]:
        return self._policy_store.list_chat_policy_activations()

    def is_group_policy_held(self, kind: str, item_id: int) -> bool:
        return self._policy_store.is_group_policy_held(kind, item_id)

    def task_session_block_reason(self, task_id: int) -> str | None:
        self.initialize()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT status, EXISTS(SELECT 1 FROM group_policy_holds
                                      WHERE kind = 'task' AND item_id = tasks.id) AS held
                FROM tasks WHERE id = ?
                """,
                (task_id,),
            ).fetchone()
        if row is None or row["status"] in {
            TaskStatus.CLOSED_BY_OWNER.value,
            TaskStatus.HUMAN_TAKEN_OVER.value,
        }:
            return "task_already_closed"
        return "group_policy_changed" if row["held"] else None

    def product_policy_initialization_probe(self) -> dict[str, Any]:
        return self._policy_store.product_policy_initialization_probe()

    def list_policy_audits(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._policy_store.list_policy_audits(limit=limit)

    def import_product_policy_from_config(
        self,
        config: AppConfig,
        *,
        replace: bool = False,
        used_defaults: bool = False,
        actor: str = "import_config",
        reason: str | None = None,
    ) -> dict[str, Any]:
        return self._policy_store.import_product_policy_from_config(
            config,
            replace=replace,
            used_defaults=used_defaults,
            actor=actor,
            reason=reason,
        )

    def update_product_policy(
        self, policy: dict[str, Any], *, actor: str, reason: str | None = None
    ) -> dict[str, Any]:
        return self._policy_store.update_product_policy(
            policy, actor=actor, reason=reason
        )

    def upsert_chat_product_policy(
        self, policy: dict[str, Any], *, actor: str, reason: str | None = None
    ) -> dict[str, Any]:
        return self._policy_store.upsert_chat_product_policy(
            policy, actor=actor, reason=reason
        )

    def delete_chat_product_policy(
        self, chat_id: str, *, actor: str, reason: str | None = None
    ) -> dict[str, Any]:
        return self._policy_store.delete_chat_product_policy(
            chat_id, actor=actor, reason=reason
        )

    def replace_product_policy_snapshot(
        self,
        global_policy: dict[str, Any],
        chats: list[dict[str, Any]],
        *,
        source: str,
        coworker_policy: dict[str, Any] | None = None,
    ) -> None:
        self._policy_store.replace_product_policy_snapshot(
            global_policy, chats, source=source, coworker_policy=coworker_policy
        )

    def record_run_start(
        self,
        *,
        run_id: str,
        dry_run: bool,
        git_commit: str | None = None,
        git_dirty: bool | None = None,
    ) -> None:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs(
                  run_id, started_at, finished_at, status, dry_run, git_commit, git_dirty,
                  last_heartbeat_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    now,
                    "running",
                    int(dry_run),
                    git_commit,
                    None if git_dirty is None else int(git_dirty),
                    now,
                ),
            )

    def record_run_finish(
        self,
        *,
        run_id: str,
        status: str,
        health_summary: dict[str, Any] | None = None,
    ) -> None:
        self.initialize()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET finished_at = ?, status = ?, health_summary_json = ?
                WHERE run_id = ?
                """,
                (
                    self.clock(),
                    status,
                    json.dumps(health_summary or {}, ensure_ascii=False, default=str),
                    run_id,
                ),
            )

    def record_run_tick_started(self, *, run_id: str, dry_run: bool) -> None:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO runs(
                  run_id, started_at, finished_at, status, dry_run, last_heartbeat_at,
                  last_tick_started_at, last_tick_finished_at, last_tick_status,
                  last_tick_summary_json
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, NULL, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                  status = 'running',
                  dry_run = excluded.dry_run,
                  last_heartbeat_at = excluded.last_heartbeat_at,
                  last_tick_started_at = excluded.last_tick_started_at,
                  last_tick_finished_at = NULL,
                  last_tick_status = excluded.last_tick_status,
                  last_tick_summary_json = excluded.last_tick_summary_json
                """,
                (
                    run_id,
                    now,
                    "running",
                    int(dry_run),
                    now,
                    now,
                    RunTickStatus.RUNNING.value,
                    "{}",
                ),
            )

    def record_run_tick_progress(
        self,
        *,
        run_id: str,
        summary: dict[str, Any],
    ) -> None:
        self.initialize()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET last_heartbeat_at = ?,
                    last_tick_summary_json = ?
                WHERE run_id = ?
                """,
                (
                    self.clock(),
                    json.dumps(summary, ensure_ascii=False, default=str),
                    run_id,
                ),
            )

    def record_run_tick_finished(
        self,
        *,
        run_id: str,
        status: str,
        summary: dict[str, Any],
    ) -> None:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET last_heartbeat_at = ?,
                    last_tick_finished_at = ?,
                    last_tick_status = ?,
                    last_tick_summary_json = ?
                WHERE run_id = ?
                """,
                (
                    now,
                    now,
                    status,
                    json.dumps(summary, ensure_ascii=False, default=str),
                    run_id,
                ),
            )

    def record_health_results(
        self,
        *,
        run_id: str | None,
        results: Iterable[HealthCheckResult],
    ) -> None:
        self.initialize()
        with self.connect() as conn:
            if run_id is not None:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO runs(run_id, started_at, status, dry_run)
                    VALUES (?, ?, ?, ?)
                    """,
                    (run_id, self.clock(), "running", 1),
                )
            conn.executemany(
                """
                INSERT INTO health_checks(
                  run_id, check_name, severity, status, message, details_json, checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        result.name,
                        result.severity,
                        result.status,
                        result.message,
                        json.dumps(result.details, ensure_ascii=False, default=str),
                        self.clock(),
                    )
                    for result in results
                ],
            )

    def latest_health_check_status(self, check_name: str) -> str | None:
        self.initialize()
        with self.connect() as conn:
            row = conn.execute(
                LATEST_HEALTH_CHECK_STATUS_SQL,
                (check_name,),
            ).fetchone()
        return str(row["status"]) if row is not None else None

    def set_checkpoint(self, key: str, value: dict[str, Any]) -> None:
        self.initialize()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO checkpoints(key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                  value_json = excluded.value_json,
                  updated_at = excluded.updated_at
                """,
                (
                    key,
                    json.dumps(value, ensure_ascii=False, default=str),
                    self.clock(),
                ),
            )

    def get_checkpoint(self, key: str) -> dict[str, Any] | None:
        self.initialize()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value_json FROM checkpoints WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["value_json"])

    def get_bot_membership_fact(self, chat_id: str) -> dict[str, Any] | None:
        return self.get_checkpoint(f"runtime.bot_membership.{chat_id}")

    def set_bot_membership_fact(self, chat_id: str, value: dict[str, Any]) -> None:
        self.set_checkpoint(f"runtime.bot_membership.{chat_id}", value)

    def list_bot_membership_candidate_chats(self) -> list[str]:
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT chat_id FROM chat_policies
                ORDER BY chat_id
                """
            ).fetchall()
        return [str(row["chat_id"]) for row in rows if row["chat_id"]]

    def upsert_message(self, message: NormalizedMessage) -> bool:
        return self.upsert_message_with_revision(message).inserted

    def upsert_message_with_revision(
        self, message: NormalizedMessage, *, confirmed_current: bool = False
    ) -> MessageUpsertResult:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            return self._upsert_message_revision_locked(
                conn, message, now=now, confirmed_current=confirmed_current
            )

    def get_message(self, message_id: str) -> sqlite3.Row | None:
        self.initialize()
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()

    def get_messages_by_ids(self, message_ids: Iterable[str]) -> list[sqlite3.Row]:
        self.initialize()
        ids = list(dict.fromkeys(message_ids))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self.connect() as conn:
            rows = conn.execute(
                # `placeholders` is generated from IDs and values remain bound.
                f"SELECT * FROM messages WHERE message_id IN ({placeholders}) ORDER BY julianday(sent_at), message_id",  # noqa: S608
                ids,
            ).fetchall()
        by_id = {row["message_id"]: row for row in rows}
        return [by_id[message_id] for message_id in ids if message_id in by_id]

    def message_has_routing_audit(
        self, message_id: str, *, revision: int | None = None
    ) -> bool:
        self.initialize()
        with self.connect() as conn:
            predicate = "message_id = ?"
            params: list[Any] = [message_id]
            if revision is not None:
                predicate += " AND revision = ?"
                params.append(revision)
            row = conn.execute(
                f"SELECT 1 FROM routing_audits WHERE {predicate} LIMIT 1",  # noqa: S608
                params,
            ).fetchone()
        return row is not None

    def get_latest_non_duplicate_routing_decision(
        self,
        message_id: str,
        *,
        revision: int | None = None,
    ) -> tuple[RouteDecision, TaskRecord | None] | None:
        self.initialize()
        with self.connect() as conn:
            revision_filter = ""
            params: list[Any] = [message_id]
            if revision is not None:
                revision_filter = " AND revision = ?"
                params.append(revision)
            row = conn.execute(
                f"""
                SELECT *
                FROM routing_audits
                WHERE message_id = ?
                  {revision_filter}
                  AND NOT (route = 'ignore' AND route_reason = 'duplicate_message')
                ORDER BY id DESC
                LIMIT 1
                """,  # noqa: S608
                params,
            ).fetchone()
            if row is None:
                return None
            target_task_id = row["target_task_id"] or row["task_id"]
            task = None
            if target_task_id is not None:
                task_row = conn.execute(
                    "SELECT * FROM tasks WHERE id = ?", (target_task_id,)
                ).fetchone()
                if task_row is not None:
                    task = _task_from_row(task_row)
            decision = RouteDecision(
                row["route"],
                target_task_id=None if target_task_id is None else int(target_task_id),
                target_task_short_id=None if task is None else task.short_id,
                reason=row["route_reason"] or "",
                candidates_count=int(row["candidates_count"] or 0),
                shortcut_hit=bool(row["shortcut_hit"]),
                router_called=bool(row["router_called"]),
                matched_by=row["matched_by"],
            )
        return decision, task

    def get_task_router_placeholder_reason(
        self, message_id: str, *, revision: int
    ) -> str | None:
        """Recover the deterministic route that originally invoked task-router."""

        self.initialize()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT route_reason
                FROM routing_audits
                WHERE message_id = ? AND revision = ?
                  AND route = 'ambiguous'
                  AND route_reason IN (
                    'router_placeholder',
                    'closed_recall_router_placeholder'
                  )
                ORDER BY id DESC
                LIMIT 1
                """,
                (message_id, revision),
            ).fetchone()
        return None if row is None else str(row["route_reason"])

    def message_processing_is_final(
        self, message_id: str, *, stage: str, revision: int | None = None
    ) -> bool:
        return self.message_processing_status(
            message_id, stage=stage, revision=revision
        ) in {
            "processed",
            "processing_failed_terminal",
            "blocked_waiting_external",
        }

    def message_processing_status(
        self, message_id: str, *, stage: str, revision: int | None = None
    ) -> str | None:
        self.initialize()
        with self.connect() as conn:
            revision_filter = ""
            params: list[Any] = [message_id, stage]
            if revision is not None:
                revision_filter = " AND revision = ?"
                params.append(revision)
            row = conn.execute(
                f"""
                SELECT status
                FROM message_processing
                WHERE message_id = ?
                  AND stage = ?
                  {revision_filter}
                LIMIT 1
                """,  # noqa: S608
                params,
            ).fetchone()
        return None if row is None else str(row["status"])

    def record_message_processing(
        self,
        *,
        message_id: str,
        revision: int = 1,
        stage: str,
        status: str,
        task_id: int | None = None,
        attempt_count: int = 0,
        last_error: str | None = None,
        terminal_reason: str | None = None,
    ) -> None:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO message_processing(
                  message_id, revision, task_id, stage, status, attempt_count, last_error,
                  terminal_reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id, revision, stage) DO UPDATE SET
                  task_id = COALESCE(excluded.task_id, message_processing.task_id),
                  status = excluded.status,
                  attempt_count = excluded.attempt_count,
                  last_error = excluded.last_error,
                  terminal_reason = excluded.terminal_reason,
                  updated_at = excluded.updated_at
                """,
                (
                    message_id,
                    revision,
                    task_id,
                    stage,
                    status,
                    attempt_count,
                    last_error,
                    terminal_reason,
                    now,
                    now,
                ),
            )

    def request_processing_retry(
        self,
        *,
        message_id: str,
        stage: str,
        actor: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Queue one manual retry from a terminal or externally blocked stage."""

        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            processing = conn.execute(
                """
                SELECT mp.*, m.revision AS current_revision, m.is_deleted,
                       m.chat_id, m.chat_type,
                       t.status AS task_status
                FROM message_processing mp
                JOIN messages m ON m.message_id = mp.message_id
                LEFT JOIN tasks t ON t.id = mp.task_id
                WHERE mp.message_id = ? AND mp.stage = ?
                ORDER BY mp.revision DESC, mp.id DESC
                LIMIT 1
                """,
                (message_id, stage),
            ).fetchone()
            if processing is None:
                raise ValueError(f"processing stage not found: {message_id} {stage}")
            _require_group_policy_locked(
                conn, processing["chat_id"], processing["chat_type"]
            )
            if (
                processing["task_id"] is not None
                and conn.execute(
                    "SELECT 1 FROM group_policy_holds WHERE kind = 'task' AND item_id = ?",
                    (processing["task_id"],),
                ).fetchone()
            ):
                raise ValueError("task is policy-held; reopen it before retrying")
            if processing["status"] not in {
                "processing_failed_terminal",
                "blocked_waiting_external",
            }:
                raise ValueError(
                    "processing retry only accepts terminal or externally blocked stages"
                )
            if bool(processing["is_deleted"]) or int(
                processing["current_revision"]
            ) != int(processing["revision"]):
                raise ValueError(
                    "processing retry is bound to a stale message revision"
                )
            if (
                processing["task_id"] is not None
                and processing["task_status"] != "watching"
            ):
                raise ValueError(
                    "processing retry is blocked by task ownership or closure"
                )
            already_sent = conn.execute(
                """
                SELECT 1 FROM actions
                WHERE kind = 'send_reply' AND status = 'sent'
                  AND source_message_id = ? AND source_revision = ?
                LIMIT 1
                """,
                (message_id, int(processing["revision"])),
            ).fetchone()
            if already_sent is not None:
                raise ValueError(
                    "processing retry is blocked because the reply was sent"
                )
            active = conn.execute(
                """
                SELECT * FROM processing_retry_attempts
                WHERE message_id = ? AND revision = ? AND stage = ?
                  AND status IN ('queued', 'claimed')
                ORDER BY id DESC LIMIT 1
                """,
                (message_id, int(processing["revision"]), stage),
            ).fetchone()
            if active is not None:
                if active["status"] == "claimed":
                    raise ValueError("processing retry is already in flight")
                released = conn.execute(
                    "DELETE FROM group_policy_holds WHERE kind = 'retry' AND item_id = ?",
                    (active["id"],),
                ).rowcount
                if released:
                    return {"changed": True, "attempt": _row_dict(active)}
                return {"changed": False, "attempt": _row_dict(active)}
            cursor = conn.execute(
                """
                INSERT INTO processing_retry_attempts(
                  message_id, revision, task_id, stage, source_status, status,
                  actor, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)
                """,
                (
                    message_id,
                    int(processing["revision"]),
                    processing["task_id"],
                    stage,
                    processing["status"],
                    actor,
                    None if reason is None else _truncate(reason),
                    now,
                ),
            )
            attempt = conn.execute(
                "SELECT * FROM processing_retry_attempts WHERE id = ?",
                (_cursor_lastrowid(cursor),),
            ).fetchone()
        if attempt is None:
            raise ValueError("processing retry queue write failed")
        return {"changed": True, "attempt": _row_dict(attempt)}

    def claim_next_processing_retry(
        self, *, run_id: str, allowed_p2p_chat_ids: set[str] | None = None
    ) -> dict[str, Any] | None:
        self.initialize()
        now = self.clock()
        claim_token = f"processing-retry-{uuid4()}"
        allowed_p2p_json = (
            None
            if allowed_p2p_chat_ids is None
            else json.dumps(sorted(allowed_p2p_chat_ids))
        )
        with self.connect() as conn:
            candidate = conn.execute(
                """
                SELECT r.id FROM processing_retry_attempts r
                JOIN messages m ON m.message_id = r.message_id
                WHERE r.status = 'queued'
                  AND NOT EXISTS (SELECT 1 FROM group_policy_holds h WHERE h.kind = 'retry' AND h.item_id = r.id)
                  AND NOT EXISTS (SELECT 1 FROM group_policy_holds h WHERE h.kind = 'task' AND h.item_id = r.task_id)
                  AND NOT EXISTS (SELECT 1 FROM routing_audits owner WHERE owner.target_task_id = r.task_id AND owner.route_reason = 'coworker_turn')
                  AND (m.chat_type != 'group' OR EXISTS (
                    SELECT 1 FROM chat_policies cp WHERE cp.chat_id = m.chat_id
                  ))
                  AND (? IS NULL OR m.chat_type != 'p2p' OR m.chat_id IN (
                    SELECT value FROM json_each(?)
                  ))
                ORDER BY r.created_at, r.id
                LIMIT 1
                """,
                (allowed_p2p_json, allowed_p2p_json),
            ).fetchone()
            if candidate is None:
                return None
            cursor = conn.execute(
                """
                UPDATE processing_retry_attempts
                SET status = 'claimed', claim_token = ?, run_id = ?, claimed_at = ?
                WHERE id = ? AND status = 'queued'
                """,
                (claim_token, run_id, now, int(candidate["id"])),
            )
            if cursor.rowcount != 1:
                return None
            row = conn.execute(
                "SELECT * FROM processing_retry_attempts WHERE id = ?",
                (int(candidate["id"]),),
            ).fetchone()
        return None if row is None else _row_dict(row)

    def finish_processing_retry(
        self,
        attempt_id: int,
        *,
        claim_token: str,
        status: str,
        error: str | None = None,
    ) -> bool:
        if status not in {"succeeded", "failed", "cancelled"}:
            raise ValueError(f"invalid processing retry completion status: {status}")
        self.initialize()
        with self.connect() as conn:
            attempt = conn.execute(
                "SELECT message_id, revision, task_id, stage FROM processing_retry_attempts WHERE id = ?",
                (attempt_id,),
            ).fetchone()
            cursor = conn.execute(
                """
                UPDATE processing_retry_attempts
                SET status = ?, error = ?, finished_at = ?
                WHERE id = ? AND status = 'claimed' AND claim_token = ?
                """,
                (
                    status,
                    None if error is None else _truncate(error),
                    self.clock(),
                    attempt_id,
                    claim_token,
                ),
            )
            if cursor.rowcount == 1 and status == "succeeded" and attempt is not None:
                conn.execute(
                    """
                    UPDATE actions
                    SET status = 'cancelled', updated_at = ?
                    WHERE kind = 'owner_notification' AND status = 'pending'
                      AND (? IS NULL OR task_id = ?)
                      AND json_extract(payload_json, '$.source_message_id') = ?
                      AND json_extract(payload_json, '$.source_revision') = ?
                      AND json_extract(payload_json, '$.stage') = ?
                    """,
                    (
                        self.clock(),
                        attempt["task_id"],
                        attempt["task_id"],
                        attempt["message_id"],
                        int(attempt["revision"]),
                        attempt["stage"],
                    ),
                )
        return cursor.rowcount == 1

    def requeue_policy_held_retry(self, attempt_id: int, *, claim_token: str) -> bool:
        self.initialize()
        with self.connect() as conn:
            cursor = conn.execute(
                """
                UPDATE processing_retry_attempts
                SET status = 'queued', claim_token = NULL, run_id = NULL, claimed_at = NULL
                WHERE id = ? AND status = 'claimed' AND claim_token = ?
                """,
                (attempt_id, claim_token),
            )
        return cursor.rowcount == 1

    def upsert_resource(
        self,
        resource: ResourceRef,
        *,
        download_status: str,
        path: str | None = None,
        sha256_hex: str | None = None,
        raw: dict[str, Any] | None = None,
    ) -> None:
        self.initialize()
        now = self.clock()
        payload = resource.raw | (raw or {})
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO resources(
                  message_id, file_key, resource_type, download_status, path, sha256, raw_json,
                  created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id, file_key, resource_type) DO UPDATE SET
                  download_status = excluded.download_status,
                  path = excluded.path,
                  sha256 = excluded.sha256,
                  raw_json = excluded.raw_json,
                  updated_at = excluded.updated_at
                """,
                (
                    resource.message_id,
                    resource.file_key,
                    resource.resource_type,
                    download_status,
                    path,
                    sha256_hex,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    now,
                    now,
                ),
            )

    def scrub_sensitive_content(
        self,
        *,
        cutoff: str,
        feedback_cutoff: str,
        now: str,
        replacement_json: str,
        dry_run: bool,
        protect_pending: bool = False,
    ) -> dict[str, int]:
        """Scrub expired content while retaining relational and audit metadata."""
        active_task_for_message = """
            NOT EXISTS (
              SELECT 1
              FROM tasks t
              LEFT JOIN task_messages tm ON tm.task_id = t.id
              WHERE (t.root_message_id = {table}.message_id
                     OR tm.message_id = {table}.message_id)
                AND t.status = 'watching'
                AND t.watch_until IS NOT NULL
                AND julianday(t.watch_until) > julianday(?)
            )
        """
        active_task_by_id = """
            NOT EXISTS (
              SELECT 1 FROM tasks t
              WHERE t.id = {table}.task_id
                AND t.status = 'watching'
                AND t.watch_until IS NOT NULL
                AND julianday(t.watch_until) > julianday(?)
            )
        """
        specs: list[tuple[str, str, str, tuple[Any, ...], str, tuple[Any, ...]]] = [
            (
                "messages",
                "messages",
                "sender_name = NULL, text = NULL, normalized_json = ?, raw_json = ?",
                (replacement_json, replacement_json),
                f"""
                julianday(inserted_at) <= julianday(?)
                AND (sender_name IS NOT NULL OR text IS NOT NULL
                     OR normalized_json != ? OR raw_json != ?)
                AND {active_task_for_message.format(table="messages")}
                """,
                (cutoff, replacement_json, replacement_json, now),
            ),
            (
                "tasks",
                "tasks",
                """task_label = NULL, agent_session_id = NULL,
                   agent_working_dir = NULL, last_user_message = NULL,
                   last_agent_reply = NULL""",
                (),
                """
                julianday(updated_at) <= julianday(?)
                AND (task_label IS NOT NULL OR agent_session_id IS NOT NULL
                     OR agent_working_dir IS NOT NULL
                     OR last_user_message IS NOT NULL OR last_agent_reply IS NOT NULL)
                AND NOT (
                  status = 'watching' AND watch_until IS NOT NULL
                  AND julianday(watch_until) > julianday(?)
                )
                """,
                (cutoff, now),
            ),
            (
                "task_background_versions",
                "task_background_versions",
                "content = NULL, reason = NULL, content_expired_at = ?",
                (now,),
                f"""
                content_expired_at IS NULL
                AND julianday(created_at) <= julianday(?)
                AND (content IS NOT NULL OR reason IS NOT NULL)
                AND {active_task_by_id.format(table="task_background_versions")}
                """,
                (cutoff, now),
            ),
            (
                "task_watch_keys",
                "task_watch_keys",
                "key = printf('retention-pruned:%d:%d', task_id, rowid)",
                (),
                """
                key NOT LIKE 'retention-pruned:%'
                AND EXISTS (
                  SELECT 1 FROM tasks t
                  WHERE t.id = task_watch_keys.task_id
                    AND julianday(t.updated_at) <= julianday(?)
                    AND NOT (
                      t.status = 'watching' AND t.watch_until IS NOT NULL
                      AND julianday(t.watch_until) > julianday(?)
                    )
                )
                """,
                (cutoff, now),
            ),
            (
                "approvals",
                "approvals",
                "payload_json = ?, preview = NULL",
                (replacement_json,),
                f"""
                julianday(COALESCE(resolved_at, created_at)) <= julianday(?)
                AND (payload_json != ? OR preview IS NOT NULL)
                AND {active_task_by_id.format(table="approvals")}
                """,
                (cutoff, replacement_json, now),
            ),
            (
                "actions",
                "actions",
                "payload_json = ?, result_json = NULL",
                (replacement_json,),
                f"""
                julianday(updated_at) <= julianday(?)
                AND (payload_json != ? OR result_json IS NOT NULL)
                AND {active_task_by_id.format(table="actions")}
                """,
                (cutoff, replacement_json, now),
            ),
            (
                "dispatch_attempts",
                "dispatch_attempts",
                """dry_run_result_json = NULL, send_result_json = NULL,
                   readback_result_json = NULL""",
                (),
                """
                julianday(COALESCE(finished_at, started_at)) <= julianday(?)
                AND (dry_run_result_json IS NOT NULL OR send_result_json IS NOT NULL
                     OR readback_result_json IS NOT NULL)
                AND NOT EXISTS (
                  SELECT 1 FROM actions a JOIN tasks t ON t.id = a.task_id
                  WHERE a.id = dispatch_attempts.action_id
                    AND t.status = 'watching' AND t.watch_until IS NOT NULL
                    AND julianday(t.watch_until) > julianday(?)
                )
                """,
                (cutoff, now),
            ),
            (
                "resources",
                "resources",
                "raw_json = ?, file_key = printf('retention-pruned:%d', id)",
                (replacement_json,),
                f"""
                julianday(created_at) <= julianday(?)
                AND (raw_json != ? OR file_key NOT LIKE 'retention-pruned:%')
                AND {active_task_for_message.format(table="resources")}
                """,
                (cutoff, replacement_json, now),
            ),
            (
                "agent_audits",
                "agent_audits",
                """agent_session_id = NULL, input_resource_ids_json = '[]',
                   response_json = NULL, error = NULL, prompt_json = NULL""",
                (),
                f"""
                julianday(created_at) <= julianday(?)
                AND (agent_session_id IS NOT NULL OR input_resource_ids_json != '[]'
                     OR response_json IS NOT NULL OR error IS NOT NULL
                     OR prompt_json IS NOT NULL)
                AND {active_task_by_id.format(table="agent_audits")}
                """,
                (cutoff, now),
            ),
            (
                "approval_commands",
                "approval_commands",
                "command = '[retention_pruned]', result_json = ?",
                (replacement_json,),
                """
                julianday(updated_at) <= julianday(?)
                AND (command != '[retention_pruned]' OR result_json != ?)
                AND NOT EXISTS (
                  SELECT 1
                  FROM approval_feedback af JOIN tasks t ON t.id = af.task_id
                  WHERE af.command_id = approval_commands.message_id
                    AND t.status = 'watching' AND t.watch_until IS NOT NULL
                    AND julianday(t.watch_until) > julianday(?)
                )
                """,
                (cutoff, replacement_json, now),
            ),
            (
                "approval_feedback",
                "approval_feedback",
                """suggested_reply = NULL, final_reply = NULL, note = NULL,
                   content_expired_at = ?""",
                (now,),
                f"""
                content_expired_at IS NULL
                AND julianday(created_at) <= julianday(?)
                AND {active_task_by_id.format(table="approval_feedback")}
                """,
                (feedback_cutoff, now),
            ),
            (
                "message_processing",
                "message_processing",
                "last_error = NULL",
                (),
                """
                last_error IS NOT NULL
                AND julianday(updated_at) <= julianday(?)
                AND NOT EXISTS (
                  SELECT 1
                  FROM tasks t
                  LEFT JOIN task_messages tm ON tm.task_id = t.id
                  WHERE (t.id = message_processing.task_id
                         OR t.root_message_id = message_processing.message_id
                         OR tm.message_id = message_processing.message_id)
                    AND t.status = 'watching' AND t.watch_until IS NOT NULL
                    AND julianday(t.watch_until) > julianday(?)
                )
                """,
                (cutoff, now),
            ),
            (
                "processing_retry_attempts",
                "processing_retry_attempts",
                "reason = NULL, error = NULL, content_expired_at = ?",
                (now,),
                f"""
                content_expired_at IS NULL
                AND julianday(COALESCE(finished_at, created_at)) <= julianday(?)
                AND (reason IS NOT NULL OR error IS NOT NULL)
                AND {active_task_by_id.format(table="processing_retry_attempts")}
                """,
                (cutoff, now),
            ),
        ]
        self.initialize()
        counts: dict[str, int] = {}
        with self.connect() as conn:
            for name, table, set_sql, set_params, where_sql, where_params in specs:
                prefix = PENDING_RETENTION_CTE if protect_pending else ""
                guard = (
                    " AND (" + PENDING_RETENTION_GUARDS[name] + ")"
                    if protect_pending
                    else ""
                )
                if dry_run:
                    row = conn.execute(
                        # Table and clauses come from the fixed retention spec;
                        # all data values remain bound parameters.
                        f"{prefix} SELECT COUNT(*) AS count FROM {table} WHERE {where_sql} {guard}",  # noqa: S608
                        where_params,
                    ).fetchone()
                    counts[name] = int(row["count"])
                    continue
                conn.execute(
                    # Table and clauses come from the fixed retention spec;
                    # all data values remain bound parameters.
                    f"{prefix} UPDATE {table} SET {set_sql} WHERE {where_sql} {guard}",  # noqa: S608
                    (*set_params, *where_params),
                )
                counts[name] = int(conn.execute("SELECT changes()").fetchone()[0])
        return counts

    def pending_retention_identifiers(
        self,
    ) -> tuple[set[str], set[str], set[str], set[str]]:
        """Return IDs for log protection while pending work remains actionable."""
        self.initialize()
        with self.connect() as conn:
            # Every fragment below is a fixed SQL constant, not user input.
            task_rows = conn.execute(
                PENDING_RETENTION_CTE  # noqa: S608
                + "SELECT t.id, t.short_id FROM tasks t JOIN pending_tasks p ON p.task_id = t.id"
            ).fetchall()
            message_rows = conn.execute(
                PENDING_RETENTION_CTE + "SELECT message_id FROM pending_messages"  # noqa: S608
            ).fetchall()
            action_rows = conn.execute(
                PENDING_RETENTION_CTE + "SELECT action_id FROM pending_actions"  # noqa: S608
            ).fetchall()
            approval_rows = conn.execute(
                PENDING_RETENTION_CTE  # noqa: S608
                + "SELECT a.id, a.short_id FROM approvals a JOIN pending_approvals p ON p.approval_id = a.id"
            ).fetchall()
        return (
            {str(value) for row in task_rows for value in (row["id"], row["short_id"])},
            {
                str(row["message_id"])
                for row in message_rows
                if row["message_id"] is not None
            },
            {str(row["action_id"]) for row in action_rows},
            {
                str(value)
                for row in approval_rows
                for value in (row["id"], row["short_id"])
            },
        )

    def list_effective_active_task_identifiers(self, *, now: str) -> set[str]:
        """Return task identifiers whose content is still retention-protected."""
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, short_id
                FROM tasks
                WHERE status = 'watching'
                  AND watch_until IS NOT NULL
                  AND julianday(watch_until) > julianday(?)
                """,
                (now,),
            ).fetchall()
        return {
            identifier
            for row in rows
            for identifier in (str(row["id"]), str(row["short_id"]))
        }

    def list_effective_active_message_ids(self, *, now: str) -> set[str]:
        """Return messages linked to tasks whose content is retention-protected."""
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                WITH active_tasks AS (
                  SELECT id, root_message_id
                  FROM tasks
                  WHERE status = 'watching'
                    AND watch_until IS NOT NULL
                    AND julianday(watch_until) > julianday(?)
                )
                SELECT root_message_id AS message_id
                FROM active_tasks
                WHERE root_message_id IS NOT NULL
                UNION
                SELECT tm.message_id
                FROM task_messages tm
                JOIN active_tasks t ON t.id = tm.task_id
                """,
                (now,),
            ).fetchall()
        return {str(row["message_id"]) for row in rows}

    def list_effective_active_action_ids(self, *, now: str) -> set[str]:
        """Return action identifiers linked to retention-protected tasks."""
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT a.id
                FROM actions a
                JOIN tasks t ON t.id = a.task_id
                WHERE t.status = 'watching'
                  AND t.watch_until IS NOT NULL
                  AND julianday(t.watch_until) > julianday(?)
                """,
                (now,),
            ).fetchall()
        return {str(row["id"]) for row in rows}

    def list_effective_active_approval_identifiers(self, *, now: str) -> set[str]:
        """Return approval identifiers linked to retention-protected tasks."""
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT a.id, a.short_id
                FROM approvals a
                JOIN tasks t ON t.id = a.task_id
                WHERE t.status = 'watching'
                  AND t.watch_until IS NOT NULL
                  AND julianday(t.watch_until) > julianday(?)
                """,
                (now,),
            ).fetchall()
        return {
            identifier
            for row in rows
            for identifier in (str(row["id"]), str(row["short_id"]))
        }

    def list_prunable_resources(
        self, *, cutoff: str, now: str, protect_pending: bool = False
    ) -> list[sqlite3.Row]:
        self.initialize()
        with self.connect() as conn:
            query = (
                (PENDING_RETENTION_CTE if protect_pending else "")  # noqa: S608
                + """
                SELECT r.*
                FROM resources r
                WHERE r.download_status = 'downloaded'
                  AND r.path IS NOT NULL
                  AND julianday(r.updated_at) <= julianday(?)
                  AND NOT EXISTS (
                    SELECT 1
                    FROM tasks t
                    LEFT JOIN task_messages tm ON tm.task_id = t.id
                    WHERE (t.root_message_id = r.message_id OR tm.message_id = r.message_id)
                      AND t.status = 'watching'
                      AND t.watch_until IS NOT NULL
                      AND julianday(t.watch_until) > julianday(?)
                  )
                """
                + (
                    " AND NOT EXISTS (SELECT 1 FROM pending_messages p WHERE p.message_id = r.message_id)"
                    if protect_pending
                    else ""
                )
                + " ORDER BY r.updated_at, r.id"
            )
            return conn.execute(
                query,
                (cutoff, now),
            ).fetchall()

    def mark_resources_expired(self, resource_ids: Iterable[int]) -> int:
        self.initialize()
        ids = list(dict.fromkeys(int(resource_id) for resource_id in resource_ids))
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self.connect() as conn:
            cursor = conn.execute(
                # `placeholders` is generated from integer IDs; values remain
                # bound parameters.
                f"""
                UPDATE resources
                SET download_status = 'expired',
                    path = NULL,
                    updated_at = ?
                WHERE id IN ({placeholders})
                """,  # noqa: S608
                [self.clock(), *ids],
            )
        return int(cursor.rowcount)

    def create_task_for_message(
        self,
        message: NormalizedMessage,
        *,
        watch_until: str,
        task_label: str | None = None,
        agent_working_dir: str | None = None,
    ) -> TaskRecord:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            task_id = self._create_task_for_message(
                conn,
                message,
                watch_until=watch_until,
                task_label=task_label,
                agent_working_dir=agent_working_dir,
                now=now,
            )
        return self.get_task_by_id(task_id)

    def create_task_for_message_and_audit(
        self,
        message: NormalizedMessage,
        *,
        watch_until: str,
        reason: str = "new_trigger",
        candidates_count: int = 0,
        router_called: bool = False,
        matched_by: str = "new_trigger",
        agent_working_dir: str | None = None,
        expected_group_activation_id: int | None = None,
    ) -> tuple[TaskRecord, RouteDecision]:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            task_id = self._create_task_for_message(
                conn,
                message,
                watch_until=watch_until,
                task_label=None,
                agent_working_dir=agent_working_dir,
                now=now,
            )
            if (
                message.chat_type == "group"
                and expected_group_activation_id is not None
            ):
                activation = conn.execute(
                    """
                    SELECT pa.id FROM chat_policies cp
                    JOIN policy_audits pa ON pa.id = (
                      SELECT id FROM policy_audits
                      WHERE scope = 'chat' AND policy_key = 'chat:' || cp.chat_id
                        AND old_json IS NULL AND new_json IS NOT NULL
                      ORDER BY id DESC LIMIT 1
                    )
                    WHERE cp.chat_id = ?
                    """,
                    (message.chat_id,),
                ).fetchone()
                if (
                    activation is None
                    or activation["id"] != expected_group_activation_id
                ):
                    conn.execute(
                        "INSERT OR IGNORE INTO group_policy_holds(kind, item_id, chat_id, created_at) VALUES ('task', ?, ?, ?)",
                        (task_id, message.chat_id or "", now),
                    )
            task = self._get_task_by_id(conn, task_id)
            decision = RouteDecision(
                RouteName.NEW_TASK,
                target_task_id=task.id,
                target_task_short_id=task.short_id,
                reason=reason,
                candidates_count=candidates_count,
                shortcut_hit=False,
                router_called=router_called,
                matched_by=matched_by,
            )
            self._record_routing_audit(
                conn,
                message_id=message.message_id,
                decision=decision,
                revision=message.revision,
            )
        return task, decision

    def attach_message_to_task(
        self, task_id: int, message: NormalizedMessage, *, watch_until: str
    ) -> None:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            self._attach_message_to_task(
                conn, task_id, message, watch_until=watch_until, now=now
            )

    def attach_message_to_task_and_audit(
        self,
        task: TaskRecord,
        message: NormalizedMessage,
        *,
        watch_until: str,
        candidates_count: int,
        matched_by: str,
        reason: str = "deterministic_shortcut",
    ) -> RouteDecision:
        self.initialize()
        now = self.clock()
        decision = RouteDecision(
            RouteName.ATTACH_TASK,
            target_task_id=task.id,
            target_task_short_id=task.short_id,
            reason=reason,
            candidates_count=candidates_count,
            shortcut_hit=True,
            matched_by=matched_by,
        )
        with self.connect() as conn:
            self._attach_message_to_task(
                conn, task.id, message, watch_until=watch_until, now=now
            )
            self._record_routing_audit(
                conn,
                message_id=message.message_id,
                decision=decision,
                revision=message.revision,
            )
        return decision

    def close_task_for_owner_takeover(self, task_id: int) -> None:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            self._close_task_for_owner_takeover(conn, task_id, now=now)

    def close_task_for_owner_escalation(
        self,
        *,
        task_id: int,
        payload: dict[str, Any],
        task_label: str | None = None,
        execution_mode: ExecutionMode = "production",
    ) -> int | None:
        """End automated ownership and atomically queue the manual handoff."""
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            task = conn.execute(
                "SELECT status FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise KeyError(f"task not found: {task_id}")
            if task["status"] != TaskStatus.WATCHING.value:
                return None
            pending_rows = conn.execute(
                "SELECT id FROM approvals WHERE task_id = ? AND status = 'pending'",
                (task_id,),
            ).fetchall()
            pending_approval_ids = [int(row["id"]) for row in pending_rows]
            task_cursor = conn.execute(
                """
                UPDATE tasks
                SET status = ?, task_label = COALESCE(?, task_label), updated_at = ?,
                    closed_at = ?, watch_until = NULL
                WHERE id = ? AND status = ?
                """,
                (
                    TaskStatus.CLOSED.value,
                    None if task_label is None else _truncate(task_label, limit=100),
                    now,
                    now,
                    task_id,
                    TaskStatus.WATCHING.value,
                ),
            )
            if task_cursor.rowcount != 1:
                return None
            conn.execute(
                """
                UPDATE actions
                SET status = ?, updated_at = ?
                WHERE task_id = ? AND kind = ? AND status IN ('pending', 'sending')
                """,
                (
                    ActionStatus.CANCELLED.value,
                    now,
                    task_id,
                    ActionKind.SEND_REPLY.value,
                ),
            )
            conn.execute(
                """
                UPDATE approvals
                SET status = ?, resolved_at = ?
                WHERE task_id = ? AND status = 'pending'
                """,
                (ApprovalStatus.EXPIRED.value, now, task_id),
            )
            self._cancel_pending_actions_for_approvals_locked(
                conn,
                approval_ids=pending_approval_ids,
                now=now,
            )
            return self._create_owner_notification_action_locked(
                conn,
                task_id=task_id,
                payload=payload,
                execution_mode=execution_mode,
                now=now,
            )

    def close_task_by_operator(self, task_id: int | str) -> dict[str, Any]:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            task = self._get_task_by_lookup(conn, task_id)
            if task is None:
                raise KeyError(f"task not found: {task_id}")
            if task.status != TaskStatus.WATCHING.value:
                return {
                    "changed": False,
                    "task": _task_command_summary(task),
                    "previous_status": task.status,
                    "expired_approvals": 0,
                    "cancelled_actions": 0,
                }
            expired_approvals, cancelled_actions = self._close_task_by_operator_locked(
                conn, task.id, now=now
            )
            updated = self._get_task_by_id(conn, task.id)
        return {
            "changed": True,
            "task": _task_command_summary(updated),
            "previous_status": task.status,
            "expired_approvals": expired_approvals,
            "cancelled_actions": cancelled_actions,
        }

    def reopen_task_by_operator(
        self, task_id: int | str, *, watch_until: str
    ) -> dict[str, Any]:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            task = self._get_task_by_lookup(conn, task_id)
            if task is None:
                raise KeyError(f"task not found: {task_id}")
            _require_group_policy_locked(conn, task.chat_id, task.chat_type)
            if task.status == TaskStatus.WATCHING.value:
                if conn.execute(
                    "SELECT 1 FROM group_policy_holds WHERE kind = 'task' AND item_id = ?",
                    (task.id,),
                ).fetchone():
                    conn.execute(
                        "DELETE FROM group_policy_holds WHERE kind = 'task' AND item_id = ?",
                        (task.id,),
                    )
                    conn.execute(
                        "UPDATE tasks SET watch_until = ?, updated_at = ? WHERE id = ?",
                        (watch_until, now, task.id),
                    )
                    return {
                        "changed": True,
                        "task": _task_command_summary(
                            self._get_task_by_id(conn, task.id)
                        ),
                        "previous_status": task.status,
                    }
                return {
                    "changed": False,
                    "task": _task_command_summary(task),
                    "previous_status": task.status,
                }
            conn.execute(
                "DELETE FROM group_policy_holds WHERE kind = 'task' AND item_id = ?",
                (task.id,),
            )
            conn.execute(
                """
                UPDATE tasks
                SET status = ?, updated_at = ?, closed_at = NULL, watch_until = ?
                WHERE id = ?
                """,
                (TaskStatus.WATCHING.value, now, watch_until, task.id),
            )
            updated = self._get_task_by_id(conn, task.id)
        return {
            "changed": True,
            "task": _task_command_summary(updated),
            "previous_status": task.status,
        }

    def update_task_background(
        self,
        task_id: int | str,
        *,
        content: str | None,
        actor: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Append one auditable task-background version without resetting sessions."""

        self.initialize()
        normalized_content = None
        if content is not None and content.strip():
            normalized_content = content.strip()
        normalized_actor = actor.strip()
        if not normalized_actor:
            raise ValueError("task background actor is required")
        normalized_reason = None if reason is None else reason.strip() or None
        now = self.clock()
        with self.connect() as conn:
            task = self._get_task_by_lookup(conn, task_id)
            if task is None:
                raise KeyError(f"task not found: {task_id}")
            current = conn.execute(
                """
                SELECT * FROM task_background_versions
                WHERE task_id = ?
                ORDER BY version DESC
                LIMIT 1
                """,
                (task.id,),
            ).fetchone()
            current_content = None if current is None else current["content"]
            if current_content == normalized_content:
                return {
                    "changed": False,
                    "task": _task_command_summary(task),
                    "background": _task_background_version(current),
                }
            version = 1 if current is None else int(current["version"]) + 1
            cursor = conn.execute(
                """
                INSERT INTO task_background_versions(
                  task_id, version, content, operation, actor, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.id,
                    version,
                    normalized_content,
                    "clear" if normalized_content is None else "set",
                    normalized_actor,
                    normalized_reason,
                    now,
                ),
            )
            conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task.id))
            row = conn.execute(
                "SELECT * FROM task_background_versions WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()
            updated_task = self._get_task_by_id(conn, task.id)
        return {
            "changed": True,
            "task": _task_command_summary(updated_task),
            "background": _task_background_version(row),
        }

    def get_task_background(self, task_id: int) -> str | None:
        """Return only the current non-cleared model-visible content."""

        self.initialize()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT content
                FROM task_background_versions
                WHERE task_id = ?
                ORDER BY version DESC
                LIMIT 1
                """,
                (task_id,),
            ).fetchone()
        if row is None or row["content"] is None:
            return None
        content = str(row["content"]).strip()
        return content or None

    def close_task_for_owner_takeover_and_audit(
        self,
        task: TaskRecord,
        message: NormalizedMessage,
    ) -> RouteDecision:
        self.initialize()
        now = self.clock()
        decision = RouteDecision(
            RouteName.HUMAN_TAKEN_OVER,
            target_task_id=task.id,
            target_task_short_id=task.short_id,
            reason="owner_message_related_to_active_task",
            candidates_count=1,
            matched_by="owner_takeover",
        )
        with self.connect() as conn:
            self._close_task_for_owner_takeover(conn, task.id, now=now)
            self._record_routing_audit(
                conn,
                message_id=message.message_id,
                decision=decision,
                revision=message.revision,
            )
        return decision

    def get_task_by_id(self, task_id: int) -> TaskRecord:
        self.initialize()
        with self.connect() as conn:
            return self._get_task_by_id(conn, task_id)

    def get_task_by_short_id(self, short_id: str) -> TaskRecord | None:
        self.initialize()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE short_id = ?",
                (short_id,),
            ).fetchone()
        return None if row is None else _task_from_row(row)

    def task_is_coworker(self, task_id: int) -> bool:
        self.initialize()
        with self.connect() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM routing_audits WHERE target_task_id = ? AND route_reason = 'coworker_turn' LIMIT 1",
                    (task_id,),
                ).fetchone()
                is not None
            )

    def get_active_tasks_for_chat(self, chat_id: str, *, now: str) -> list[TaskRecord]:
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE chat_id = ?
                  AND status = 'watching'
                  AND NOT EXISTS (SELECT 1 FROM routing_audits owner WHERE owner.target_task_id = tasks.id AND owner.route_reason = 'coworker_turn')
                  AND NOT EXISTS (SELECT 1 FROM group_policy_holds h WHERE h.kind = 'task' AND h.item_id = tasks.id)
                  AND (watch_until IS NULL OR julianday(watch_until) > julianday(?))
                ORDER BY updated_at DESC, id DESC
                """,
                (chat_id, now),
            ).fetchall()
        return [_task_from_row(row) for row in rows]

    def get_active_tasks_by_watch_key(
        self,
        chat_id: str,
        key: str,
        *,
        now: str,
    ) -> list[TaskRecord]:
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.*
                FROM tasks t
                JOIN task_watch_keys wk ON wk.task_id = t.id
                WHERE t.chat_id = ?
                  AND wk.key = ?
                  AND t.status = 'watching'
                  AND NOT EXISTS (SELECT 1 FROM routing_audits owner WHERE owner.target_task_id = t.id AND owner.route_reason = 'coworker_turn')
                  AND NOT EXISTS (SELECT 1 FROM group_policy_holds h WHERE h.kind = 'task' AND h.item_id = t.id)
                  AND (t.watch_until IS NULL OR julianday(t.watch_until) > julianday(?))
                ORDER BY t.updated_at DESC, t.id DESC
                """,
                (chat_id, key, now),
            ).fetchall()
        return [_task_from_row(row) for row in rows]

    def get_latest_task_sender_message_sent_at(
        self,
        task_id: int,
        sender_id: str,
        *,
        exclude_message_id: str | None = None,
    ) -> str | None:
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT m.message_id, m.sent_at
                FROM task_messages tm
                JOIN messages m ON m.message_id = tm.message_id
                WHERE tm.task_id = ?
                  AND m.sender_id = ?
                  AND m.sent_at IS NOT NULL
                  AND (? IS NULL OR m.message_id != ?)
                """,
                (task_id, sender_id, exclude_message_id, exclude_message_id),
            ).fetchall()
        latest_value: str | None = None
        latest_dt: datetime | None = None
        for row in rows:
            sent_at = row["sent_at"]
            parsed = _parse_datetime_or_none(sent_at)
            if parsed is None:
                continue
            if latest_dt is None or parsed > latest_dt:
                latest_dt = parsed
                latest_value = sent_at
        return latest_value

    def get_recent_closed_tasks(
        self, chat_id: str, *, limit: int = 20
    ) -> list[TaskRecord]:
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM tasks
                WHERE chat_id = ?
                  AND status != 'watching'
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (chat_id, limit),
            ).fetchall()
        return [_task_from_row(row) for row in rows]

    def get_related_closed_tasks(
        self,
        message: NormalizedMessage,
        *,
        since: str,
        limit: int = 20,
    ) -> list[TaskRecord]:
        if not message.chat_id:
            return []
        conditions: list[str] = []
        params: list[Any] = [message.chat_id, since]
        if message.sender_id:
            conditions.append(
                """
                EXISTS (
                  SELECT 1 FROM task_watch_keys wk
                  WHERE wk.task_id = t.id AND wk.key = ?
                )
                """
            )
            params.append(f"user:{message.sender_id}")
        if message.thread_id:
            conditions.append("t.thread_id = ?")
            params.append(message.thread_id)
            conditions.append(
                """
                EXISTS (
                  SELECT 1 FROM task_watch_keys wk
                  WHERE wk.task_id = t.id AND wk.key = ?
                )
                """
            )
            params.append(f"thread:{message.thread_id}")
        if message.reply_to_message_id:
            conditions.append(
                """
                EXISTS (
                  SELECT 1 FROM task_messages tm
                  WHERE tm.task_id = t.id AND tm.message_id = ?
                )
                """
            )
            params.append(message.reply_to_message_id)
            conditions.append(
                """
                EXISTS (
                  SELECT 1 FROM task_watch_keys wk
                  WHERE wk.task_id = t.id AND wk.key = ?
                )
                """
            )
            params.append(f"msg:{message.reply_to_message_id}")
        for pattern in _closed_recall_text_patterns(message.text):
            conditions.append(
                """
                (
                  lower(coalesce(t.task_label, '')) LIKE ?
                  OR lower(coalesce(t.last_user_message, '')) LIKE ?
                  OR lower(coalesce(t.last_agent_reply, '')) LIKE ?
                )
                """
            )
            params.extend([pattern, pattern, pattern])
        if not conditions:
            return []
        where_related = " OR ".join(f"({condition})" for condition in conditions)
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                # `where_related` is assembled from fixed predicates and all
                # message values remain bound parameters.
                f"""
                SELECT *
                FROM tasks t
                WHERE t.chat_id = ?
                  AND t.status = 'closed'
                  AND NOT EXISTS (SELECT 1 FROM routing_audits owner WHERE owner.target_task_id = t.id AND owner.route_reason = 'coworker_turn')
                  AND julianday(t.updated_at) >= julianday(?)
                  AND ({where_related})
                ORDER BY t.updated_at DESC, t.id DESC
                LIMIT ?
                """,  # noqa: S608
                params,
            ).fetchall()
        return [_task_from_row(row) for row in rows]

    def find_task_ids_for_message(self, message_id: str) -> list[int]:
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT task_id FROM task_messages WHERE message_id = ? ORDER BY task_id",
                (message_id,),
            ).fetchall()
        return [int(row["task_id"]) for row in rows]

    def find_task_for_sent_action_message(self, message_id: str) -> TaskRecord | None:
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.*, a.result_json
                FROM actions a
                JOIN tasks t ON t.id = a.task_id
                WHERE a.kind = ? AND a.result_json IS NOT NULL
                  AND a.result_json LIKE ?
                ORDER BY a.updated_at DESC, a.id DESC
                """,
                ("send_reply", f"%{message_id}%"),
            ).fetchall()
        matches: dict[int, TaskRecord] = {}
        for row in rows:
            if _action_result_refs_message(row["result_json"], message_id):
                task = _task_from_row(row)
                matches[task.id] = task
        if len(matches) == 1:
            return next(iter(matches.values()))
        return None

    def record_agent_message_for_task(
        self,
        task_id: int,
        message: NormalizedMessage,
        *,
        watch_until: str,
    ) -> None:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            self._record_agent_message_for_task(
                conn, task_id, message, watch_until=watch_until, now=now
            )

    def record_agent_message_for_task_and_audit(
        self,
        task: TaskRecord,
        message: NormalizedMessage,
        *,
        watch_until: str,
    ) -> RouteDecision:
        self.initialize()
        now = self.clock()
        decision = RouteDecision(
            RouteName.IGNORE,
            target_task_id=task.id,
            target_task_short_id=task.short_id,
            reason="self_message",
            matched_by="sent_action",
        )
        with self.connect() as conn:
            self._record_agent_message_for_task(
                conn,
                task.id,
                message,
                watch_until=watch_until,
                now=now,
            )
            self._record_routing_audit(
                conn,
                message_id=message.message_id,
                decision=decision,
                revision=message.revision,
            )
        return decision

    def list_active_watch_targets(self, *, now: str) -> list[dict[str, str | None]]:
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT
                  t.chat_id AS chat_id,
                  t.chat_type AS chat_type,
                  substr(wk.key, ?) AS thread_id
                FROM tasks t
                JOIN task_watch_keys wk ON wk.task_id = t.id
                WHERE t.status = 'watching'
                  AND NOT EXISTS (SELECT 1 FROM routing_audits owner WHERE owner.target_task_id = t.id AND owner.route_reason = 'coworker_turn')
                  AND NOT EXISTS (SELECT 1 FROM group_policy_holds h WHERE h.kind = 'task' AND h.item_id = t.id)
                  AND (t.watch_until IS NULL OR julianday(t.watch_until) > julianday(?))
                  AND t.chat_id IS NOT NULL
                  AND wk.key LIKE 'thread:%'
                  AND length(wk.key) > ?
                UNION
                SELECT DISTINCT
                  t.chat_id AS chat_id,
                  t.chat_type AS chat_type,
                  NULL AS thread_id
                FROM tasks t
                WHERE t.status = 'watching'
                  AND NOT EXISTS (SELECT 1 FROM routing_audits owner WHERE owner.target_task_id = t.id AND owner.route_reason = 'coworker_turn')
                  AND NOT EXISTS (SELECT 1 FROM group_policy_holds h WHERE h.kind = 'task' AND h.item_id = t.id)
                  AND (t.watch_until IS NULL OR julianday(t.watch_until) > julianday(?))
                  AND t.chat_id IS NOT NULL
                  AND NOT EXISTS (
                    SELECT 1
                    FROM task_watch_keys wk
                    WHERE wk.task_id = t.id
                      AND wk.key LIKE 'thread:%'
                  )
                ORDER BY chat_id, thread_id
                """,
                (len("thread:") + 1, now, len("thread:"), now),
            ).fetchall()
            roots = conn.execute(
                """
                SELECT m.message_id, m.chat_id, m.thread_id, m.raw_json, m.is_deleted,
                       t.chat_id AS task_chat_id, t.chat_type AS task_chat_type
                FROM tasks t
                JOIN messages m ON m.message_id = t.root_message_id
                WHERE t.status = 'watching'
                  AND NOT EXISTS (SELECT 1 FROM routing_audits owner WHERE owner.target_task_id = t.id AND owner.route_reason = 'coworker_turn')
                  AND NOT EXISTS (SELECT 1 FROM group_policy_holds h WHERE h.kind = 'task' AND h.item_id = t.id)
                  AND (t.watch_until IS NULL OR julianday(t.watch_until) > julianday(?))
                  AND t.chat_type = 'group'
                  AND EXISTS (
                    SELECT 1 FROM task_watch_keys wk
                    WHERE wk.task_id = t.id AND wk.key LIKE 'thread:%'
                  )
                """,
                (now,),
            ).fetchall()
        targets = {(row["chat_id"], row["chat_type"], row["thread_id"]) for row in rows}
        for root in roots:
            candidate = candidate_from_message(
                dict(root),
                expected_chat_id=root["task_chat_id"],
                chat_type=root["task_chat_type"],
            )
            if candidate is not None and "main" in candidate.locations:
                targets.add((root["task_chat_id"], root["task_chat_type"], None))
        return [
            {"chat_id": chat_id, "chat_type": chat_type, "thread_id": thread_id}
            for chat_id, chat_type, thread_id in sorted(
                targets, key=lambda target: (target[0] or "", target[2] or "")
            )
        ]

    def conversation_thread_is_known(
        self, *, chat_id: str, chat_type: str, thread_id: str
    ) -> bool:
        """Check thread ownership before using a thread-only API."""
        self.initialize()
        with self.connect() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM messages WHERE chat_id = ? AND chat_type = ? "
                    "AND thread_id = ? LIMIT 1",
                    (chat_id, chat_type, thread_id),
                ).fetchone()
                is not None
            )

    def record_routing_audit(
        self,
        *,
        message_id: str,
        decision: RouteDecision,
        revision: int | None = None,
    ) -> None:
        self.initialize()
        with self.connect() as conn:
            self._record_routing_audit(
                conn,
                message_id=message_id,
                decision=decision,
                revision=revision,
            )

    def add_task_watch_keys(self, task_id: int, keys: Iterable[str]) -> None:
        self.initialize()
        unique_keys = sorted(set(keys))
        if not unique_keys:
            return
        with self.connect() as conn:
            self._add_watch_keys(conn, task_id, unique_keys, self.clock())

    def has_resource_eligible_routing_audit(
        self, message_id: str, *, revision: int | None = None
    ) -> bool:
        self.initialize()
        with self.connect() as conn:
            revision_filter = ""
            params: list[Any] = [message_id]
            if revision is not None:
                revision_filter = " AND revision = ?"
                params.append(revision)
            row = conn.execute(
                f"""
                SELECT 1 FROM routing_audits
                WHERE message_id = ?
                  {revision_filter}
                  AND route IN ('new_task', 'attach_task', 'reopen_task', 'ambiguous')
                LIMIT 1
                """,  # noqa: S608
                params,
            ).fetchone()
        return row is not None

    def has_missing_resources(self, resources: Iterable[ResourceRef]) -> bool:
        self.initialize()
        refs = list(resources)
        if not refs:
            return False
        with self.connect() as conn:
            for resource in refs:
                row = conn.execute(
                    """
                    SELECT 1 FROM resources
                    WHERE message_id = ? AND file_key = ? AND resource_type = ?
                    LIMIT 1
                    """,
                    (resource.message_id, resource.file_key, resource.resource_type),
                ).fetchone()
                if row is None:
                    return True
        return False

    def count_pending_actions(self) -> int:
        self.initialize()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM actions WHERE status IN ('pending', 'sending')"
            ).fetchone()
        return int(row["count"])

    def list_dispatchable_actions(
        self,
        *,
        limit: int = 50,
        kind: str | None = None,
        scope: BusinessScope = "all",
        coworker_chat_id: str | None = None,
    ) -> list[ActionRecord]:
        self.initialize()
        if scope not in {"all", "shadow", "coworker"}:
            raise ValueError("unknown business scope")
        with self.connect() as conn:
            # The scope expression comes only from fixed SQL constants.
            query = f"""
            SELECT a.*
            FROM actions a
            WHERE a.status = 'pending'
              AND a.kind IN ('send_reply', 'owner_notification')
              AND (? IS NULL OR a.kind = ?)
              AND NOT EXISTS (SELECT 1 FROM group_policy_holds h WHERE h.kind = 'action' AND h.item_id = a.id)
              AND (a.kind != 'send_reply' OR NOT EXISTS (
                SELECT 1 FROM tasks t WHERE t.id = a.task_id AND t.chat_type = 'group'
                  AND NOT EXISTS (SELECT 1 FROM chat_policies cp WHERE cp.chat_id = t.chat_id)
              ))
            {_COWORKER_ACTION_CHAT}
            {_scope_condition(scope, ACTION_COWORKER_SQL)}
            ORDER BY CASE WHEN a.execution_mode = 'production' THEN 0
                          WHEN a.result_json IS NULL THEN 1 ELSE 2 END,
                     CASE WHEN a.execution_mode = 'dry_run' THEN a.updated_at ELSE a.created_at END,
                     a.created_at, a.id
            LIMIT ?
            """  # noqa: S608
            rows = conn.execute(
                query,
                (kind, kind, coworker_chat_id, coworker_chat_id, limit),
            ).fetchall()
        return [_action_from_row(row) for row in rows]

    def get_action(self, action_id: int) -> ActionRecord | None:
        self.initialize()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
        return None if row is None else _action_from_row(row)

    def group_send_allowed(self, action_id: int, *, allow_held: bool = False) -> bool:
        """Recheck a group's policy and hold immediately before adapter calls."""
        self.initialize()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT a.kind, t.chat_id, t.chat_type,
                       EXISTS(SELECT 1 FROM group_policy_holds h
                              WHERE h.kind = 'action' AND h.item_id = a.id) AS held
                FROM actions a LEFT JOIN tasks t ON t.id = a.task_id
                WHERE a.id = ?
                """,
                (action_id,),
            ).fetchone()
            if row is None or (row["held"] and not allow_held):
                return False
            group_chat_id = _action_group_chat_id_locked(conn, action_id)
            if group_chat_id is None:
                return True
            try:
                _require_group_policy_locked(conn, group_chat_id, "group")
            except ValueError:
                return False
            return True

    def action_revision_is_current(self, action: ActionRecord) -> bool:
        """Return whether a revision-bound action may still cross the send boundary."""

        if action.source_message_id is None or action.source_revision is None:
            return True
        self.initialize()
        with self.connect() as conn:
            return self._action_revision_is_current_locked(conn, action)

    def dispatch_send_block_reason(self, action: ActionRecord) -> str | None:
        """Check the claim and source together immediately before sending."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT a.status, m.revision, m.is_deleted,
                       t.status AS task_status, a.approval_id
                FROM actions a
                LEFT JOIN messages m ON m.message_id = a.source_message_id
                LEFT JOIN tasks t ON t.id = a.task_id
                WHERE a.id = ?
                """,
                (action.id,),
            ).fetchone()
        if row is None or row["status"] != ActionStatus.SENDING.value:
            return "claim_no_longer_current"
        if (
            action.kind == ActionKind.SEND_REPLY.value
            and row["approval_id"] is None
            and row["task_status"]
            in {
                TaskStatus.CLOSED_BY_OWNER.value,
                TaskStatus.HUMAN_TAKEN_OVER.value,
            }
            and action.payload.get("operator_retry") is not True
        ):
            return "task_already_closed"
        if (
            action.source_message_id is not None
            and action.source_revision is not None
            and (row["revision"] != action.source_revision or row["is_deleted"])
        ):
            return "stale_revision_before_send"
        return None

    def get_previous_reply_for_source(
        self, *, message_id: str, before_revision: int
    ) -> dict[str, Any] | None:
        self.initialize()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT id, status, source_revision, target_message_id, payload_json, result_json
                FROM actions
                WHERE kind = 'send_reply'
                  AND status IN ('sent', 'sending', 'failed_needs_review')
                  AND source_message_id = ?
                  AND source_revision IS NOT NULL
                  AND source_revision < ?
                ORDER BY source_revision DESC, updated_at DESC, id DESC
                LIMIT 1
                """,
                (message_id, before_revision),
            ).fetchone()
            if row is None:
                return None
            delivery_status = row["status"]
            if delivery_status != ActionStatus.SENT.value:
                attempt = _latest_dispatch_attempt_locked(
                    conn, action_id=int(row["id"])
                )
                # Delivery can be confirmed before the action finishes readback.
                if attempt is not None and attempt["sent_message_id"]:
                    delivery_status = ActionStatus.SENT.value
        payload = _loads_json_object(row["payload_json"])
        return {
            "action_id": int(row["id"]),
            "status": row["status"],
            "delivery_status": delivery_status,
            "source_revision": int(row["source_revision"]),
            "target_message_id": row["target_message_id"],
            "text": _payload_send_text(payload),
            "payload": payload,
            "result": _loads_json_object(row["result_json"]),
        }

    def _action_revision_is_current_locked(
        self, conn: sqlite3.Connection, action: ActionRecord
    ) -> bool:
        row = conn.execute(
            "SELECT revision, is_deleted FROM messages WHERE message_id = ?",
            (action.source_message_id,),
        ).fetchone()
        return (
            row is not None
            and not bool(row["is_deleted"])
            and int(row["revision"] or 1) == action.source_revision
        )

    def claim_action_for_dispatch(
        self, action_id: int, *, run_id: str | None = None
    ) -> DispatchClaim | None:
        self.initialize()
        now = self.clock()
        claim_token = new_run_id("claim")
        with self.connect() as conn:
            cursor = conn.execute(
                """
                UPDATE actions
                SET status = ?, updated_at = ?
                WHERE id = ? AND status = ?
                  AND NOT EXISTS (SELECT 1 FROM group_policy_holds h WHERE h.kind = 'action' AND h.item_id = actions.id)
                  AND (kind != 'send_reply' OR NOT EXISTS (
                    SELECT 1 FROM tasks t WHERE t.id = actions.task_id AND t.chat_type = 'group'
                      AND NOT EXISTS (SELECT 1 FROM chat_policies cp WHERE cp.chat_id = t.chat_id)
                  ))
                """,
                ("sending", now, action_id, "pending"),
            )
            if cursor.rowcount != 1:
                return None
            attempt_cursor = conn.execute(
                """
                INSERT INTO dispatch_attempts(action_id, run_id, claim_token, status, started_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    action_id,
                    run_id,
                    claim_token,
                    DispatchAttemptStatus.STARTED.value,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
            attempt = conn.execute(
                "SELECT * FROM dispatch_attempts WHERE id = ?",
                (_cursor_lastrowid(attempt_cursor),),
            ).fetchone()
        if row is None or attempt is None:
            return None
        return DispatchClaim(
            action=_action_from_row(row), attempt=_dispatch_attempt_from_row(attempt)
        )

    def list_dispatch_attempts(self, action_id: int) -> list[DispatchAttemptRecord]:
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM dispatch_attempts
                WHERE action_id = ?
                ORDER BY started_at, id
                """,
                (action_id,),
            ).fetchall()
        return [_dispatch_attempt_from_row(row) for row in rows]

    def update_dispatch_attempt(
        self,
        attempt_id: int,
        *,
        status: str,
        dry_run_result: dict[str, Any] | None = None,
        send_result: dict[str, Any] | None = None,
        readback_result: dict[str, Any] | None = None,
        sent_message_id: str | None = None,
        error_stage: str | None = None,
        finish: bool = False,
    ) -> DispatchAttemptRecord:
        self.initialize()
        assignments = ["status = ?"]
        params: list[Any] = [status]
        if dry_run_result is not None:
            assignments.append("dry_run_result_json = ?")
            params.append(json.dumps(dry_run_result, ensure_ascii=False, default=str))
        if send_result is not None:
            assignments.append("send_result_json = ?")
            params.append(json.dumps(send_result, ensure_ascii=False, default=str))
        if readback_result is not None:
            assignments.append("readback_result_json = ?")
            params.append(json.dumps(readback_result, ensure_ascii=False, default=str))
        if sent_message_id is not None:
            assignments.append("sent_message_id = ?")
            params.append(sent_message_id)
        if error_stage is not None:
            assignments.append("error_stage = ?")
            params.append(error_stage)
        if finish or status in {
            DispatchAttemptStatus.READBACK_OK.value,
            DispatchAttemptStatus.FAILED.value,
            DispatchAttemptStatus.UNCERTAIN.value,
        }:
            assignments.append("finished_at = ?")
            params.append(self.clock())
        params.append(attempt_id)
        with self.connect() as conn:
            conn.execute(
                # Assignment names are selected from fixed state transitions;
                # data values remain bound parameters.
                f"UPDATE dispatch_attempts SET {', '.join(assignments)} WHERE id = ?",  # noqa: S608
                params,
            )
            row = conn.execute(
                "SELECT * FROM dispatch_attempts WHERE id = ?", (attempt_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"dispatch attempt not found: {attempt_id}")
        return _dispatch_attempt_from_row(row)

    def get_dispatch_inspection(self, action_id: int) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        with closing(self.connect_readonly()) as conn:
            conn.execute("BEGIN")
            if is_uninitialized_schema(conn):
                return None
            require_current_schema(conn)
            action = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
            if action is None:
                return None
            attempts = conn.execute(
                """
                SELECT *
                FROM dispatch_attempts
                WHERE action_id = ?
                ORDER BY started_at, id
                """,
                (action_id,),
            ).fetchall()
        return {
            "action": _action_record_dict(_action_from_row(action)),
            "attempts": [
                _dispatch_attempt_dict(_dispatch_attempt_from_row(row))
                for row in attempts
            ],
        }

    def find_stale_sending_actions(
        self, *, stale_after_seconds: int = 900, now: str | None = None
    ) -> list[ActionRecord]:
        self.initialize()
        cutoff = _minus_seconds(now or self.clock(), stale_after_seconds)
        with self.connect() as conn:
            rows = conn.execute(
                STALE_SENDING_ACTIONS_SQL,
                (cutoff,),
            ).fetchall()
        return [_action_from_row(row) for row in rows]

    def mark_stale_sending_actions_failed_needs_review(
        self,
        *,
        stale_after_seconds: int = 900,
        now: str | None = None,
        scope: BusinessScope = "all",
        coworker_chat_id: str | None = None,
    ) -> list[dict[str, Any]]:
        self.initialize()
        effective_now = now or self.clock()
        cutoff = _minus_seconds(effective_now, stale_after_seconds)
        recovered: list[dict[str, Any]] = []
        with self.connect() as conn:
            query = (
                STALE_SENDING_ACTIONS_SQL
                + _COWORKER_ACTION_CHAT
                + _scope_condition(scope, ACTION_COWORKER_SQL)
                + " ORDER BY a.updated_at, a.id"
            )
            rows = conn.execute(
                query, (cutoff, coworker_chat_id, coworker_chat_id)
            ).fetchall()
            for row in rows:
                action_id = int(row["id"])
                latest = _latest_dispatch_attempt_locked(conn, action_id=action_id)
                if latest is not None and _attempt_proves_readback(latest):
                    result = _stale_sent_result(row, latest)
                    conn.execute(
                        """
                        UPDATE actions
                        SET status = ?, result_json = ?, updated_at = ?
                        WHERE id = ? AND status = 'sending'
                        """,
                        (
                            ActionStatus.SENT.value,
                            json.dumps(result, ensure_ascii=False, default=str),
                            effective_now,
                            action_id,
                        ),
                    )
                    if latest["finished_at"] is None:
                        conn.execute(
                            "UPDATE dispatch_attempts SET finished_at = ? WHERE id = ?",
                            (effective_now, latest["id"]),
                        )
                    recovered.append(
                        {"action_id": action_id, "status": ActionStatus.SENT.value}
                    )
                    continue

                result = _stale_needs_review_result(row, latest)
                conn.execute(
                    """
                    UPDATE actions
                    SET status = ?, result_json = ?, updated_at = ?
                    WHERE id = ? AND status = 'sending'
                    """,
                    (
                        ActionStatus.FAILED_NEEDS_REVIEW.value,
                        json.dumps(result, ensure_ascii=False, default=str),
                        effective_now,
                        action_id,
                    ),
                )
                if latest is None:
                    conn.execute(
                        """
                        INSERT INTO dispatch_attempts(
                          action_id, run_id, claim_token, status, error_stage, started_at, finished_at
                        ) VALUES (?, NULL, ?, ?, ?, ?, ?)
                        """,
                        (
                            action_id,
                            new_run_id("claim"),
                            DispatchAttemptStatus.UNCERTAIN.value,
                            DispatchErrorStage.RECOVERY.value,
                            effective_now,
                            effective_now,
                        ),
                    )
                elif latest["finished_at"] is None:
                    conn.execute(
                        """
                        UPDATE dispatch_attempts
                        SET status = ?, error_stage = ?, finished_at = ?
                        WHERE id = ?
                        """,
                        (
                            DispatchAttemptStatus.UNCERTAIN.value,
                            DispatchErrorStage.RECOVERY.value,
                            effective_now,
                            latest["id"],
                        ),
                    )
                recovered.append(
                    {
                        "action_id": action_id,
                        "status": ActionStatus.FAILED_NEEDS_REVIEW.value,
                    }
                )
        return recovered

    def retry_dispatch_action(self, action_id: int) -> ActionRecord:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"action not found: {action_id}")
            task = conn.execute(
                "SELECT chat_id, chat_type FROM tasks WHERE id = ?", (row["task_id"],)
            ).fetchone()
            if row["kind"] == "send_reply" and task is not None:
                _require_group_policy_locked(conn, task["chat_id"], task["chat_type"])
            held_row = conn.execute(
                "SELECT chat_id FROM group_policy_holds WHERE kind = 'action' AND item_id = ?",
                (action_id,),
            ).fetchone()
            held = held_row is not None
            if held_row is not None:
                _require_group_policy_locked(conn, held_row["chat_id"], "group")
            if row["status"] not in {
                ActionStatus.FAILED.value,
                ActionStatus.FAILED_NEEDS_REVIEW.value,
            } and not (row["status"] == ActionStatus.PENDING.value and held):
                raise ValueError(
                    "dispatch retry only accepts failed or failed_needs_review actions, or policy-held pending actions"
                )
            if (
                row["source_message_id"] is not None
                and row["source_revision"] is not None
            ):
                payload = _loads_json_object(row["payload_json"])
                payload.setdefault("source_message_id", row["source_message_id"])
                payload.setdefault("source_revision", row["source_revision"])
                if _source_payload_is_stale_locked(conn, payload):
                    raise ValueError(
                        "dispatch retry is bound to a stale message revision"
                    )
            if (
                row["kind"] == ActionKind.SEND_REPLY.value
                and row["task_id"] is not None
                and row["target_message_id"] is not None
                and _has_active_send_reply_action(
                    conn,
                    task_id=int(row["task_id"]),
                    target_message_id=row["target_message_id"],
                    exclude_action_id=action_id,
                    execution_mode=row["execution_mode"],
                    source_message_id=row["source_message_id"],
                    source_revision=row["source_revision"],
                )
            ):
                raise ValueError(
                    "active send action already exists for this task and reply target"
                )
            conn.execute(
                """
                UPDATE actions
                SET status = ?, dry_run = ?, result_json = NULL, updated_at = ?,
                    payload_json = CASE WHEN kind = 'send_reply'
                        THEN json_set(payload_json, '$.operator_retry', json('true'))
                        ELSE payload_json
                    END
                WHERE id = ?
                """,
                (ActionStatus.PENDING.value, 1, now, action_id),
            )
            conn.execute(
                "DELETE FROM group_policy_holds WHERE kind = 'action' AND item_id = ?",
                (action_id,),
            )
            updated = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
        if updated is None:
            raise ValueError(f"action not found: {action_id}")
        return _action_from_row(updated)

    def cancel_dispatch_action(self, action_id: int) -> ActionRecord:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"action not found: {action_id}")
            if row["status"] == ActionStatus.SENT.value:
                raise ValueError("sent actions cannot be cancelled")
            if row["status"] != ActionStatus.CANCELLED.value:
                conn.execute(
                    """
                    UPDATE actions
                    SET status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (ActionStatus.CANCELLED.value, now, action_id),
                )
            conn.execute(
                "UPDATE coworker_delegations SET status = 'failed', updated_at = ? WHERE request_action_id = ? AND status = 'pending'",
                (now, action_id),
            )
            updated = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
        if updated is None:
            raise ValueError(f"action not found: {action_id}")
        return _action_from_row(updated)

    def mark_action_sent_after_evidence(
        self,
        action_id: int,
        *,
        sent_message_id: str,
        result: dict[str, Any],
        run_id: str | None = None,
        readback_message: NormalizedMessage | None = None,
        watch_until: str | None = None,
    ) -> ActionRecord:
        self.initialize()
        if not sent_message_id:
            raise ValueError("sent_message_id is required")
        readback = result.get("readback")
        if not isinstance(readback, dict):
            raise ValueError("readback evidence is required before marking sent")
        readback = cast(dict[str, Any], readback)
        if readback.get("ok") is not True:
            raise ValueError("readback evidence is required before marking sent")
        now = self.clock()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"action not found: {action_id}")
            if row["status"] == ActionStatus.CANCELLED.value:
                raise ValueError("cancelled actions cannot be marked sent")
            if row["execution_mode"] == "dry_run":
                raise ValueError("dry-run actions cannot be marked sent")
            result_with_id = dict(result)
            result_with_id["sent_message_id"] = sent_message_id
            if readback_message is not None:
                readback_result = dict(readback)
                readback_result["inserted"] = self._upsert_message_locked(
                    conn, readback_message, now=now
                )
                result_with_id["readback"] = readback_result
                readback = readback_result
                if (
                    row["kind"] == ActionKind.SEND_REPLY.value
                    and row["task_id"] is not None
                    and watch_until is not None
                ):
                    self._record_agent_message_for_task(
                        conn,
                        int(row["task_id"]),
                        readback_message,
                        watch_until=watch_until,
                        now=now,
                    )
            latest = _latest_dispatch_attempt_locked(conn, action_id=action_id)
            if latest is None:
                conn.execute(
                    """
                    INSERT INTO dispatch_attempts(
                      action_id, run_id, claim_token, status, readback_result_json,
                      sent_message_id, error_stage, started_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        action_id,
                        run_id,
                        new_run_id("claim"),
                        DispatchAttemptStatus.READBACK_OK.value,
                        json.dumps(readback, ensure_ascii=False, default=str),
                        sent_message_id,
                        DispatchErrorStage.RECOVERY.value,
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE dispatch_attempts
                    SET status = ?, readback_result_json = ?, sent_message_id = ?, error_stage = NULL, finished_at = ?
                    WHERE id = ?
                    """,
                    (
                        DispatchAttemptStatus.READBACK_OK.value,
                        json.dumps(readback, ensure_ascii=False, default=str),
                        sent_message_id,
                        now,
                        latest["id"],
                    ),
                )
            conn.execute(
                """
                UPDATE actions
                SET status = ?, result_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    ActionStatus.SENT.value,
                    json.dumps(result_with_id, ensure_ascii=False, default=str),
                    now,
                    action_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
        if updated is None:
            raise ValueError(f"action not found: {action_id}")
        return _action_from_row(updated)

    def record_action_preview(self, action_id: int, result: dict[str, Any]) -> None:
        self.initialize()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE actions
                SET result_json = ?, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (
                    json.dumps(result, ensure_ascii=False, default=str),
                    self.clock(),
                    action_id,
                ),
            )

    def finish_action(
        self,
        action_id: int,
        *,
        status: str,
        result: dict[str, Any],
    ) -> None:
        self.initialize()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE actions
                SET status = ?, result_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    json.dumps(result, ensure_ascii=False, default=str),
                    self.clock(),
                    action_id,
                ),
            )

    def finish_claimed_action(
        self,
        action_id: int,
        *,
        attempt_id: int,
        status: str,
        result: dict[str, Any],
    ) -> ActionRecord | None:
        self.initialize()
        with self.connect() as conn:
            latest = _latest_dispatch_attempt_locked(conn, action_id=action_id)
            if latest is None or int(latest["id"]) != attempt_id:
                return None
            cursor = conn.execute(
                """
                UPDATE actions
                SET status = ?, result_json = ?, updated_at = ?
                WHERE id = ? AND status = 'sending'
                """,
                (
                    status,
                    json.dumps(result, ensure_ascii=False, default=str),
                    self.clock(),
                    action_id,
                ),
            )
            if cursor.rowcount != 1:
                # An edit or owner takeover can fence an in-flight send.
                # A message ID on the same attempt confirms delivery.
                row = conn.execute(
                    "SELECT * FROM actions WHERE id = ?", (action_id,)
                ).fetchone()
                if not (
                    row is not None
                    and status == ActionStatus.SENT.value
                    and row["status"]
                    in {
                        ActionStatus.FAILED_NEEDS_REVIEW.value,
                        ActionStatus.CANCELLED.value,
                    }
                    and latest["sent_message_id"]
                    and result.get("sent_message_id") == latest["sent_message_id"]
                ):
                    return None
                existing_result = _loads_json_object(row["result_json"])
                merged_result = {**existing_result, **result}
                warnings = list(
                    dict.fromkeys(
                        [
                            *(
                                existing_result.get("warnings", [])
                                if isinstance(existing_result.get("warnings"), list)
                                else []
                            ),
                            *(
                                result.get("warnings", [])
                                if isinstance(result.get("warnings"), list)
                                else []
                            ),
                        ]
                    )
                )
                if warnings:
                    merged_result["warnings"] = warnings
                cursor = conn.execute(
                    """
                    UPDATE actions
                    SET status = ?, result_json = ?, updated_at = ?
                    WHERE id = ? AND status = ?
                    """,
                    (
                        ActionStatus.SENT.value,
                        json.dumps(merged_result, ensure_ascii=False, default=str),
                        self.clock(),
                        action_id,
                        row["status"],
                    ),
                )
                if cursor.rowcount != 1:
                    return None
            row = conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
        return None if row is None else _action_from_row(row)

    def expire_pending_approvals(
        self, *, now: str | None = None, scope: BusinessScope = "all"
    ) -> int:
        self.initialize()
        effective_now = now or self.clock()
        with self.connect() as conn:
            return self._expire_pending_approvals_locked(
                conn, now=effective_now, scope=scope
            )

    def replay_summary(
        self, message_id: str, *, now: str | None = None
    ) -> dict[str, Any] | None:
        self.initialize()
        effective_now = now or self.clock()
        with self.connect() as conn:
            message = conn.execute(
                """
                SELECT message_id, chat_id, chat_type, sender_id, sender_role, sent_at, text,
                       is_deleted, revision
                FROM messages
                WHERE message_id = ?
                """,
                (message_id,),
            ).fetchone()
            if message is None:
                return None
            audits = conn.execute(
                """
                SELECT revision, route, route_reason, candidates_count, shortcut_hit, router_called, matched_by,
                       target_task_id, created_at
                FROM routing_audits
                WHERE message_id = ?
                ORDER BY created_at, id
                """,
                (message_id,),
            ).fetchall()
            processing = conn.execute(
                """
                SELECT id, message_id, revision, task_id, stage, status, attempt_count,
                       last_error, terminal_reason, created_at, updated_at
                FROM message_processing
                WHERE message_id = ?
                ORDER BY revision, updated_at, id
                """,
                (message_id,),
            ).fetchall()
            task_ids = self.find_task_ids_for_message(message_id)
            actions = conn.execute(
                """
                SELECT id, kind, status, task_id, target_message_id,
                       source_message_id, source_revision, payload_json, result_json, updated_at
                FROM actions
                WHERE target_message_id = ?
                   OR task_id IN (
                        SELECT task_id FROM task_messages WHERE message_id = ?
                   )
                ORDER BY created_at, id
                """,
                (message_id, message_id),
            ).fetchall()
            approvals = conn.execute(
                """
                SELECT id, short_id, task_id, kind, status, preview,
                       source_message_id, source_revision, payload_json,
                       created_at, expires_at, resolved_at
                FROM approvals
                WHERE task_id IN (
                    SELECT task_id FROM task_messages WHERE message_id = ?
                )
                ORDER BY created_at, id
                """,
                (message_id,),
            ).fetchall()
        return {
            "message": _row_dict(message),
            "routing_audits": [_row_dict(row) for row in audits],
            "processing": [_row_dict(row) for row in processing],
            "task_ids": task_ids,
            "approvals": [
                _approval_read_model(
                    row, now=effective_now, json_columns=("payload_json",)
                )
                for row in approvals
            ],
            "actions": [
                _json_row_dict(row, "payload_json", "result_json") for row in actions
            ],
        }

    def list_task_message_ids(self, task_id: int) -> list[str]:
        self.initialize()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT tm.message_id
                FROM task_messages tm
                JOIN messages m ON m.message_id = tm.message_id
                WHERE tm.task_id = ?
                ORDER BY COALESCE(m.sent_at, tm.created_at), tm.created_at, tm.message_id
                """,
                (task_id,),
            ).fetchall()
        return [row["message_id"] for row in rows]

    def count_task_messages_by_task_ids(
        self, task_ids: Iterable[int]
    ) -> dict[int, int]:
        ids = list(dict.fromkeys(int(task_id) for task_id in task_ids))
        if not ids:
            return {}
        self.initialize()
        placeholders = ",".join("?" for _ in ids)
        with self.connect() as conn:
            rows = conn.execute(
                # `placeholders` is generated from integer task IDs.
                f"""
                SELECT task_id, COUNT(*) AS message_count
                FROM task_messages
                WHERE task_id IN ({placeholders})
                GROUP BY task_id
                """,  # noqa: S608
                ids,
            ).fetchall()
        counts = {int(row["task_id"]): int(row["message_count"]) for row in rows}
        return {task_id: counts.get(task_id, 0) for task_id in ids}

    def list_recent_task_context(
        self, task_ids: Iterable[int], *, messages_per_task: int = 5
    ) -> dict[int, dict[str, Any]]:
        ids = list(dict.fromkeys(int(task_id) for task_id in task_ids))
        if not ids:
            return {}
        limit = max(0, int(messages_per_task))
        self.initialize()
        placeholders = ",".join("?" for _ in ids)
        contexts: dict[int, dict[str, Any]] = {
            task_id: {
                "message_count": 0,
                "truncated": False,
                "recent_messages": [],
            }
            for task_id in ids
        }
        with self.connect() as conn:
            count_rows = conn.execute(
                # `placeholders` is generated from integer task IDs.
                f"""
                SELECT task_id, COUNT(*) AS message_count
                FROM task_messages
                WHERE task_id IN ({placeholders})
                GROUP BY task_id
                """,  # noqa: S608
                ids,
            ).fetchall()
            for row in count_rows:
                contexts[int(row["task_id"])]["message_count"] = int(
                    row["message_count"]
                )

            recent_rows: list[sqlite3.Row] = []
            if limit > 0:
                recent_rows = conn.execute(
                    # `placeholders` is generated from integer task IDs.
                    f"""
                    SELECT task_id, message_id, role, task_message_created_at,
                           chat_id, chat_type, sender_id, sender_name, sender_role,
                           sent_at, thread_id, reply_to_message_id, text,
                           context_rank
                    FROM (
                        SELECT tm.task_id, tm.message_id, tm.role,
                               tm.created_at AS task_message_created_at,
                               m.chat_id, m.chat_type, m.sender_id,
                               m.sender_name, m.sender_role, m.sent_at, m.thread_id,
                               m.reply_to_message_id, m.text,
                               ROW_NUMBER() OVER (
                                   PARTITION BY tm.task_id
                                   ORDER BY COALESCE(m.sent_at, tm.created_at) DESC,
                                            tm.created_at DESC,
                                            tm.message_id DESC
                               ) AS context_rank
                        FROM task_messages tm
                        LEFT JOIN messages m ON m.message_id = tm.message_id
                        WHERE tm.task_id IN ({placeholders})
                    ) AS ranked
                    WHERE context_rank <= ?
                    ORDER BY task_id, context_rank DESC
                    """,  # noqa: S608
                    [*ids, limit],
                ).fetchall()

        for row in recent_rows:
            task_id = int(row["task_id"])
            contexts[task_id]["recent_messages"].append(_task_context_message(row))

        for task_id in ids:
            context = contexts[task_id]
            context["truncated"] = context["message_count"] > len(
                context["recent_messages"]
            )

        return contexts

    def list_resources_for_messages(
        self, message_ids: Iterable[str]
    ) -> list[sqlite3.Row]:
        self.initialize()
        ids = list(dict.fromkeys(message_ids))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self.connect() as conn:
            return conn.execute(
                # `placeholders` is generated from message IDs and values stay
                # bound parameters.
                f"""
                SELECT *
                FROM resources
                WHERE message_id IN ({placeholders})
                ORDER BY message_id, id
                """,  # noqa: S608
                ids,
            ).fetchall()

    def get_initialized_agent_session_id(
        self, task_id: int, *, backend_provider: str
    ) -> str | None:
        self.initialize()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT agent_session_id, agent_session_provider FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            return None
        session_id = row["agent_session_id"]
        if not session_id:
            return None
        if row["agent_session_provider"] != backend_provider:
            return None
        return str(session_id)

    def set_task_agent_session_id(
        self, task_id: int, session_id: str, *, backend_provider: str
    ) -> None:
        self.initialize()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET agent_session_id = ?, agent_session_provider = ?, updated_at = ?
                WHERE id = ?
                """,
                (session_id, backend_provider, self.clock(), task_id),
            )

    def update_task_after_agent(
        self,
        *,
        task_id: int,
        task_label: str | None = None,
        status: str | None = None,
        watch_until: str | None = None,
    ) -> None:
        self.initialize()
        assignments = ["updated_at = ?"]
        params: list[Any] = [self.clock()]
        if task_label is not None:
            assignments.append("task_label = ?")
            params.append(_truncate(task_label, limit=100))
        if status is not None:
            assignments.append("status = ?")
            params.append(status)
            if not LifecycleStatePolicy.task_status_closes_at(status):
                assignments.append("closed_at = NULL")
            else:
                assignments.append("closed_at = ?")
                params.append(self.clock())
        if watch_until is not None:
            assignments.append("watch_until = ?")
            params.append(watch_until)
        params.append(task_id)
        with self.connect() as conn:
            conn.execute(
                # Assignment names are selected from fixed task state fields;
                # data values remain bound parameters.
                f"""
                UPDATE tasks SET {", ".join(assignments)}
                WHERE id = ? AND status NOT IN ('closed_by_owner', 'human_taken_over')
                """,  # noqa: S608
                params,
            )

    def record_agent_audit(
        self,
        *,
        backend_provider: str,
        request_type: str,
        task_id: int | None,
        agent_session_id: str | None,
        input_message_ids: Iterable[str],
        input_resource_ids: Iterable[str],
        input_message_revisions: Iterable[int] | None = None,
        prompt_version: str | None = None,
        prompt_hash: str | None = None,
        response: dict[str, Any] | None = None,
        error: str | None = None,
        latency_ms: int | None = None,
        prompt: dict[str, Any] | None = None,
        tool_permissions_profile: str | None = None,
    ) -> None:
        self.initialize()
        message_ids = list(input_message_ids)
        with self.connect() as conn:
            if input_message_revisions is None:
                revisions: list[int] = []
                for message_id in message_ids:
                    row = conn.execute(
                        "SELECT revision FROM messages WHERE message_id = ?",
                        (message_id,),
                    ).fetchone()
                    revisions.append(1 if row is None else int(row["revision"] or 1))
            else:
                revisions = list(input_message_revisions)
            conn.execute(
                """
                INSERT INTO agent_audits(
                  backend_provider, request_type, prompt_version, prompt_hash, task_id, agent_session_id, input_message_ids_json,
                  input_message_revisions_json,
                  input_resource_ids_json, response_json, error, latency_ms, prompt_json,
                  tool_permissions_profile, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    backend_provider,
                    request_type,
                    prompt_version,
                    prompt_hash,
                    task_id,
                    agent_session_id,
                    json.dumps(message_ids, ensure_ascii=False, default=str),
                    json.dumps(revisions, ensure_ascii=False, default=str),
                    json.dumps(
                        list(input_resource_ids), ensure_ascii=False, default=str
                    ),
                    None
                    if response is None
                    else json.dumps(response, ensure_ascii=False, default=str),
                    error,
                    latency_ms,
                    None
                    if prompt is None
                    else json.dumps(prompt, ensure_ascii=False, default=str),
                    tool_permissions_profile,
                    self.clock(),
                ),
            )

    def create_send_reply_action(
        self,
        *,
        task_id: int,
        target_message_id: str,
        payload: dict[str, Any],
        approval_id: int | None = None,
        execution_mode: ExecutionMode = "production",
    ) -> int | None:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            payload = _bind_payload_to_latest_external_message_locked(
                conn, task_id=task_id, payload=payload
            )
            payload = _bind_unique_reply_destination_locked(
                conn,
                task_id=task_id,
                target_message_id=target_message_id,
                payload=payload,
            )
            return self._create_send_reply_action_locked(
                conn,
                task_id=task_id,
                target_message_id=target_message_id,
                payload=payload,
                approval_id=approval_id,
                execution_mode=execution_mode,
                now=now,
            )

    def create_coworker_delegation_action(
        self,
        *,
        delegation: CoworkerDelegationSpec,
        task_id: int,
        target_message_id: str,
        payload: dict[str, Any],
        execution_mode: ExecutionMode,
    ) -> int:
        """Commit the outgoing action and its correlation record together."""
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            bound = _bind_payload_to_latest_external_message_locked(
                conn, task_id=task_id, payload=payload
            )
            bound = _bind_unique_reply_destination_locked(
                conn,
                task_id=task_id,
                target_message_id=target_message_id,
                payload=bound,
            )
            action_id = self._create_send_reply_action_locked(
                conn,
                task_id=task_id,
                target_message_id=target_message_id,
                payload=bound,
                approval_id=None,
                execution_mode=execution_mode,
                now=now,
            )
            if action_id is None:
                raise ValueError("delegation send action already exists")
            self._insert_coworker_delegation_locked(
                conn,
                delegation=delegation,
                task_id=task_id,
                action_id=action_id,
                approval_id=None,
                now=now,
            )
            return action_id

    def _insert_coworker_delegation_locked(
        self,
        conn: sqlite3.Connection,
        *,
        delegation: CoworkerDelegationSpec,
        task_id: int,
        action_id: int | None,
        approval_id: int | None,
        now: str,
    ) -> None:
        session = conn.execute(
            "SELECT chat_id FROM coworker_sessions WHERE id = ? AND state = 'active'",
            (delegation.session_id,),
        ).fetchone()
        task = conn.execute(
            "SELECT chat_id FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if session is None or task is None or session["chat_id"] != task["chat_id"]:
            raise ValueError("delegation session and task do not share an active group")
        if conn.execute(
            "SELECT 1 FROM coworker_delegations WHERE session_id = ? AND peer_id = ? AND status = 'pending'",
            (delegation.session_id, delegation.peer_id),
        ).fetchone():
            raise ValueError("a delegation to this peer is already pending")
        cutoff = shift_instant(
            now, delta=-timedelta(seconds=delegation.rate_window_seconds)
        )
        recent = conn.execute(
            "SELECT COUNT(*) FROM coworker_delegations WHERE session_id = ? AND peer_id = ? AND julianday(created_at) >= julianday(?)",
            (delegation.session_id, delegation.peer_id, cutoff),
        ).fetchone()[0]
        if int(recent) >= delegation.rate_limit:
            raise ValueError("delegation rate limit reached")
        conn.execute(
            """
            INSERT INTO coworker_delegations(id, session_id, peer_id, hop, request_action_id, request_approval_id, status, deadline, timeout_seconds, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
            """,
            (
                delegation.id,
                delegation.session_id,
                delegation.peer_id,
                delegation.hop,
                action_id,
                approval_id,
                delegation.deadline,
                delegation.timeout_seconds,
                now,
                now,
            ),
        )

    def _link_coworker_approval_locked(
        self,
        conn: sqlite3.Connection,
        *,
        payload: dict[str, Any],
        approval_id: int,
        action_id: int,
        now: str,
    ) -> None:
        if payload.get("source") != "coworker_delegate_approval":
            return
        cursor = conn.execute(
            "UPDATE coworker_delegations SET request_action_id = ?, updated_at = ? WHERE id = ? AND request_approval_id = ? AND status = 'pending'",
            (action_id, now, payload.get("coworker_delegation_id"), approval_id),
        )
        if cursor.rowcount != 1:
            raise ValueError("delegation approval is missing its pending correlation")

    def expire_coworker_delegations(self) -> int:
        """Queue one timeout reply only after a delegation was actually sent."""
        self.initialize()
        now = self.clock()
        now_instant = parse_instant_or_none(now)
        if now_instant is None:
            raise ValueError("invalid clock while checking delegations")
        count = 0
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE coworker_delegations SET status = 'failed', updated_at = ?
                WHERE status = 'pending' AND request_approval_id IN
                  (SELECT id FROM approvals WHERE status IN ('rejected', 'expired'))
                """,
                (now,),
            )
            conn.execute(
                """
                UPDATE coworker_delegations SET status = 'failed', updated_at = ?
                WHERE status = 'pending' AND request_action_id IN
                  (SELECT id FROM actions WHERE status = 'cancelled')
                """,
                (now,),
            )
            rows = conn.execute(
                """
                SELECT d.*, a.task_id, a.target_message_id, a.payload_json,
                       a.execution_mode, a.updated_at AS sent_at
                FROM coworker_delegations d JOIN actions a ON a.id = d.request_action_id
                JOIN coworker_sessions s ON s.id = d.session_id
                WHERE d.status = 'pending' AND a.status = 'sent'
                  AND NOT EXISTS (
                    SELECT 1 FROM coworker_events e
                    WHERE e.app_id = s.app_id AND e.chat_id = s.chat_id AND e.topic_key = s.thread_id
                      AND e.status IN ('queued', 'processing')
                  )
                """
            ).fetchall()
            for row in rows:
                deadline = str(row["deadline"])
                if not row["timer_started"]:
                    deadline = shift_instant(
                        str(row["sent_at"]),
                        delta=timedelta(seconds=int(row["timeout_seconds"])),
                    )
                    conn.execute(
                        "UPDATE coworker_delegations SET deadline = ?, timer_started = 1, updated_at = ? WHERE id = ?",
                        (deadline, now, row["id"]),
                    )
                deadline_instant = parse_instant_or_none(deadline)
                if deadline_instant is None or deadline_instant > now_instant:
                    continue
                payload = _loads_json_object(row["payload_json"])
                peer_name = str(payload.get("coworker_peer_name") or "伙伴")[:100]
                payload.update(
                    {
                        "text": f"伙伴 {peer_name} 在约定时间内没有回复（协作 ID：{row['id']}）。",
                        "source": "coworker_timeout",
                    }
                )
                self._create_send_reply_action_locked(
                    conn,
                    task_id=int(row["task_id"]),
                    target_message_id=str(row["target_message_id"]),
                    payload=payload,
                    approval_id=None,
                    execution_mode=cast(ExecutionMode, row["execution_mode"]),
                    now=now,
                )
                conn.execute(
                    "UPDATE coworker_delegations SET status = 'timed_out', updated_at = ? WHERE id = ? AND status = 'pending'",
                    (now, row["id"]),
                )
                count += 1
        return count

    def create_owner_notification_action(
        self,
        *,
        task_id: int | None,
        payload: dict[str, Any],
        execution_mode: ExecutionMode = "production",
    ) -> int:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            if task_id is not None:
                payload = _bind_payload_to_latest_external_message_locked(
                    conn, task_id=task_id, payload=payload
                )
            return self._create_owner_notification_action_locked(
                conn,
                task_id=task_id,
                payload=payload,
                execution_mode=execution_mode,
                now=now,
            )

    def create_send_reply_approval(
        self,
        *,
        task_id: int,
        preview: str,
        payload: dict[str, Any],
        notify_payload: dict[str, Any] | None = None,
        approval_timeout_hours: int | None = 24,
        execution_mode: ExecutionMode = "production",
        coworker_delegation: CoworkerDelegationSpec | None = None,
    ) -> int:
        self.initialize()
        now = self.clock()
        expires_at = (
            None
            if approval_timeout_hours is None
            else _plus_hours(now, approval_timeout_hours)
        )
        with self.connect() as conn:
            payload = _bind_payload_to_latest_external_message_locked(
                conn, task_id=task_id, payload=payload
            )
            payload = _mark_coworker_payload(conn, payload, task_id=task_id)
            target = payload.get("reply_target_message_id") or payload.get(
                "target_message_id"
            )
            if isinstance(target, str) and target:
                payload = _bind_unique_reply_destination_locked(
                    conn, task_id=task_id, target_message_id=target, payload=payload
                )
            source_message_id = _payload_source_message_id(payload)
            source_revision = _payload_source_revision(payload)
            short_id = self._unique_short_id_in_table(
                conn, "approvals", "a", f"{task_id}:{preview}:{now}"
            )
            cursor = conn.execute(
                """
                INSERT INTO approvals(
                  short_id, task_id, kind, status, payload_json, preview,
                  source_message_id, source_revision, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    short_id,
                    task_id,
                    ApprovalKind.SEND_REPLY.value,
                    ApprovalStatus.PENDING.value,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    preview,
                    source_message_id,
                    source_revision,
                    now,
                    expires_at,
                ),
            )
            approval_id = _cursor_lastrowid(cursor)
            if coworker_delegation is not None:
                self._insert_coworker_delegation_locked(
                    conn,
                    delegation=coworker_delegation,
                    task_id=task_id,
                    action_id=None,
                    approval_id=approval_id,
                    now=now,
                )
            if notify_payload is not None:
                self._create_owner_notification_action_locked(
                    conn,
                    task_id=task_id,
                    approval_id=approval_id,
                    payload=_approval_notification_payload(
                        notify_payload,
                        approval_short_id=short_id,
                        approval_payload=payload,
                    ),
                    execution_mode=execution_mode,
                    now=now,
                )
        return approval_id

    def invalidate_stale_revision_side_effects(
        self,
        *,
        message_id: str,
        current_revision: int,
        reason: str = "stale_revision",
    ) -> dict[str, int]:
        """Fence approvals/actions created by an older source-message revision."""

        self.initialize()
        now = self.clock()
        cancelled_actions = 0
        uncertain_actions = 0
        expired_approvals = 0
        with self.connect() as conn:
            approval_rows = conn.execute(
                """
                SELECT id
                FROM approvals
                WHERE source_message_id = ?
                  AND source_revision IS NOT NULL
                  AND source_revision != ?
                  AND status = 'pending'
                """,
                (message_id, current_revision),
            ).fetchall()
            for row in approval_rows:
                cursor = conn.execute(
                    """
                    UPDATE approvals
                    SET status = 'expired', resolved_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (now, row["id"]),
                )
                if cursor.rowcount != 1:
                    continue
                expired_approvals += 1
                cancelled_actions += self._cancel_pending_actions_for_approvals_locked(
                    conn, approval_ids=[int(row["id"])], now=now
                )

            pending_rows = conn.execute(
                """
                SELECT id
                FROM actions
                WHERE source_message_id = ?
                  AND source_revision IS NOT NULL
                  AND source_revision != ?
                  AND status IN ('pending', 'failed')
                """,
                (message_id, current_revision),
            ).fetchall()
            for row in pending_rows:
                cursor = conn.execute(
                    """
                    UPDATE actions
                    SET status = 'cancelled',
                        result_json = ?,
                        updated_at = ?
                    WHERE id = ? AND status IN ('pending', 'failed')
                    """,
                    (
                        json.dumps(
                            {"reason": reason, "source_message_id": message_id},
                            ensure_ascii=False,
                        ),
                        now,
                        row["id"],
                    ),
                )
                cancelled_actions += int(cursor.rowcount)

            sending_rows = conn.execute(
                """
                SELECT id, result_json
                FROM actions
                WHERE source_message_id = ?
                  AND source_revision IS NOT NULL
                  AND source_revision != ?
                  AND status = 'sending'
                """,
                (message_id, current_revision),
            ).fetchall()
            for row in sending_rows:
                result = _loads_json_object(row["result_json"])
                result.update(
                    {
                        "reason": reason,
                        "source_message_id": message_id,
                        "no_retry": True,
                    }
                )
                cursor = conn.execute(
                    """
                    UPDATE actions
                    SET status = 'failed_needs_review', result_json = ?, updated_at = ?
                    WHERE id = ? AND status = 'sending'
                    """,
                    (json.dumps(result, ensure_ascii=False), now, row["id"]),
                )
                uncertain_actions += int(cursor.rowcount)
        return {
            "expired_approvals": expired_approvals,
            "cancelled_actions": cancelled_actions,
            "uncertain_actions": uncertain_actions,
        }

    def apply_approval_command(
        self,
        *,
        message_id: str,
        command: str,
        verb: str,
        target_id: str,
        final_reply: str | None = None,
        reply_location: str | None = None,
        keep_watching_until: str | None = None,
        actor: str = "owner",
        feedback_reason: FeedbackReason | None = None,
        note: str | None = None,
        execution_mode: ExecutionMode = "production",
        requested_outcome: ApprovalOutcome | None = None,
        expected_target_binding: ApprovalTargetBinding | None = None,
        scope: BusinessScope = "all",
    ) -> dict[str, Any]:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if scope != "all" and verb in {"approve", "reject", "send"}:
                target_mode = self._approval_target_mode_locked(conn, target_id)
                if target_mode != scope:
                    return {
                        "status": "ignored_scope",
                        "result": {
                            "error": "target is unavailable in the current business mode"
                        },
                    }
            keep_watching_reject_task_id = self._keep_watching_reject_task_id_locked(
                conn,
                verb=verb,
                target_id=target_id,
            )
            self._expire_pending_approvals_locked(
                conn,
                now=now,
                exclude_task_id=keep_watching_reject_task_id,
                scope=scope,
            )
            existing = conn.execute(
                "SELECT status, result_json FROM approval_commands WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if existing is not None:
                return {
                    "status": "duplicate",
                    "result": json.loads(existing["result_json"] or "{}"),
                }

            conn.execute("SAVEPOINT approval_command")
            try:
                result = self._apply_approval_command_locked(
                    conn,
                    verb=verb,
                    target_id=target_id,
                    final_reply=final_reply,
                    reply_location=reply_location,
                    now=now,
                    keep_watching_until=keep_watching_until,
                    command_id=message_id,
                    actor=actor,
                    feedback_reason=feedback_reason,
                    note=note,
                    execution_mode=execution_mode,
                    requested_outcome=requested_outcome,
                    expected_target_binding=expected_target_binding,
                )
            except Exception as exc:  # noqa: BLE001
                # Roll back handler changes while retaining the failed command
                # record for status and replay.
                conn.execute("ROLLBACK TO SAVEPOINT approval_command")
                conn.execute("RELEASE SAVEPOINT approval_command")
                result = {"error": str(exc)}
                status = "failed"
            else:
                conn.execute("RELEASE SAVEPOINT approval_command")
                status = str(result.pop("_status", "applied"))
            conn.execute(
                """
                INSERT INTO approval_commands(message_id, command, status, result_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    command,
                    status,
                    json.dumps(result, ensure_ascii=False, default=str),
                    now,
                    now,
                ),
            )
        return {"status": status, "result": result}

    def _approval_target_mode_locked(
        self, conn: sqlite3.Connection, target_id: str
    ) -> BusinessMode | None:
        if target_id.startswith("a_"):
            query = (
                "SELECT "  # noqa: S608
                + APPROVAL_COWORKER_SQL
                + " AS is_coworker FROM approvals p WHERE p.short_id = ?"
            )
            row = conn.execute(query, (target_id,)).fetchone()
        elif target_id.startswith("t_"):
            row = conn.execute(
                """
                SELECT EXISTS (
                  SELECT 1 FROM routing_audits r
                  WHERE r.target_task_id = t.id AND r.route_reason = 'coworker_turn'
                ) OR EXISTS (
                  SELECT 1 FROM approvals p WHERE p.task_id = t.id
                    AND (CASE json_extract(p.payload_json, '$.business_mode')
                      WHEN 'coworker' THEN 1 WHEN 'shadow' THEN 0
                      ELSE COALESCE(json_extract(p.payload_json, '$.source'), '') LIKE 'coworker%' END)
                ) AS is_coworker
                FROM tasks t WHERE t.short_id = ?
                """,
                (target_id,),
            ).fetchone()
        else:
            return None
        if row is None:
            return None
        return "coworker" if row["is_coworker"] else "shadow"

    def _expire_pending_approvals_locked(
        self,
        conn: sqlite3.Connection,
        *,
        now: str,
        exclude_task_id: int | None = None,
        scope: BusinessScope = "all",
    ) -> int:
        query = EXPIRE_PENDING_APPROVALS_SQL + _scope_condition(
            scope, APPROVAL_COWORKER_SQL
        )
        params: list[Any] = [now]
        if exclude_task_id is not None:
            query += " AND (p.task_id IS NULL OR p.task_id != ?)"
            params.append(exclude_task_id)
        query += " ORDER BY p.expires_at, p.id"
        rows = conn.execute(query, params).fetchall()
        expired = 0
        for row in rows:
            cursor = conn.execute(
                """
                UPDATE approvals
                SET status = ?, resolved_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (ApprovalStatus.EXPIRED.value, now, row["id"]),
            )
            if cursor.rowcount != 1:
                continue
            expired += 1
            self._cancel_pending_actions_for_approvals_locked(
                conn, approval_ids=[int(row["id"])], now=now
            )
        return expired

    def _apply_approval_command_locked(
        self,
        conn: sqlite3.Connection,
        *,
        verb: str,
        target_id: str,
        final_reply: str | None,
        reply_location: str | None,
        now: str,
        keep_watching_until: str | None,
        command_id: str,
        actor: str,
        feedback_reason: FeedbackReason | None,
        note: str | None,
        execution_mode: ExecutionMode,
        requested_outcome: ApprovalOutcome | None,
        expected_target_binding: ApprovalTargetBinding | None,
    ) -> dict[str, Any]:
        if execution_mode not in {"dry_run", "production"}:
            raise ValueError(
                "approval commands require dry_run or production execution_mode"
            )
        if not actor.strip():
            raise ValueError("approval command actor is required")
        if feedback_reason not in {
            None,
            "inaccurate_or_unsupported",
            "incomplete_context",
            "tone_or_style",
            "unnecessary_reply",
            "other",
        }:
            raise ValueError(f"unsupported feedback_reason: {feedback_reason}")
        if note is not None and len(note.strip()) > 500:
            raise ValueError("feedback note must be at most 500 characters")
        if verb in {"approve", "reject"}:
            allowed_outcomes = (
                {"suggestion_sent"}
                if verb == "approve"
                else {"no_send_keep_watching", "no_send_end_task"}
            )
            if (
                requested_outcome is not None
                and requested_outcome not in allowed_outcomes
            ):
                raise ValueError(
                    f"outcome {requested_outcome!r} is not valid for /{verb}"
                )
            if target_id.startswith("t_"):
                task = conn.execute(
                    "SELECT * FROM tasks WHERE short_id = ?",
                    (target_id,),
                ).fetchone()
                if task is not None:
                    pending = self._list_pending_approvals_locked(
                        conn, task_id=int(task["id"])
                    )
                    if len(pending) > 1:
                        return (
                            self._create_approval_command_conflict_notification_locked(
                                conn,
                                task_id=int(task["id"]),
                                task_short_id=target_id,
                                verb=verb,
                                pending=pending,
                                now=now,
                            )
                        )
            approval = self._resolve_pending_approval_locked(conn, target_id)
            if approval is None:
                raise ValueError(
                    f"pending approval not found or ambiguous: {target_id}"
                )
            _require_expected_approval_target(approval, expected_target_binding)
            resolved_status = (
                ApprovalStatus.APPROVED.value
                if verb == "approve"
                else ApprovalStatus.REJECTED.value
            )
            task = None
            if approval["task_id"] is not None:
                task = conn.execute(
                    "SELECT * FROM tasks WHERE id = ?", (approval["task_id"],)
                ).fetchone()
            payload = _loads_json_object(approval["payload_json"])
            if (
                approval["source_message_id"] is not None
                and approval["source_revision"] is not None
            ):
                payload.setdefault("source_message_id", approval["source_message_id"])
                payload.setdefault("source_revision", approval["source_revision"])
            if _source_payload_is_stale_locked(conn, payload):
                conn.execute(
                    """
                    UPDATE approvals
                    SET status = 'expired', resolved_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (now, approval["id"]),
                )
                cancelled_actions = self._cancel_pending_actions_for_approvals_locked(
                    conn, approval_ids=[int(approval["id"])], now=now
                )
                return {
                    "approval_id": approval["short_id"],
                    "task_id": approval["task_id"],
                    "action_id": None,
                    "outcome": "stale_revision",
                    "cancelled_actions": cancelled_actions,
                }
            if verb == "approve" and not _task_is_watching(task):
                raise ValueError("approval task is not watching")
            if verb == "approve":
                if task is not None:
                    _require_group_policy_locked(
                        conn, task["chat_id"], task["chat_type"]
                    )
                approval_target = payload.get("reply_target_message_id") or payload.get(
                    "target_message_id"
                )
                if not isinstance(approval_target, str) or task is None:
                    raise ValueError("approval reply target is missing")
                _resolve_reply_destination_locked(
                    conn,
                    task=task,
                    target_message_id=approval_target,
                    existing=payload.get("reply_destination"),
                    location=None,
                    require_existing=True,
                )
            conn.execute(
                """
                UPDATE approvals
                SET status = ?, resolved_at = ?
                WHERE id = ?
                """,
                (resolved_status, now, approval["id"]),
            )
            if verb == "reject":
                if payload.get("source") == "coworker_delegate_approval":
                    conn.execute(
                        "UPDATE coworker_delegations SET status = 'failed', updated_at = ? WHERE request_approval_id = ? AND status = 'pending'",
                        (now, approval["id"]),
                    )
                keep_watching = (
                    requested_outcome == "no_send_keep_watching"
                    if requested_outcome is not None
                    else payload.get("keep_watching_on_reject") is True
                )
                rejection_outcome: ApprovalOutcome = (
                    "no_send_keep_watching" if keep_watching else "no_send_end_task"
                )
                if keep_watching and approval["task_id"] is not None:
                    cancelled_actions = (
                        self._cancel_pending_actions_for_approvals_locked(
                            conn,
                            approval_ids=[int(approval["id"])],
                            now=now,
                        )
                    )
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status = ?,
                            updated_at = ?,
                            closed_at = NULL,
                            watch_until = COALESCE(?, watch_until)
                        WHERE id = ?
                        """,
                        (
                            TaskStatus.WATCHING.value,
                            now,
                            keep_watching_until,
                            int(approval["task_id"]),
                        ),
                    )
                    self._record_approval_feedback_locked(
                        conn,
                        approval=approval,
                        command_id=command_id,
                        outcome=rejection_outcome,
                        decision_reason=payload.get("decision_reason"),
                        suggested_reply=_payload_send_text(payload)
                        or approval["preview"],
                        final_reply=None,
                        feedback_reason=feedback_reason,
                        note=note,
                        actor=actor,
                        execution_mode=execution_mode,
                        now=now,
                    )
                    return {
                        "approval_id": approval["short_id"],
                        "task_id": approval["task_id"],
                        "action_id": None,
                        "kept_watching": True,
                        "cancelled_actions": cancelled_actions,
                        "outcome": rejection_outcome,
                    }
                if approval["task_id"] is not None:
                    self._close_task_after_reject_locked(
                        conn,
                        task_id=int(approval["task_id"]),
                        rejected_approval_id=int(approval["id"]),
                        now=now,
                    )
                self._record_approval_feedback_locked(
                    conn,
                    approval=approval,
                    command_id=command_id,
                    outcome=rejection_outcome,
                    decision_reason=payload.get("decision_reason"),
                    suggested_reply=_payload_send_text(payload) or approval["preview"],
                    final_reply=None,
                    feedback_reason=feedback_reason,
                    note=note,
                    actor=actor,
                    execution_mode=execution_mode,
                    now=now,
                )
                return {
                    "approval_id": approval["short_id"],
                    "task_id": approval["task_id"],
                    "action_id": None,
                    "outcome": rejection_outcome,
                }
            if payload.get("approvable") is False:
                raise ValueError("approval requires /send final reply")
            target_message_id = payload.get("reply_target_message_id") or payload.get(
                "target_message_id"
            )
            if not isinstance(target_message_id, str) or not target_message_id:
                raise ValueError("approval payload is missing reply_target_message_id")
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("approval payload is missing text; use /send")
            action_id = self._create_send_reply_action_locked(
                conn,
                task_id=int(approval["task_id"]),
                target_message_id=target_message_id,
                payload=payload | {"approved_by": "owner"},
                approval_id=int(approval["id"]),
                execution_mode=execution_mode,
                now=now,
            )
            if action_id is None:
                raise ValueError(
                    "active send action already exists for this task and reply target"
                )
            self._link_coworker_approval_locked(
                conn,
                payload=payload,
                approval_id=int(approval["id"]),
                action_id=action_id,
                now=now,
            )
            if not str(payload.get("source") or "").startswith("coworker"):
                self._mark_task_watching_after_send_locked(
                    conn, task_id=int(approval["task_id"]), now=now
                )
            approval_outcome: ApprovalOutcome = "suggestion_sent"
            self._record_approval_feedback_locked(
                conn,
                approval=approval,
                command_id=command_id,
                outcome=approval_outcome,
                decision_reason=payload.get("decision_reason"),
                suggested_reply=_payload_send_text(payload) or approval["preview"],
                final_reply=_payload_send_text(payload),
                feedback_reason=feedback_reason,
                note=note,
                actor=actor,
                execution_mode=execution_mode,
                now=now,
            )
            return {
                "approval_id": approval["short_id"],
                "task_id": approval["task_id"],
                "action_id": action_id,
                "outcome": approval_outcome,
            }

        if verb == "send":
            if requested_outcome not in {None, "suggestion_sent", "edited_sent"}:
                raise ValueError(
                    f"outcome {requested_outcome!r} is not valid for /send"
                )
            concrete_approval = None
            if target_id.startswith("a_"):
                concrete_approval = self._resolve_pending_approval_locked(
                    conn, target_id
                )
                if concrete_approval is None:
                    raise ValueError(f"pending approval not found: {target_id}")
                _require_expected_approval_target(
                    concrete_approval, expected_target_binding
                )
                if concrete_approval["task_id"] is None:
                    raise ValueError("approval is not attached to a task")
                task = conn.execute(
                    "SELECT * FROM tasks WHERE id = ?",
                    (concrete_approval["task_id"],),
                ).fetchone()
            elif target_id.startswith("t_"):
                task = conn.execute(
                    "SELECT * FROM tasks WHERE short_id = ?",
                    (target_id,),
                ).fetchone()
            else:
                raise ValueError("/send requires a task or approval id")
            if task is None:
                raise ValueError(f"task not found: {target_id}")
            _require_group_policy_locked(conn, task["chat_id"], task["chat_type"])
            if not _task_is_watching(task):
                raise ValueError(f"task is not watching: {target_id}")
            reply_text = final_reply or ""
            if not reply_text.strip():
                raise ValueError("/send requires final reply text")
            pending = (
                [concrete_approval]
                if concrete_approval is not None
                else self._list_pending_send_reply_approvals_locked(
                    conn, task_id=int(task["id"])
                )
            )
            if len(pending) > 1:
                return self._create_approval_command_conflict_notification_locked(
                    conn,
                    task_id=int(task["id"]),
                    task_short_id=target_id,
                    verb=verb,
                    pending=pending,
                    now=now,
                )
            original_payload = (
                _loads_json_object(pending[0]["payload_json"])
                if len(pending) == 1
                else {}
            )
            if len(pending) == 1 and pending[0]["source_message_id"] is not None:
                original_payload.setdefault(
                    "source_message_id", pending[0]["source_message_id"]
                )
                original_payload.setdefault(
                    "source_revision", pending[0]["source_revision"]
                )
            if len(pending) == 1 and _source_payload_is_stale_locked(
                conn, original_payload
            ):
                conn.execute(
                    """
                    UPDATE approvals
                    SET status = 'expired', resolved_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (now, pending[0]["id"]),
                )
                cancelled_actions = self._cancel_pending_actions_for_approvals_locked(
                    conn, approval_ids=[int(pending[0]["id"])], now=now
                )
                return {
                    "approval_id": pending[0]["short_id"],
                    "task_id": pending[0]["task_id"],
                    "action_id": None,
                    "outcome": "stale_revision",
                    "cancelled_actions": cancelled_actions,
                }
            suggested_reply = _payload_send_text(original_payload)
            target_message_id: Any
            approval_id: int
            approval_short_id: str
            if len(pending) == 1:
                previous_payload = _loads_json_object(pending[0]["payload_json"])
                target_message_id = previous_payload.get(
                    "reply_target_message_id"
                ) or previous_payload.get("target_message_id")
                approval_id = int(pending[0]["id"])
                approval_short_id = pending[0]["short_id"]
            else:
                target_message_id = task["root_message_id"]
                approval_short_id = self._unique_short_id_in_table(
                    conn, "approvals", "a", f"{target_id}:{reply_text}:{now}"
                )
                approval_id = 0
            if not isinstance(target_message_id, str) or not target_message_id:
                raise ValueError("task does not have a reply target")
            payload: dict[str, Any] = {
                "reply_target_message_id": target_message_id,
                "text": reply_text,
                "identity": "user",
                "source": "owner_send",
            }
            if str(original_payload.get("source") or "").startswith("coworker"):
                payload["identity"] = "bot"
                is_delegation = (
                    original_payload.get("source") == "coworker_delegate_approval"
                )
                payload["source"] = (
                    "coworker_delegate_approval"
                    if is_delegation
                    else "coworker_approval"
                )
                for key in (
                    "coworker_snapshot_verified",
                    "coworker_source_update_time",
                    "coworker_source_content_sha256",
                    "coworker_quote",
                    "coworker_reply_target",
                    "coworker_peer_id",
                    "coworker_peer_name",
                    "coworker_delegation_id",
                ):
                    if key in original_payload:
                        payload[key] = original_payload[key]
                if is_delegation:
                    peer = payload.get("coworker_peer_id")
                    delegation_id = payload.get("coworker_delegation_id")
                    mentions = set(
                        re.findall(
                            r"<at\s+[^>]*user_id=[\"']([^\"']+)[\"'][^>]*>",
                            reply_text,
                            re.IGNORECASE,
                        )
                    )
                    if (
                        not isinstance(peer, str)
                        or mentions != {peer}
                        or not isinstance(delegation_id, str)
                        or delegation_id not in reply_text
                    ):
                        raise ValueError(
                            "edited delegation must retain the configured partner mention and collaboration ID"
                        )
            payload["reply_destination"] = _resolve_reply_destination_locked(
                conn,
                task=task,
                target_message_id=target_message_id,
                existing=original_payload.get("reply_destination"),
                location=reply_location,
                allow_deleted=True,
            )
            if approval_id:
                for key in ("source_message_id", "source_revision"):
                    if key in original_payload:
                        payload[key] = original_payload[key]
            if (
                _payload_source_message_id(payload) is None
                or _payload_source_revision(payload) is None
            ):
                source_message = _latest_external_task_message_locked(
                    conn, task_id=int(task["id"])
                )
                if source_message is not None:
                    payload["source_message_id"] = source_message["message_id"]
                    payload["source_revision"] = int(source_message["revision"] or 1)
            if approval_id:
                conn.execute(
                    """
                    UPDATE approvals
                    SET status = ?, resolved_at = ?, payload_json = ?, preview = ?,
                        source_message_id = ?, source_revision = ?
                    WHERE id = ?
                    """,
                    (
                        ApprovalStatus.APPROVED.value,
                        now,
                        json.dumps(payload, ensure_ascii=False, default=str),
                        reply_text,
                        _payload_source_message_id(payload),
                        _payload_source_revision(payload),
                        approval_id,
                    ),
                )
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO approvals(
                      short_id, task_id, kind, status, payload_json, preview,
                      source_message_id, source_revision, created_at, resolved_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        approval_short_id,
                        int(task["id"]),
                        ApprovalKind.SEND_REPLY.value,
                        ApprovalStatus.APPROVED.value,
                        json.dumps(payload, ensure_ascii=False, default=str),
                        reply_text,
                        _payload_source_message_id(payload),
                        _payload_source_revision(payload),
                        now,
                        now,
                    ),
                )
                approval_id = _cursor_lastrowid(cursor)
            action_id = self._create_send_reply_action_locked(
                conn,
                task_id=int(task["id"]),
                target_message_id=target_message_id,
                payload=payload,
                approval_id=approval_id,
                execution_mode=execution_mode,
                now=now,
            )
            if action_id is None:
                raise ValueError(
                    "active send action already exists for this task and reply target"
                )
            self._link_coworker_approval_locked(
                conn,
                payload=payload,
                approval_id=approval_id,
                action_id=action_id,
                now=now,
            )
            if not str(payload.get("source") or "").startswith("coworker"):
                self._mark_task_watching_after_send_locked(
                    conn, task_id=int(task["id"]), now=now
                )
            approval = conn.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if approval is None:
                raise RuntimeError("approved reply disappeared before feedback capture")
            outcome: ApprovalOutcome = (
                "suggestion_sent"
                if suggested_reply and reply_text == suggested_reply
                else "edited_sent"
            )
            self._record_approval_feedback_locked(
                conn,
                approval=approval,
                command_id=command_id,
                outcome=outcome,
                decision_reason=original_payload.get("decision_reason"),
                suggested_reply=_payload_send_text(original_payload)
                or approval["preview"],
                final_reply=reply_text,
                feedback_reason=feedback_reason,
                note=note,
                actor=actor,
                execution_mode=execution_mode,
                now=now,
            )
            return {
                "approval_id": approval_short_id,
                "task_id": task["id"],
                "action_id": action_id,
                "outcome": outcome,
            }

        raise ValueError(f"unsupported command: {verb}")

    def _record_approval_feedback_locked(
        self,
        conn: sqlite3.Connection,
        *,
        approval: sqlite3.Row,
        command_id: str,
        outcome: ApprovalOutcome,
        decision_reason: Any,
        suggested_reply: Any,
        final_reply: Any,
        feedback_reason: FeedbackReason | None,
        note: str | None,
        actor: str,
        execution_mode: ExecutionMode,
        now: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO approval_feedback(
              approval_id, task_id, command_id, outcome, decision_reason,
              suggested_reply, final_reply, feedback_reason, note, actor,
              execution_mode, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(approval["id"]),
                None if approval["task_id"] is None else int(approval["task_id"]),
                command_id,
                outcome,
                decision_reason if isinstance(decision_reason, str) else None,
                suggested_reply if isinstance(suggested_reply, str) else None,
                final_reply if isinstance(final_reply, str) else None,
                feedback_reason,
                note.strip() if isinstance(note, str) and note.strip() else None,
                actor,
                execution_mode,
                now,
            ),
        )

    def _keep_watching_reject_task_id_locked(
        self,
        conn: sqlite3.Connection,
        *,
        verb: str,
        target_id: str,
    ) -> int | None:
        if verb != "reject":
            return None
        if target_id.startswith("a_"):
            approval = conn.execute(
                """
                SELECT * FROM approvals
                WHERE short_id = ? AND status = 'pending'
                """,
                (target_id,),
            ).fetchone()
            if approval is None or approval["task_id"] is None:
                return None
            payload = _loads_json_object(approval["payload_json"])
            return (
                int(approval["task_id"])
                if payload.get("keep_watching_on_reject") is True
                else None
            )
        if target_id.startswith("t_"):
            task = conn.execute(
                "SELECT * FROM tasks WHERE short_id = ?", (target_id,)
            ).fetchone()
            if task is None:
                return None
            pending = self._list_pending_approvals_locked(conn, task_id=int(task["id"]))
            for approval in pending:
                payload = _loads_json_object(approval["payload_json"])
                if payload.get("keep_watching_on_reject") is True:
                    return int(task["id"])
        return None

    def _cancel_pending_actions_for_approvals_locked(
        self,
        conn: sqlite3.Connection,
        *,
        approval_ids: Iterable[int],
        now: str,
    ) -> int:
        ids = list(dict.fromkeys(int(approval_id) for approval_id in approval_ids))
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        cursor = conn.execute(
            # `placeholders` is generated from integer approval IDs.
            f"""
            UPDATE actions
            SET status = ?, updated_at = ?
            WHERE approval_id IN ({placeholders})
              AND kind IN (?, ?)
              AND status = ?
            """,  # noqa: S608
            [
                ActionStatus.CANCELLED.value,
                now,
                *ids,
                ActionKind.SEND_REPLY.value,
                ActionKind.OWNER_NOTIFICATION.value,
                ActionStatus.PENDING.value,
            ],
        )
        return int(cursor.rowcount)

    def _close_task_after_reject_locked(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: int,
        rejected_approval_id: int,
        now: str,
    ) -> None:
        pending_rows = conn.execute(
            """
            SELECT id
            FROM approvals
            WHERE task_id = ? AND status = 'pending'
            """,
            (task_id,),
        ).fetchall()
        pending_approval_ids = [int(row["id"]) for row in pending_rows]
        conn.execute(
            """
            UPDATE tasks
            SET status = ?, updated_at = ?, closed_at = ?
            WHERE id = ?
            """,
            (TaskStatus.CLOSED.value, now, now, task_id),
        )
        conn.execute(
            """
            UPDATE approvals
            SET status = ?, resolved_at = ?
            WHERE task_id = ? AND status = 'pending'
            """,
            (ApprovalStatus.EXPIRED.value, now, task_id),
        )
        conn.execute(
            """
            UPDATE actions
            SET status = ?, updated_at = ?
            WHERE task_id = ? AND kind = ? AND status = ?
            """,
            (
                ActionStatus.CANCELLED.value,
                now,
                task_id,
                ActionKind.SEND_REPLY.value,
                ActionStatus.PENDING.value,
            ),
        )
        self._cancel_pending_actions_for_approvals_locked(
            conn,
            approval_ids=[rejected_approval_id, *pending_approval_ids],
            now=now,
        )

    def _mark_task_watching_after_send_locked(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: int,
        now: str,
    ) -> None:
        conn.execute(
            """
            UPDATE tasks
            SET status = ?, updated_at = ?, closed_at = NULL
            WHERE id = ?
            """,
            (TaskStatus.WATCHING.value, now, task_id),
        )

    def _list_pending_approvals_locked(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: int,
    ) -> list[sqlite3.Row]:
        return conn.execute(
            """
            SELECT * FROM approvals
            WHERE task_id = ? AND status = 'pending'
            ORDER BY created_at DESC, id DESC
            """,
            (task_id,),
        ).fetchall()

    def _list_pending_send_reply_approvals_locked(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: int,
    ) -> list[sqlite3.Row]:
        return conn.execute(
            """
            SELECT * FROM approvals
            WHERE task_id = ? AND kind = 'send_reply' AND status = 'pending'
            ORDER BY created_at DESC, id DESC
            """,
            (task_id,),
        ).fetchall()

    def _create_approval_command_conflict_notification_locked(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: int,
        task_short_id: str,
        verb: str,
        pending: list[sqlite3.Row],
        now: str,
    ) -> dict[str, Any]:
        pending_short_ids = [row["short_id"] for row in pending]
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        root_message = None
        if task is not None and task["root_message_id"]:
            root_message = conn.execute(
                "SELECT * FROM messages WHERE message_id = ?",
                (task["root_message_id"],),
            ).fetchone()
        payload: dict[str, Any] = {
            "type": "approval_command_conflict",
            "task_id": task_short_id,
            "reason": "multiple_pending_approvals",
            "pending_approval_ids": pending_short_ids,
            "pending_approvals": [
                _pending_approval_notification_payload(row, task_short_id=task_short_id)
                for row in pending
            ],
            "message": f"Multiple pending approvals exist for {task_short_id}; use a concrete a_ approval id.",
        }
        source_pairs = {
            (
                row["source_message_id"],
                int(row["source_revision"] or 1),
            )
            for row in pending
            if row["source_message_id"] is not None
            and row["source_revision"] is not None
        }
        if len(source_pairs) == 1:
            source_message_id, source_revision = next(iter(source_pairs))
            payload.update(
                {
                    "source_message_id": source_message_id,
                    "source_revision": source_revision,
                }
            )
        elif not source_pairs and root_message is not None:
            payload.update(
                {
                    "source_message_id": root_message["message_id"],
                    "source_revision": int(root_message["revision"] or 1),
                }
            )
        source = _owner_notification_source_payload(task, root_message)
        if any(value for value in source.values()):
            payload["source"] = source
        if task is not None and task["root_message_id"]:
            payload["incoming_message"] = _owner_notification_message_payload(
                root_message,
                fallback_message_id=task["root_message_id"],
            )
        action_id = self._create_owner_notification_action_locked(
            conn,
            task_id=task_id,
            payload=payload,
            now=now,
        )
        return {
            "_status": "failed",
            "error": f"/{verb} requires a concrete approval id for {task_short_id}",
            "notification_action_id": action_id,
            "pending_approval_ids": pending_short_ids,
        }

    def _resolve_pending_approval_locked(
        self,
        conn: sqlite3.Connection,
        target_id: str,
    ) -> sqlite3.Row | None:
        if target_id.startswith("a_"):
            return conn.execute(
                """
                SELECT * FROM approvals
                WHERE short_id = ? AND status = 'pending'
                """,
                (target_id,),
            ).fetchone()
        if target_id.startswith("t_"):
            rows = conn.execute(
                """
                SELECT a.*
                FROM approvals a
                JOIN tasks t ON t.id = a.task_id
                WHERE t.short_id = ? AND a.status = 'pending'
                ORDER BY a.created_at DESC, a.id DESC
                """,
                (target_id,),
            ).fetchall()
            if len(rows) == 1:
                return rows[0]
        return None

    def _create_send_reply_action_locked(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: int,
        target_message_id: str,
        payload: dict[str, Any],
        approval_id: int | None,
        execution_mode: ExecutionMode,
        now: str,
    ) -> int | None:
        payload = _bind_payload_to_latest_external_message_locked(
            conn, task_id=task_id, payload=payload
        )
        payload = _mark_coworker_payload(
            conn, payload, task_id=task_id, approval_id=approval_id
        )
        source_message_id = _payload_source_message_id(payload)
        source_revision = _payload_source_revision(payload)
        # Same task/target/text is terminal only for the same source revision.
        # A later source revision may resend identical text when the owner
        # explicitly authorizes it; stamp a warning for that duplicate bubble.
        if _has_identical_sent_text_on_other_revision(
            conn,
            task_id=task_id,
            target_message_id=target_message_id,
            payload=payload,
        ):
            payload = _append_payload_warning(payload, "identical_correction_text")
        # Failed actions are revived to preserve the original idempotency key,
        # but only when no pending/sending action could race the same reply.
        if _has_sent_send_reply_action_for_payload(
            conn,
            task_id=task_id,
            target_message_id=target_message_id,
            payload=payload,
        ):
            return None
        failed = _find_failed_send_reply_action_for_payload(
            conn,
            task_id=task_id,
            target_message_id=target_message_id,
            payload=payload,
            execution_mode=execution_mode,
        )
        if failed is not None:
            if _has_active_send_reply_action(
                conn,
                task_id=task_id,
                target_message_id=target_message_id,
                exclude_action_id=int(failed["id"]),
                execution_mode=execution_mode,
                source_message_id=source_message_id,
                source_revision=source_revision,
            ):
                return None
            _revive_failed_send_reply_action(
                conn,
                action_id=int(failed["id"]),
                task_id=task_id,
                target_message_id=target_message_id,
                payload=payload,
                approval_id=approval_id,
                execution_mode=execution_mode,
                now=now,
            )
            _hold_group_action_if_needed_locked(conn, int(failed["id"]), task_id, now)
            return int(failed["id"])

        if _has_active_send_reply_action(
            conn,
            task_id=task_id,
            target_message_id=target_message_id,
            exclude_action_id=0,
            execution_mode=execution_mode,
            source_message_id=source_message_id,
            source_revision=source_revision,
        ):
            return None

        idempotency_key = _action_idempotency_key(
            task_id, target_message_id, payload, execution_mode=execution_mode
        )
        try:
            cursor = conn.execute(
                """
                INSERT INTO actions(
                  idempotency_key, task_id, approval_id, kind, status, target_message_id,
                  source_message_id, source_revision, dry_run, execution_mode,
                  payload_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    idempotency_key,
                    task_id,
                    approval_id,
                    ActionKind.SEND_REPLY.value,
                    ActionStatus.PENDING.value,
                    target_message_id,
                    source_message_id,
                    source_revision,
                    1,
                    execution_mode,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError:
            row = conn.execute(
                """
                SELECT id, status
                FROM actions
                WHERE idempotency_key = ? AND kind = 'send_reply'
                """,
                (idempotency_key,),
            ).fetchone()
            if row is None or row["status"] != ActionStatus.FAILED.value:
                return None
            if _has_active_send_reply_action(
                conn,
                task_id=task_id,
                target_message_id=target_message_id,
                exclude_action_id=int(row["id"]),
                execution_mode=execution_mode,
                source_message_id=source_message_id,
                source_revision=source_revision,
            ):
                return None
            _revive_failed_send_reply_action(
                conn,
                action_id=int(row["id"]),
                task_id=task_id,
                target_message_id=target_message_id,
                payload=payload,
                approval_id=approval_id,
                execution_mode=execution_mode,
                now=now,
            )
            _hold_group_action_if_needed_locked(conn, int(row["id"]), task_id, now)
            return int(row["id"])
        action_id = _cursor_lastrowid(cursor)
        _hold_group_action_if_needed_locked(conn, action_id, task_id, now)
        return action_id

    def _create_owner_notification_action_locked(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: int | None,
        payload: dict[str, Any],
        approval_id: int | None = None,
        execution_mode: ExecutionMode = "production",
        now: str,
    ) -> int:
        dedupe_key = payload.get("dedupe_key")
        seed_value = (
            str(dedupe_key)
            if isinstance(dedupe_key, str) and dedupe_key
            else json.dumps(
                {
                    "task_id": task_id,
                    "payload": payload,
                    "execution_mode": execution_mode,
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
        )
        seed = f"{execution_mode}:{seed_value}"
        idempotency_key = f"owner-{sha256(seed.encode('utf-8')).hexdigest()[:16]}"
        payload = _mark_coworker_payload(
            conn, payload, task_id=task_id, approval_id=approval_id
        )
        source_message_id = _payload_source_message_id(payload)
        source_revision = _payload_source_revision(payload)
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO actions(
              idempotency_key, task_id, approval_id, kind, status, dry_run,
              source_message_id, source_revision, execution_mode, payload_json,
              created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                idempotency_key,
                task_id,
                approval_id,
                ActionKind.OWNER_NOTIFICATION.value,
                ActionStatus.PENDING.value,
                1,
                source_message_id,
                source_revision,
                execution_mode,
                json.dumps(payload, ensure_ascii=False, default=str),
                now,
                now,
            ),
        )
        if cursor.rowcount == 1:
            action_id = _cursor_lastrowid(cursor)
            _hold_group_action_if_needed_locked(conn, action_id, task_id, now)
            return action_id
        row = conn.execute(
            "SELECT id, status FROM actions WHERE idempotency_key = ? AND kind = 'owner_notification'",
            (idempotency_key,),
        ).fetchone()
        if row is None:
            raise RuntimeError(
                "owner notification action was not inserted and no existing action was found"
            )
        if row["status"] == ActionStatus.FAILED.value:
            conn.execute(
                """
                UPDATE actions
                SET status = ?,
                    approval_id = COALESCE(?, approval_id),
                    source_message_id = ?,
                    source_revision = ?,
                    dry_run = ?,
                    execution_mode = ?,
                    payload_json = ?,
                    result_json = NULL,
                    updated_at = ?
                WHERE id = ? AND status = 'failed'
                """,
                (
                    ActionStatus.PENDING.value,
                    approval_id,
                    source_message_id,
                    source_revision,
                    1,
                    execution_mode,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    now,
                    row["id"],
                ),
            )
        action_id = int(row["id"])
        _hold_group_action_if_needed_locked(conn, action_id, task_id, now)
        return action_id

    def insert_action_for_test(
        self,
        *,
        idempotency_key: str,
        task_id: int,
        kind: str = "send_reply",
        status: str = "pending",
        result: dict[str, Any] | None = None,
    ) -> None:
        self.initialize()
        now = self.clock()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO actions(
                  idempotency_key, task_id, kind, status, result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    idempotency_key,
                    task_id,
                    kind,
                    status,
                    None
                    if result is None
                    else json.dumps(result, ensure_ascii=False, default=str),
                    now,
                    now,
                ),
            )

    def insert_approval_for_test(
        self,
        *,
        short_id: str,
        task_id: int,
        kind: str = "send_reply",
        status: str = "pending",
    ) -> None:
        self.initialize()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO approvals(short_id, task_id, kind, status, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (short_id, task_id, kind, status, self.clock(), None),
            )

    def _get_task_by_id(self, conn: sqlite3.Connection, task_id: int) -> TaskRecord:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"task not found: {task_id}")
        return _task_from_row(row)

    def _get_task_by_lookup(
        self, conn: sqlite3.Connection, task_id: int | str
    ) -> TaskRecord | None:
        if isinstance(task_id, int):
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        else:
            text = str(task_id)
            if text.isdigit():
                row = conn.execute(
                    "SELECT * FROM tasks WHERE id = ?", (int(text),)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE short_id = ?", (text,)
                ).fetchone()
        return None if row is None else _task_from_row(row)

    def _create_task_for_message(
        self,
        conn: sqlite3.Connection,
        message: NormalizedMessage,
        *,
        watch_until: str,
        task_label: str | None,
        agent_working_dir: str | None,
        now: str,
    ) -> int:
        short_id = self._unique_short_id(conn, "t", message.message_id)
        label = task_label or _clean_label(message.text)
        cursor = conn.execute(
            """
            INSERT INTO tasks(
              short_id, status, chat_id, root_message_id, task_label, agent_session_id,
              agent_session_provider, agent_working_dir, created_at, updated_at, chat_type,
              thread_id, watch_until, last_user_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                short_id,
                TaskStatus.WATCHING.value,
                message.chat_id,
                message.message_id,
                label,
                None,
                None,
                agent_working_dir,
                now,
                now,
                message.chat_type,
                message.thread_id,
                watch_until,
                _truncate(message.text),
            ),
        )
        task_id = _cursor_lastrowid(cursor)
        self._add_task_message(conn, task_id, message.message_id, "root", now)
        self._add_watch_keys(conn, task_id, _watch_keys_for_message(message), now)
        return task_id

    def _attach_message_to_task(
        self,
        conn: sqlite3.Connection,
        task_id: int,
        message: NormalizedMessage,
        *,
        watch_until: str,
        now: str,
    ) -> None:
        self._add_task_message(conn, task_id, message.message_id, "follow_up", now)
        self._add_watch_keys(conn, task_id, _watch_keys_for_message(message), now)
        conn.execute(
            """
            UPDATE tasks
            SET updated_at = ?, watch_until = ?, last_user_message = ?
            WHERE id = ?
            """,
            (now, watch_until, _truncate(message.text), task_id),
        )

    def _close_task_for_owner_takeover(
        self,
        conn: sqlite3.Connection,
        task_id: int,
        *,
        now: str,
    ) -> None:
        pending_rows = conn.execute(
            """
            SELECT id
            FROM approvals
            WHERE task_id = ? AND status = 'pending'
            """,
            (task_id,),
        ).fetchall()
        pending_approval_ids = [int(row["id"]) for row in pending_rows]
        conn.execute(
            """
            UPDATE tasks
            SET status = ?, updated_at = ?, closed_at = ?
            WHERE id = ?
            """,
            (TaskStatus.HUMAN_TAKEN_OVER.value, now, now, task_id),
        )
        conn.execute(
            """
            UPDATE actions
            SET status = ?, updated_at = ?
            WHERE task_id = ? AND kind = ? AND status IN ('pending', 'sending')
            """,
            (ActionStatus.CANCELLED.value, now, task_id, ActionKind.SEND_REPLY.value),
        )
        conn.execute(
            """
            UPDATE approvals
            SET status = ?, resolved_at = ?
            WHERE task_id = ? AND status = 'pending'
            """,
            (ApprovalStatus.EXPIRED.value, now, task_id),
        )
        self._cancel_pending_actions_for_approvals_locked(
            conn,
            approval_ids=pending_approval_ids,
            now=now,
        )

    def _close_task_by_operator_locked(
        self,
        conn: sqlite3.Connection,
        task_id: int,
        *,
        now: str,
    ) -> tuple[int, int]:
        pending_rows = conn.execute(
            """
            SELECT id
            FROM approvals
            WHERE task_id = ? AND status = 'pending'
            """,
            (task_id,),
        ).fetchall()
        pending_approval_ids = [int(row["id"]) for row in pending_rows]
        conn.execute(
            """
            UPDATE tasks
            SET status = ?, updated_at = ?, closed_at = ?
            WHERE id = ?
            """,
            (TaskStatus.CLOSED_BY_OWNER.value, now, now, task_id),
        )
        approval_cursor = conn.execute(
            """
            UPDATE approvals
            SET status = ?, resolved_at = ?
            WHERE task_id = ? AND status = 'pending'
            """,
            (ApprovalStatus.EXPIRED.value, now, task_id),
        )
        send_cursor = conn.execute(
            """
            UPDATE actions
            SET status = ?, updated_at = ?
            WHERE task_id = ? AND kind = ? AND status IN ('pending', 'sending')
            """,
            (ActionStatus.CANCELLED.value, now, task_id, ActionKind.SEND_REPLY.value),
        )
        owner_cursor = conn.execute(
            """
            UPDATE actions
            SET status = ?, updated_at = ?
            WHERE task_id = ? AND kind = ? AND status = 'pending'
            """,
            (
                ActionStatus.CANCELLED.value,
                now,
                task_id,
                ActionKind.OWNER_NOTIFICATION.value,
            ),
        )
        approval_action_count = self._cancel_pending_actions_for_approvals_locked(
            conn,
            approval_ids=pending_approval_ids,
            now=now,
        )
        return int(approval_cursor.rowcount), (
            int(send_cursor.rowcount)
            + int(owner_cursor.rowcount)
            + approval_action_count
        )

    def _record_agent_message_for_task(
        self,
        conn: sqlite3.Connection,
        task_id: int,
        message: NormalizedMessage,
        *,
        watch_until: str,
        now: str,
    ) -> None:
        self._add_task_message(conn, task_id, message.message_id, "agent_reply", now)
        self._add_watch_keys(
            conn, task_id, _agent_reply_watch_keys_for_message(message), now
        )
        conn.execute(
            """
            UPDATE tasks
            SET updated_at = ?, watch_until = ?, last_agent_reply = ?
            WHERE id = ?
            """,
            (now, watch_until, _truncate(message.text), task_id),
        )

    def _upsert_message_locked(
        self,
        conn: sqlite3.Connection,
        message: NormalizedMessage,
        *,
        now: str,
    ) -> bool:
        return self._upsert_message_revision_locked(conn, message, now=now).inserted

    def _upsert_message_revision_locked(
        self,
        conn: sqlite3.Connection,
        message: NormalizedMessage,
        *,
        now: str,
        confirmed_current: bool = False,
    ) -> MessageUpsertResult:
        existing = conn.execute(
            """
            SELECT revision, semantic_hash, is_deleted, normalized_json, raw_json, thread_id
            FROM messages
            WHERE message_id = ?
            """,
            (message.message_id,),
        ).fetchone()
        semantic_hash = message_semantic_hash(message)
        if existing is None:
            normalized_json = json.dumps(
                {
                    "mentions": message.mentions,
                    "resources": [resource.raw for resource in message.resources],
                    "thread_id": message.thread_id,
                    "reply_to_message_id": message.reply_to_message_id,
                    "direct_mention": message.direct_mention,
                    "at_all": message.at_all,
                    "message_type": message.message_type,
                    "sender_name": message.sender_name,
                    "is_deleted": message.is_deleted,
                    "semantic_hash_history": [semantic_hash],
                },
                ensure_ascii=False,
                default=str,
            )
            raw_json = json.dumps(message.raw, ensure_ascii=False, default=str)
            conn.execute(
                """
                INSERT INTO messages(
                  message_id, chat_id, chat_type, sender_id, sender_type, sent_at,
                  normalized_json, raw_json, inserted_at, thread_id, reply_to_message_id,
                  sender_role, direct_mention, at_all, message_type, text, sender_name,
                  is_deleted, revision, semantic_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message.message_id,
                    message.chat_id,
                    message.chat_type,
                    message.sender_id,
                    message.sender_type,
                    message.sent_at,
                    normalized_json,
                    raw_json,
                    now,
                    message.thread_id,
                    message.reply_to_message_id,
                    message.sender_role,
                    int(message.direct_mention),
                    int(message.at_all),
                    message.message_type,
                    "" if message.is_deleted else message.text,
                    message.sender_name,
                    int(message.is_deleted),
                    1,
                    semantic_hash,
                ),
            )
            return MessageUpsertResult(
                inserted=True,
                changed=True,
                revision=1,
                is_deleted=message.is_deleted,
                semantic_hash=semantic_hash,
            )
        previous_revision = int(existing["revision"] or 1)
        previous_hash = str(existing["semantic_hash"] or "")
        previous_deleted = bool(existing["is_deleted"])
        # A tombstone is terminal for this message id. A later stale poll must
        # not overwrite the tombstone's metadata or reopen its side effects.
        if previous_deleted:
            return MessageUpsertResult(
                inserted=False,
                changed=False,
                revision=previous_revision,
                is_deleted=True,
                semantic_hash=previous_hash,
            )
        raw = dict(message.raw)
        if not message.is_deleted:
            previous_raw = _loads_json_object(existing["raw_json"])
            raw, position_conflict = _merge_reply_position_evidence(
                previous_raw,
                message.raw,
                previous_thread_id=existing["thread_id"],
                incoming_thread_id=message.thread_id,
                confirmed_current=confirmed_current,
            )
            if semantic_hash == previous_hash or position_conflict:
                stored_raw = dict(previous_raw)
                for key in (*POSITION_FIELDS, "reply_position_conflict"):
                    if key in raw:
                        stored_raw[key] = raw[key]
                    else:
                        stored_raw.pop(key, None)
                if stored_raw != previous_raw:
                    conn.execute(
                        "UPDATE messages SET raw_json = ? WHERE message_id = ?",
                        (
                            json.dumps(stored_raw, ensure_ascii=False, default=str),
                            message.message_id,
                        ),
                    )
            if position_conflict:
                return MessageUpsertResult(
                    inserted=False,
                    changed=False,
                    revision=previous_revision,
                    is_deleted=False,
                    semantic_hash=previous_hash,
                    requires_confirmation=True,
                )
        uninitialized_hash = previous_hash == ""
        semantic_hash_history = (
            []
            if uninitialized_hash
            else _message_semantic_hash_history(
                existing["normalized_json"], current_hash=previous_hash
            )
        )
        # Poll windows may overlap, so an older snapshot can arrive after a
        # newer edit. Without an upstream revision token, never let a snapshot
        # that this store has already accepted roll the message back.
        if semantic_hash in semantic_hash_history and not confirmed_current:
            return MessageUpsertResult(
                inserted=False,
                changed=False,
                revision=previous_revision,
                is_deleted=False,
                semantic_hash=previous_hash,
                requires_confirmation=semantic_hash != previous_hash,
            )
        # Migrated v2 rows keep semantic_hash=''. Stamp the live snapshot
        # without creating a revision so the first poll is not an edit.
        changed = previous_hash != semantic_hash or message.is_deleted
        if not changed:
            return MessageUpsertResult(
                inserted=False,
                changed=False,
                revision=previous_revision,
                is_deleted=False,
                semantic_hash=previous_hash,
            )
        if uninitialized_hash and not message.is_deleted:
            revision = previous_revision
            result_changed = False
        else:
            revision = previous_revision + 1
            result_changed = True
        effective_deleted = message.is_deleted
        if semantic_hash not in semantic_hash_history:
            semantic_hash_history.append(semantic_hash)
        normalized_json = json.dumps(
            {
                "mentions": message.mentions,
                "resources": [resource.raw for resource in message.resources],
                "thread_id": message.thread_id,
                "reply_to_message_id": message.reply_to_message_id,
                "direct_mention": message.direct_mention,
                "at_all": message.at_all,
                "message_type": message.message_type,
                "sender_name": message.sender_name,
                "is_deleted": effective_deleted,
                "semantic_hash_history": semantic_hash_history,
            },
            ensure_ascii=False,
            default=str,
        )
        raw_json = json.dumps(raw, ensure_ascii=False, default=str)
        cursor = conn.execute(
            """
            UPDATE messages
            SET chat_id = ?, chat_type = ?, sender_id = ?, sender_type = ?, sent_at = ?,
                normalized_json = ?, raw_json = ?, thread_id = ?, reply_to_message_id = ?,
                sender_role = ?, direct_mention = ?, at_all = ?, message_type = ?,
                text = ?, sender_name = ?, is_deleted = ?, revision = ?, semantic_hash = ?
            WHERE message_id = ? AND is_deleted = 0 AND revision = ?
            """,
            (
                message.chat_id,
                message.chat_type,
                message.sender_id,
                message.sender_type,
                message.sent_at,
                normalized_json,
                raw_json,
                message.thread_id,
                message.reply_to_message_id,
                message.sender_role,
                int(message.direct_mention),
                int(message.at_all),
                message.message_type,
                "" if effective_deleted else message.text,
                message.sender_name,
                int(effective_deleted),
                revision,
                semantic_hash,
                message.message_id,
                previous_revision,
            ),
        )
        if cursor.rowcount != 1:
            current = conn.execute(
                """
                SELECT revision, semantic_hash, is_deleted
                FROM messages
                WHERE message_id = ?
                """,
                (message.message_id,),
            ).fetchone()
            if current is None:
                return MessageUpsertResult(
                    inserted=False,
                    changed=False,
                    revision=previous_revision,
                    is_deleted=previous_deleted,
                    semantic_hash=previous_hash,
                )
            return MessageUpsertResult(
                inserted=False,
                changed=False,
                revision=int(current["revision"] or 1),
                is_deleted=bool(current["is_deleted"]),
                semantic_hash=str(current["semantic_hash"] or ""),
            )
        return MessageUpsertResult(
            inserted=False,
            changed=result_changed,
            revision=revision,
            is_deleted=effective_deleted,
            semantic_hash=semantic_hash,
        )

    def _record_routing_audit(
        self,
        conn: sqlite3.Connection,
        *,
        message_id: str,
        decision: RouteDecision,
        revision: int | None = None,
    ) -> None:
        if revision is None:
            message = conn.execute(
                "SELECT revision FROM messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            revision = 1 if message is None else int(message["revision"] or 1)
        conn.execute(
            """
            INSERT INTO routing_audits(
              message_id, revision, task_id, route, route_reason, candidates_count, shortcut_hit,
              router_called, matched_by, target_task_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message_id,
                revision,
                decision.target_task_id,
                decision.route,
                decision.reason,
                decision.candidates_count,
                int(decision.shortcut_hit),
                int(decision.router_called),
                decision.matched_by,
                decision.target_task_id,
                self.clock(),
            ),
        )

    def _unique_short_id(self, conn: sqlite3.Connection, prefix: str, seed: str) -> str:
        return self._unique_short_id_in_table(conn, "tasks", prefix, seed)

    def _unique_short_id_in_table(
        self,
        conn: sqlite3.Connection,
        table: str,
        prefix: str,
        seed: str,
    ) -> str:
        if table not in {"tasks", "approvals"}:
            raise ValueError("unsupported short id table")
        base = f"{prefix}_{sha256(seed.encode('utf-8')).hexdigest()[:8]}"
        existing = conn.execute(
            # `table` is checked against the fixed tasks/approvals allowlist.
            f"SELECT short_id FROM {table} WHERE short_id = ?",  # noqa: S608
            (base,),
        ).fetchone()
        if existing is None:
            return base
        for suffix in range(2, 100):
            candidate = f"{base}_{suffix}"
            existing = conn.execute(
                # `table` is checked against the fixed tasks/approvals allowlist.
                f"SELECT short_id FROM {table} WHERE short_id = ?",  # noqa: S608
                (candidate,),
            ).fetchone()
            if existing is None:
                return candidate
        raise RuntimeError(f"could not allocate {prefix} short id")

    def _add_task_message(
        self,
        conn: sqlite3.Connection,
        task_id: int,
        message_id: str,
        role: str,
        created_at: str,
    ) -> None:
        conn.execute(
            """
            INSERT OR IGNORE INTO task_messages(task_id, message_id, role, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (task_id, message_id, role, created_at),
        )

    def _add_watch_keys(
        self,
        conn: sqlite3.Connection,
        task_id: int,
        keys: Iterable[str],
        created_at: str,
    ) -> None:
        conn.executemany(
            """
            INSERT OR IGNORE INTO task_watch_keys(task_id, key, created_at)
            VALUES (?, ?, ?)
            """,
            [(task_id, key, created_at) for key in sorted(set(keys))],
        )


def _bind_unique_reply_destination_locked(
    conn: sqlite3.Connection,
    *,
    task_id: int,
    target_message_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if "reply_destination" in payload:
        return payload
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        return payload
    try:
        destination = _resolve_reply_destination_locked(
            conn,
            task=task,
            target_message_id=target_message_id,
            existing=None,
            location=None,
        )
    except ValueError:
        return payload
    return payload | {"reply_destination": destination}


def _resolve_reply_destination_locked(
    conn: sqlite3.Connection,
    *,
    task: sqlite3.Row,
    target_message_id: str,
    existing: Any,
    location: str | None,
    require_existing: bool = False,
    allow_deleted: bool = False,
) -> dict[str, str]:
    target = conn.execute(
        "SELECT * FROM messages WHERE message_id = ?", (target_message_id,)
    ).fetchone()
    if target is None:
        raise ValueError("reply destination target is unavailable")
    candidate = candidate_from_message(
        dict(target),
        expected_chat_id=task["chat_id"],
        chat_type=task["chat_type"],
        allow_deleted=allow_deleted,
    )
    if candidate is None:
        raise ValueError("reply destination target is not in the task chat")
    if require_existing and not isinstance(existing, dict):
        raise ValueError("reply destination is missing; use /send with --location")
    chosen = location
    if chosen is None and isinstance(existing, dict):
        saved_location = cast(dict[str, Any], existing).get("location")
        chosen = saved_location if isinstance(saved_location, str) else None
    destination = candidate.destination(chosen)
    if destination is None:
        raise ValueError(
            "reply destination is unavailable or requires --location main|thread"
        )
    if location is None and isinstance(existing, dict) and destination != existing:
        raise ValueError("reply destination has changed; choose the location again")
    return destination


def _task_from_row(row: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        id=int(row["id"]),
        short_id=row["short_id"],
        status=row["status"],
        chat_id=row["chat_id"],
        chat_type=row["chat_type"],
        thread_id=row["thread_id"],
        root_message_id=row["root_message_id"],
        task_label=row["task_label"],
        watch_until=row["watch_until"],
        agent_session_id=row["agent_session_id"],
        agent_session_provider=row["agent_session_provider"],
        agent_working_dir=row["agent_working_dir"],
    )


def _task_command_summary(task: TaskRecord) -> dict[str, Any]:
    return {
        "id": task.id,
        "task_id": task.short_id,
        "task_short_id": task.short_id,
        "status": task.status,
        "chat_id": task.chat_id,
        "chat_type": task.chat_type,
        "watch_until": task.watch_until,
        "agent_session_provider": task.agent_session_provider,
        "agent_working_dir": task.agent_working_dir,
    }


def _task_background_version(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "task_id": int(row["task_id"]),
        "version": int(row["version"]),
        "content": row["content"],
        "operation": row["operation"],
        "actor": row["actor"],
        "reason": row["reason"],
        "created_at": row["created_at"],
        "content_expired_at": row["content_expired_at"],
    }


def _action_from_row(row: sqlite3.Row) -> ActionRecord:
    return ActionRecord(
        id=int(row["id"]),
        idempotency_key=row["idempotency_key"],
        task_id=None if row["task_id"] is None else int(row["task_id"]),
        approval_id=None if row["approval_id"] is None else int(row["approval_id"]),
        kind=row["kind"],
        status=row["status"],
        target_message_id=row["target_message_id"],
        source_message_id=row["source_message_id"],
        source_revision=(
            None if row["source_revision"] is None else int(row["source_revision"])
        ),
        dry_run=bool(row["dry_run"]),
        execution_mode=row["execution_mode"],
        payload=_loads_json_object(row["payload_json"]),
        result=_loads_json_object(row["result_json"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _dispatch_attempt_from_row(row: sqlite3.Row) -> DispatchAttemptRecord:
    return DispatchAttemptRecord(
        id=int(row["id"]),
        action_id=int(row["action_id"]),
        run_id=row["run_id"],
        claim_token=row["claim_token"],
        status=row["status"],
        dry_run_result=_loads_json(row["dry_run_result_json"]),
        send_result=_loads_json(row["send_result_json"]),
        readback_result=_loads_json(row["readback_result_json"]),
        sent_message_id=row["sent_message_id"],
        error_stage=row["error_stage"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
    )


def _action_record_dict(action: ActionRecord) -> dict[str, Any]:
    return {
        "id": action.id,
        "idempotency_key": action.idempotency_key,
        "task_id": action.task_id,
        "approval_id": action.approval_id,
        "kind": action.kind,
        "status": action.status,
        "target_message_id": action.target_message_id,
        "source_message_id": action.source_message_id,
        "source_revision": action.source_revision,
        "dry_run": action.dry_run,
        "execution_mode": action.execution_mode,
        "payload": action.payload,
        "result": action.result,
        "created_at": action.created_at,
        "updated_at": action.updated_at,
    }


def _dispatch_attempt_dict(attempt: DispatchAttemptRecord) -> dict[str, Any]:
    return {
        "id": attempt.id,
        "action_id": attempt.action_id,
        "run_id": attempt.run_id,
        "claim_token": attempt.claim_token,
        "status": attempt.status,
        "dry_run_result": attempt.dry_run_result,
        "send_result": attempt.send_result,
        "readback_result": attempt.readback_result,
        "sent_message_id": attempt.sent_message_id,
        "error_stage": attempt.error_stage,
        "started_at": attempt.started_at,
        "finished_at": attempt.finished_at,
    }


def _task_context_message(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "message_id": row["message_id"],
        "role": row["role"],
        "chat_id": row["chat_id"],
        "chat_type": row["chat_type"],
        "sender_id": row["sender_id"],
        "sender_name": row["sender_name"],
        "sender_role": row["sender_role"],
        "sent_at": row["sent_at"],
        "thread_id": row["thread_id"],
        "reply_to_message_id": row["reply_to_message_id"],
        "text": row["text"],
    }


def _approval_read_model(
    row: sqlite3.Row | dict[str, Any],
    *,
    now: str,
    json_columns: tuple[str, ...] = (),
) -> dict[str, Any]:
    data = (
        _json_row_dict(row, *json_columns) if json_columns else (_row_dict(row) or {})
    )
    if data.get("status") == ApprovalStatus.PENDING.value:
        overdue_seconds = _approval_overdue_seconds(data.get("expires_at"), now=now)
        data["is_overdue"] = overdue_seconds > 0
        data["overdue_seconds"] = overdue_seconds
        data["recommended_action"] = "expire" if overdue_seconds > 0 else "review"
    return data


def _approval_overdue_seconds(expires_at: Any, *, now: str) -> int:
    expires_at_dt = _parse_datetime_or_none(expires_at)
    now_dt = _parse_datetime_or_none(now)
    if expires_at_dt is None or now_dt is None:
        return 0
    return max(0, int((now_dt - expires_at_dt).total_seconds()))


def _merge_reply_position_evidence(
    previous: dict[str, Any],
    incoming: dict[str, Any],
    *,
    previous_thread_id: str | None,
    incoming_thread_id: str | None,
    confirmed_current: bool,
) -> tuple[dict[str, Any], bool]:
    raw = dict(incoming)
    raw.pop("reply_position_conflict", None)
    if confirmed_current:
        return raw, False
    conflict = previous.get("reply_position_conflict") is True or bool(
        previous_thread_id
        and incoming_thread_id
        and previous_thread_id != incoming_thread_id
    )
    for key in POSITION_FIELDS:
        old = previous.get(key)
        new = incoming.get(key)
        if old is not None and new is None:
            raw[key] = old
        elif old is not None and new is not None:
            old_position = position_value(old)
            new_position = position_value(new)
            if old_position is None or new_position is None:
                conflict = conflict or old != new
            else:
                conflict = conflict or old_position != new_position
    if conflict:
        raw["reply_position_conflict"] = True
    return raw, conflict


def _message_semantic_hash_history(value: Any, *, current_hash: str) -> list[str]:
    history_value = _loads_json_object(value).get("semantic_hash_history")
    history = (
        [item for item in cast(list[object], history_value) if isinstance(item, str)]
        if isinstance(history_value, list)
        else []
    )
    if current_hash and current_hash not in history:
        history.append(current_hash)
    return history


def _parse_datetime_or_none(value: Any) -> datetime | None:
    return parse_instant_or_none(value)


def _watch_keys_for_message(message: NormalizedMessage) -> set[str]:
    keys: set[str] = {f"msg:{message.message_id}"}
    if message.sender_id:
        keys.add(f"user:{message.sender_id}")
    if message.thread_id:
        keys.add(f"thread:{message.thread_id}")
    return keys


def _agent_reply_watch_keys_for_message(message: NormalizedMessage) -> set[str]:
    keys: set[str] = {f"msg:{message.message_id}"}
    if message.thread_id:
        keys.add(f"thread:{message.thread_id}")
    return keys


def _clean_label(text: str) -> str:
    return _truncate(" ".join(text.split()) or "未命名任务", limit=100)


def _truncate(text: str, limit: int = 100) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: limit - 3]}..."


def _action_group_chat_id_locked(
    conn: sqlite3.Connection, action_id: int
) -> str | None:
    row = conn.execute(
        """
        SELECT t.chat_id AS task_chat_id, t.chat_type AS task_chat_type,
               m.chat_id AS source_chat_id, m.chat_type AS source_chat_type,
               a.payload_json
        FROM actions a
        LEFT JOIN tasks t ON t.id = a.task_id
        LEFT JOIN messages m ON m.message_id = a.source_message_id
        WHERE a.id = ?
        """,
        (action_id,),
    ).fetchone()
    if row is None:
        return None
    if row["task_chat_type"] == "group":
        return cast(str | None, row["task_chat_id"])
    if row["source_chat_type"] == "group":
        return cast(str | None, row["source_chat_id"])
    payload = _loads_json_object(row["payload_json"])
    if payload.get("type") in {"bot_membership_absent", "bot_membership_recovered"}:
        chat_id = payload.get("chat_id")
        return chat_id if isinstance(chat_id, str) else None
    return None


def _hold_group_action_if_needed_locked(
    conn: sqlite3.Connection, action_id: int, task_id: int | None, now: str
) -> None:
    chat_id = _action_group_chat_id_locked(conn, action_id)
    if not chat_id:
        return
    policy = conn.execute(
        "SELECT 1 FROM chat_policies WHERE chat_id = ?", (chat_id,)
    ).fetchone()
    held_task = conn.execute(
        "SELECT 1 FROM group_policy_holds WHERE kind = 'task' AND item_id = ?",
        (task_id,),
    ).fetchone()
    if policy is None or held_task is not None:
        conn.execute(
            "INSERT OR IGNORE INTO group_policy_holds(kind, item_id, chat_id, created_at) VALUES ('action', ?, ?, ?)",
            (action_id, chat_id, now),
        )


def _require_group_policy_locked(
    conn: sqlite3.Connection, chat_id: str | None, chat_type: str | None
) -> None:
    if chat_type == "group" and (
        not chat_id
        or conn.execute(
            "SELECT 1 FROM chat_policies WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        is None
    ):
        raise ValueError("group chat policy is not configured")


def _task_is_watching(row: sqlite3.Row | None) -> bool:
    return row is not None and row["status"] == TaskStatus.WATCHING.value


def _plus_hours(value: str, hours: int) -> str:
    return shift_instant(value, delta=timedelta(hours=hours))


def _minus_seconds(value: str, seconds: int) -> str:
    return shift_instant(value, delta=-timedelta(seconds=seconds))


def _action_idempotency_key(
    task_id: int,
    target_message_id: str,
    payload: dict[str, Any],
    *,
    execution_mode: ExecutionMode,
) -> str:
    seed = json.dumps(
        {
            "task_id": task_id,
            "target_message_id": target_message_id,
            "reply_destination": payload.get("reply_destination"),
            "text": payload.get("text") or payload.get("composed_text") or "",
            "source": payload.get("source") or "",
            "source_message_id": payload.get("source_message_id") or "",
            "source_revision": payload.get("source_revision") or 0,
            "execution_mode": execution_mode,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return f"reply-{sha256(seed.encode('utf-8')).hexdigest()[:16]}"


def _find_failed_send_reply_action_for_payload(
    conn: sqlite3.Connection,
    *,
    task_id: int,
    target_message_id: str,
    payload: dict[str, Any],
    execution_mode: ExecutionMode,
) -> sqlite3.Row | None:
    text = _payload_send_text(payload)
    if not text:
        return None
    rows = conn.execute(
        """
        SELECT id, payload_json
        FROM actions
        WHERE task_id = ?
          AND target_message_id = ?
          AND kind = 'send_reply'
          AND status = 'failed'
          AND execution_mode = ?
        ORDER BY updated_at DESC, id DESC
        """,
        (task_id, target_message_id, execution_mode),
    ).fetchall()
    for row in rows:
        previous = _loads_json_object(row["payload_json"])
        if _payload_send_text(previous) == text and previous.get(
            "reply_destination"
        ) == payload.get("reply_destination"):
            return row
    return None


def _has_sent_send_reply_action_for_payload(
    conn: sqlite3.Connection,
    *,
    task_id: int,
    target_message_id: str,
    payload: dict[str, Any],
) -> bool:
    text = _payload_send_text(payload)
    if not text:
        return False
    source_message_id = _payload_source_message_id(payload)
    source_revision = _payload_source_revision(payload)
    for row in _sent_send_reply_rows(
        conn,
        task_id=task_id,
        target_message_id=target_message_id,
        text=text,
    ):
        if _loads_json_object(row["payload_json"]).get(
            "reply_destination"
        ) != payload.get("reply_destination"):
            continue
        row_source, row_revision = _action_source_binding(row)
        if source_message_id is None or source_revision is None:
            return True
        if row_source == source_message_id and row_revision == source_revision:
            return True
    return False


def _has_identical_sent_text_on_other_revision(
    conn: sqlite3.Connection,
    *,
    task_id: int,
    target_message_id: str,
    payload: dict[str, Any],
) -> bool:
    text = _payload_send_text(payload)
    if not text:
        return False
    source_message_id = _payload_source_message_id(payload)
    source_revision = _payload_source_revision(payload)
    if source_message_id is None or source_revision is None:
        return False
    for row in _sent_send_reply_rows(
        conn,
        task_id=task_id,
        target_message_id=target_message_id,
        text=text,
    ):
        row_source, row_revision = _action_source_binding(row)
        if row_source == source_message_id and row_revision != source_revision:
            return True
    return False


def _sent_send_reply_rows(
    conn: sqlite3.Connection,
    *,
    task_id: int,
    target_message_id: str,
    text: str,
) -> list[sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT payload_json, source_message_id, source_revision
        FROM actions
        WHERE task_id = ?
          AND target_message_id = ?
          AND kind = 'send_reply'
          AND status = 'sent'
        """,
        (task_id, target_message_id),
    ).fetchall()
    return [
        row
        for row in rows
        if _payload_send_text(_loads_json_object(row["payload_json"])) == text
    ]


def _action_source_binding(row: sqlite3.Row) -> tuple[str | None, int | None]:
    payload = _loads_json_object(row["payload_json"])
    source_message_id = row["source_message_id"] or _payload_source_message_id(payload)
    source_revision = (
        None if row["source_revision"] is None else int(row["source_revision"])
    )
    if source_revision is None:
        source_revision = _payload_source_revision(payload)
    return (
        source_message_id if isinstance(source_message_id, str) else None,
        source_revision,
    )


def _append_payload_warning(payload: dict[str, Any], warning: str) -> dict[str, Any]:
    warnings = payload.get("warnings")
    items = (
        [str(item) for item in cast(list[Any], warnings)]
        if isinstance(warnings, list)
        else []
    )
    if warning not in items:
        items.append(warning)
    return payload | {"warnings": items}


def _latest_dispatch_attempt_locked(
    conn: sqlite3.Connection, *, action_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT *
        FROM dispatch_attempts
        WHERE action_id = ?
        ORDER BY started_at DESC, id DESC
        LIMIT 1
        """,
        (action_id,),
    ).fetchone()


def _attempt_proves_readback(attempt: sqlite3.Row | None) -> bool:
    if attempt is None:
        return False
    readback = _loads_json_object(attempt["readback_result_json"])
    return (
        attempt["status"] == DispatchAttemptStatus.READBACK_OK.value
        and bool(attempt["sent_message_id"])
        and readback.get("ok") is True
    )


def _stale_sent_result(action: sqlite3.Row, attempt: sqlite3.Row) -> dict[str, Any]:
    result = _loads_json_object(action["result_json"])
    result["sent_message_id"] = attempt["sent_message_id"]
    readback = _loads_json_object(attempt["readback_result_json"])
    if readback:
        result["readback"] = readback
    warnings = _result_warnings(result)
    if "recovered_stale_sending_from_readback" not in warnings:
        warnings.append("recovered_stale_sending_from_readback")
    result["warnings"] = warnings
    return result


def _stale_needs_review_result(
    action: sqlite3.Row, attempt: sqlite3.Row | None
) -> dict[str, Any]:
    result = _loads_json_object(action["result_json"])
    result["error_stage"] = DispatchErrorStage.RECOVERY.value
    result["recovery_reason"] = "stale_sending_uncertain"
    if attempt is not None and attempt["sent_message_id"]:
        result["sent_message_id"] = attempt["sent_message_id"]
    warnings = _result_warnings(result)
    if "stale_sending_needs_review" not in warnings:
        warnings.append("stale_sending_needs_review")
    result["warnings"] = warnings
    return result


def _result_warnings(result: dict[str, Any]) -> list[str]:
    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        return []
    return [str(warning) for warning in cast(list[Any], warnings)]


def _has_active_send_reply_action(
    conn: sqlite3.Connection,
    *,
    task_id: int,
    target_message_id: str,
    exclude_action_id: int,
    execution_mode: ExecutionMode,
    source_message_id: str | None = None,
    source_revision: int | None = None,
) -> bool:
    if source_message_id is None or source_revision is None:
        source_predicate = "source_message_id IS NULL AND source_revision IS NULL"
        source_params: tuple[Any, ...] = ()
    else:
        source_predicate = (
            "(source_message_id IS NULL AND source_revision IS NULL) "
            "OR (source_message_id = ? AND source_revision = ?)"
        )
        source_params = (source_message_id, source_revision)
    row = conn.execute(
        f"""
        SELECT id
        FROM actions
        WHERE task_id = ?
          AND target_message_id = ?
          AND kind = 'send_reply'
          AND status IN ('pending', 'sending', 'failed_needs_review')
          AND execution_mode = ?
          AND id != ?
          AND ({source_predicate})
        LIMIT 1
        """,  # noqa: S608
        (task_id, target_message_id, execution_mode, exclude_action_id, *source_params),
    ).fetchone()
    return row is not None


def _revive_failed_send_reply_action(
    conn: sqlite3.Connection,
    *,
    action_id: int,
    task_id: int,
    target_message_id: str,
    payload: dict[str, Any],
    approval_id: int | None,
    execution_mode: ExecutionMode,
    now: str,
) -> None:
    source_message_id = _payload_source_message_id(payload)
    source_revision = _payload_source_revision(payload)
    conn.execute(
        """
        UPDATE actions
        SET task_id = ?,
            approval_id = ?,
            status = ?,
            target_message_id = ?,
            source_message_id = ?,
            source_revision = ?,
            dry_run = ?,
            execution_mode = ?,
            payload_json = ?,
            result_json = NULL,
            updated_at = ?
        WHERE id = ? AND status = 'failed'
        """,
        (
            task_id,
            approval_id,
            "pending",
            target_message_id,
            source_message_id,
            source_revision,
            1,
            execution_mode,
            json.dumps(payload, ensure_ascii=False, default=str),
            now,
            action_id,
        ),
    )


def _payload_send_text(payload: dict[str, Any]) -> str:
    value = payload.get("text") or payload.get("composed_text") or ""
    return value if isinstance(value, str) else ""


def _require_expected_approval_target(
    approval: sqlite3.Row, expected: ApprovalTargetBinding | None
) -> None:
    if expected is None:
        return
    actual = ApprovalTargetBinding(
        task_id=None if approval["task_id"] is None else int(approval["task_id"]),
        source_message_id=approval["source_message_id"],
        source_revision=(
            None
            if approval["source_revision"] is None
            else int(approval["source_revision"])
        ),
    )
    if actual != expected:
        raise ValueError("approval target is stale: task or source revision changed")


def _payload_source_message_id(payload: dict[str, Any]) -> str | None:
    value = payload.get("source_message_id")
    return value if isinstance(value, str) and value else None


def _payload_source_revision(payload: dict[str, Any]) -> int | None:
    value = payload.get("source_revision")
    if value is None or isinstance(value, bool):
        return None
    try:
        revision = int(value)
    except (TypeError, ValueError):
        return None
    return revision if revision > 0 else None


def _source_payload_is_stale_locked(
    conn: sqlite3.Connection, payload: dict[str, Any]
) -> bool:
    message_id = _payload_source_message_id(payload)
    revision = _payload_source_revision(payload)
    if message_id is None or revision is None:
        return False
    row = conn.execute(
        "SELECT revision, is_deleted FROM messages WHERE message_id = ?",
        (message_id,),
    ).fetchone()
    return (
        row is None or bool(row["is_deleted"]) or int(row["revision"] or 1) != revision
    )


def _latest_external_task_message_locked(
    conn: sqlite3.Connection, *, task_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT m.message_id, m.revision, m.is_deleted
        FROM task_messages tm
        JOIN messages m ON m.message_id = tm.message_id
        WHERE tm.task_id = ?
          AND m.sender_role = 'external_user_message'
          AND m.is_deleted = 0
        ORDER BY julianday(m.sent_at) DESC, m.id DESC
        LIMIT 1
        """,
        (task_id,),
    ).fetchone()


def _bind_payload_to_latest_external_message_locked(
    conn: sqlite3.Connection, *, task_id: int, payload: dict[str, Any]
) -> dict[str, Any]:
    """Bind low-level task actions to the task's current external source."""

    if (
        _payload_source_message_id(payload) is not None
        and _payload_source_revision(payload) is not None
    ):
        return payload
    source = _latest_external_task_message_locked(conn, task_id=task_id)
    if source is None:
        return payload
    return payload | {
        "source_message_id": source["message_id"],
        "source_revision": int(source["revision"] or 1),
    }


def _approval_notification_payload(
    notify_payload: dict[str, Any],
    *,
    approval_short_id: str,
    approval_payload: dict[str, Any],
) -> dict[str, Any]:
    payload = dict(notify_payload)
    task_short_id = payload.get("task_id")
    if isinstance(task_short_id, str) and task_short_id:
        commands: list[str] = []
        if approval_payload.get("approvable") is not False:
            commands.append(f"/approve {approval_short_id}")
        commands.extend(
            [
                f"/send {task_short_id} --location <main|thread> <final reply>"
                if approval_payload.get("reply_destination") is None
                else f"/send {task_short_id} <final reply>",
                f"/reject {approval_short_id}",
            ]
        )
        payload["commands"] = commands
    payload["approval_id"] = approval_short_id
    for key in (
        "source_message_id",
        "source_revision",
        "reply_destination",
        "reply_target_message_id",
        "allowed_reply_locations",
    ):
        if key in approval_payload:
            payload[key] = approval_payload[key]
    return payload


def _pending_approval_notification_payload(
    row: sqlite3.Row,
    *,
    task_short_id: str,
) -> dict[str, Any]:
    payload = _loads_json_object(row["payload_json"])
    approval_short_id = row["short_id"]
    kind = row["kind"]
    approvable = payload.get("approvable") is not False
    commands: list[str] = []
    if approvable:
        commands.append(f"/approve {approval_short_id}")
    if kind == "send_reply":
        commands.append(
            f"/send {task_short_id} --location <main|thread> <final reply>"
            if payload.get("reply_destination") is None
            else f"/send {task_short_id} <final reply>"
        )
    commands.append(f"/reject {approval_short_id}")
    return {
        "approval_id": approval_short_id,
        "kind": kind,
        "reason": payload.get("reason") or "",
        "preview": row["preview"] or "",
        "approvable": approvable,
        "commands": commands,
    }


def _owner_notification_source_payload(
    task: sqlite3.Row | None,
    message: sqlite3.Row | None,
) -> dict[str, Any]:
    return {
        "task_label": None if task is None else task["task_label"],
        "chat_id": _row_value(message, "chat_id")
        or (None if task is None else task["chat_id"]),
        "chat_type": _row_value(message, "chat_type")
        or (None if task is None else task["chat_type"]),
        "sender_name": _row_value(message, "sender_name"),
        "sender_id": _row_value(message, "sender_id"),
        "sent_at": _row_value(message, "sent_at"),
    }


def _owner_notification_message_payload(
    message: sqlite3.Row | None,
    *,
    fallback_message_id: str,
) -> dict[str, Any]:
    return {
        "message_id": _row_value(message, "message_id") or fallback_message_id,
        "text": _row_value(message, "text") or "",
    }


def _row_value(row: sqlite3.Row | None, key: str) -> Any | None:
    if row is None:
        return None
    try:
        return row[key]
    except (IndexError, KeyError, TypeError):
        return None


def _closed_recall_text_patterns(text: str) -> list[str]:
    tokens: list[str] = []
    current: list[str] = []
    for char in text.lower():
        if char.isalnum():
            current.append(char)
        else:
            if current:
                tokens.append("".join(current))
                current = []
    if current:
        tokens.append("".join(current))

    patterns: list[str] = []
    for token in tokens:
        if len(token) < 2:
            continue
        patterns.append(f"%{token[:24]}%")
        if len(patterns) >= 5:
            break
    return patterns


def _action_result_refs_message(result_json: str | None, message_id: str) -> bool:
    if not result_json:
        return False
    try:
        result = json.loads(result_json)
    except json.JSONDecodeError:
        return False
    if _message_ref_matches(result, {"sent_message_id", "sentMessageId"}, message_id):
        return True
    result_dict = cast(dict[str, Any], result) if isinstance(result, dict) else None
    if result_dict is not None and isinstance(result_dict.get("data"), dict):
        return _message_ref_matches(
            cast(dict[str, Any], result_dict["data"]),
            {"message_id", "messageId"},
            message_id,
        )
    return False


def _message_ref_matches(value: Any, keys: set[str], message_id: str) -> bool:
    if isinstance(value, dict):
        for key, child in cast(dict[str, Any], value).items():
            if key in keys and child == message_id:
                return True
            if _message_ref_matches(child, keys, message_id):
                return True
    elif isinstance(value, list):
        for child in cast(list[Any], value):
            if _message_ref_matches(child, keys, message_id):
                return True
    return False

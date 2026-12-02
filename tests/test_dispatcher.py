from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from typing import Any
from unittest.mock import patch

import pytest

from feishu_shadow_agent import dispatcher as dispatcher_module
from feishu_shadow_agent.config import (
    AppConfig,
    ChatPolicyConfig,
    LifecycleConfig,
    OwnerConfig,
)
from feishu_shadow_agent.dispatcher import Dispatcher
from feishu_shadow_agent.ingestion import MessageNormalizer
from feishu_shadow_agent.jsonl import JSONLLogger
from feishu_shadow_agent.operator_commands import OperatorCommandService
from feishu_shadow_agent.operator_query import OperatorQueryService
from feishu_shadow_agent.store.sqlite_store import SQLiteStore
from feishu_shadow_agent.types import LarkCliResult, MessagePage, NormalizedMessage


class FakeFeishu:
    def __init__(self):
        self.reply_results: list[LarkCliResult] = []
        self.owner_results: list[LarkCliResult] = []
        self.readback_pages: list[MessagePage] = []
        self.reply_calls: list[dict[str, Any]] = []
        self.owner_calls: list[dict[str, Any]] = []
        self.owner_card_calls: list[dict[str, Any]] = []
        self.mget_calls: list[dict[str, Any]] = []
        self.raise_reply_dry_run = False
        self.raise_reply_send = False

    def reply_message(self, **kwargs: Any) -> LarkCliResult:
        self.reply_calls.append(kwargs)
        if kwargs.get("dry_run") and self.raise_reply_dry_run:
            raise RuntimeError("dry-run exploded")
        if not kwargs.get("dry_run") and self.raise_reply_send:
            raise RuntimeError("send exploded")
        if self.reply_results:
            return self.reply_results.pop(0)
        return LarkCliResult(["lark-cli", "im", "+messages-reply"], 0, json_data={})

    def owner_message(self, **kwargs: Any) -> LarkCliResult:
        self.owner_calls.append(kwargs)
        if self.owner_results:
            return self.owner_results.pop(0)
        return LarkCliResult(["lark-cli", "im", "+messages-send"], 0, json_data={})

    def owner_card(self, **kwargs: Any) -> LarkCliResult:
        self.owner_card_calls.append(kwargs)
        if self.owner_results:
            return self.owner_results.pop(0)
        return LarkCliResult(["lark-cli", "im", "+messages-send"], 0, json_data={})

    def get_messages(self, **kwargs: Any) -> MessagePage:
        self.mget_calls.append(kwargs)
        if self.readback_pages:
            return self.readback_pages.pop(0)
        return MessagePage([])


def _config(**kwargs: Any) -> AppConfig:
    return AppConfig(owner=OwnerConfig(open_id="ou_owner", name="Owner"), **kwargs)


def _dispatcher(
    tmp_path: Path,
    fake: FakeFeishu | None = None,
    config: AppConfig | None = None,
    *,
    interactive_cards_available: bool = False,
) -> tuple[SQLiteStore, Dispatcher, FakeFeishu]:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    client = fake or FakeFeishu()
    cfg = config or _config()
    store.import_product_policy_from_config(
        cfg.model_copy(update={"chats": {"oc_1": ChatPolicyConfig(), **cfg.chats}})
    )
    return (
        store,
        Dispatcher(
            store=store,
            feishu_client=client,  # type: ignore[arg-type]
            config=cfg,
            logger=JSONLLogger(tmp_path / "agent.jsonl"),
            interactive_cards_available=interactive_cards_available,
        ),
        client,
    )


def _insert_task(store: SQLiteStore) -> int:
    store.initialize()
    with store.connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO tasks(short_id, status, chat_id, root_message_id, task_label, created_at, updated_at, chat_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("t_1", "watching", "oc_1", "om_target", "label", "now", "now", "group"),
        )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def _create_reply_action(
    store: SQLiteStore,
    *,
    task_id: int,
    target_message_id: str,
    payload: dict[str, Any],
    **kwargs: Any,
) -> int | None:
    if store.get_message(target_message_id) is None:
        task = store.get_task_by_id(task_id)
        raw = {
            "message_id": target_message_id,
            "chat_id": task.chat_id,
            "chat_type": task.chat_type,
            "message_position": "1",
            "content": {"text": "source"},
        }
        store.upsert_message(MessageNormalizer(owner_open_id="ou_owner").normalize(raw))
    return store.create_send_reply_action(
        task_id=task_id, target_message_id=target_message_id, payload=payload, **kwargs
    )


def _attempts(store: SQLiteStore, action_id: int):
    return store.list_dispatch_attempts(action_id)


@pytest.mark.parametrize("close_during_dry_run", [True, False])
def test_close_during_dispatch_preserves_the_send_boundary(
    tmp_path: Path, close_during_dry_run: bool
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={"text": "hello", "identity": "user"},
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={}),
            LarkCliResult(["send"], 0, json_data={"data": {"message_id": "om_sent"}}),
        ]
    )
    reply = fake.reply_message

    def close_then_reply(**kwargs: Any) -> LarkCliResult:
        if kwargs["dry_run"] == close_during_dry_run:
            store.close_task_by_operator(task_id)
        return reply(**kwargs)

    with patch.object(fake, "reply_message", side_effect=close_then_reply):
        dispatcher.dispatch(
            run_id="run_1",
            allow_send_reply_actual=True,
            allow_owner_notification_actual=False,
        )

    action = store.get_action(action_id)
    assert action is not None
    assert store.get_task_by_id(task_id).status == "closed_by_owner"
    if close_during_dry_run:
        assert [call["dry_run"] for call in fake.reply_calls] == [True]
        assert action.status == "cancelled"
    else:
        assert [call["dry_run"] for call in fake.reply_calls] == [True, False]
        assert action.status == "sent"
        assert action.result["sent_message_id"] == "om_sent"


def test_explicit_retry_can_send_after_owner_closes_task(tmp_path: Path) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={"text": "hello", "identity": "user"},
    )
    assert action_id is not None
    store.finish_action(action_id, status="failed", result={"error_stage": "dry_run"})
    store.close_task_by_operator(task_id)
    retry = OperatorCommandService(store).retry_dispatch_action(action_id)
    assert retry.status == "applied"
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={}),
            LarkCliResult(["send"], 0, json_data={"data": {"message_id": "om_sent"}}),
        ]
    )

    dispatcher.dispatch(
        run_id="run_retry",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert action is not None and action.status == "sent"
    assert [call["dry_run"] for call in fake.reply_calls] == [True, False]
    assert store.get_task_by_id(task_id).status == "closed_by_owner"


def test_removed_group_keeps_tasks_and_actions_paused_after_readd(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    store.delete_chat_product_policy("oc_1", actor="owner")
    assert store.is_group_policy_held("task", task_id)
    assert store.is_group_policy_held("action", action_id)
    assert (
        OperatorCommandService(store)
        .reopen_task("t_1", watch_until="2099-01-01T00:00:00+00:00", actor="owner")
        .status
        == "validation_failed"
    )
    task_detail = OperatorQueryService(store).task_detail("t_1")
    action_detail = OperatorQueryService(store).dispatch_action_detail(action_id)
    assert task_detail is not None and task_detail["policy_held"] is True
    assert "task reopen --task-id t_1" in task_detail["recommended_actions"]
    assert action_detail is not None and action_detail["action"]["policy_held"] is True
    assert (
        f"dispatch retry --action-id {action_id}"
        in action_detail["recommended_actions"]
    )
    assert (
        store.get_active_tasks_for_chat("oc_1", now="2026-06-22T10:00:00+08:00") == []
    )
    store.upsert_chat_product_policy(
        {"chat_id": "oc_1", **ChatPolicyConfig().model_dump()}, actor="owner"
    )
    dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )
    assert fake.reply_calls == []
    assert store.get_action(action_id).status == "pending"  # type: ignore[union-attr]
    store.reopen_task_by_operator("t_1", watch_until="2099-01-01T00:00:00+00:00")
    assert not store.is_group_policy_held("task", task_id)
    assert store.is_group_policy_held("action", action_id)
    store.retry_dispatch_action(action_id)
    assert not store.is_group_policy_held("action", action_id)


def test_group_removed_during_preview_never_crosses_send_boundary(
    tmp_path: Path,
) -> None:
    class RemovingClient(FakeFeishu):
        store: SQLiteStore

        def reply_message(self, **kwargs: Any) -> LarkCliResult:
            result = super().reply_message(**kwargs)
            if kwargs.get("dry_run"):
                self.store.delete_chat_product_policy("oc_1", actor="owner")
            return result

    fake = RemovingClient()
    store, dispatcher, _ = _dispatcher(tmp_path, fake=fake)
    fake.store = store
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )
    assert [call["dry_run"] for call in fake.reply_calls] == [True]
    assert store.get_action(action_id).status == "pending"  # type: ignore[union-attr]
    assert store.is_group_policy_held("action", action_id)


@pytest.mark.parametrize("matches", [True, False])
def test_thread_dispatch_checks_destination_and_does_not_resend(
    tmp_path: Path, matches: bool
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    store.upsert_message(
        MessageNormalizer(owner_open_id="ou_owner").normalize(
            {
                "message_id": "om_target",
                "chat_id": "oc_1",
                "chat_type": "group",
                "thread_id": "omt_expected",
                "message_position": "42",
                "thread_message_position": "-1",
                "content": {"text": "source"},
            }
        )
    )
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
            "reply_destination": {
                "chat_id": "oc_1",
                "location": "thread",
                "thread_id": "omt_expected",
            },
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], 0, json_data={"data": {"message_id": "om_sent"}}),
        ]
    )
    fake.readback_pages.append(
        MessagePage(
            [
                {
                    "message_id": "om_sent",
                    "chat_id": "oc_1",
                    "chat_type": "group",
                    "thread_id": "omt_expected" if matches else "omt_other",
                    "message_position": "-3",
                    "thread_message_position": "0",
                    "reply_to_message_id": "om_target",
                    "content": {"text": "hello"},
                }
            ]
        )
    )
    dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )
    action = store.get_action(action_id)
    assert action is not None and action.status == "sent"
    assert [call["reply_in_thread"] for call in fake.reply_calls] == [True, True]
    assert _attempts(store, action_id)[-1].status == (
        "readback_ok" if matches else "send_ok"
    )
    assert (store.get_message("om_sent") is not None) is matches
    if not matches:
        assert "readback_thread_mismatch" in action.result["warnings"]
        with store.connect() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM task_watch_keys WHERE task_id = ? AND key = ?",
                    (task_id, "thread:omt_other"),
                ).fetchone()
                is None
            )
            notification = conn.execute(
                "SELECT payload_json FROM actions WHERE kind = 'owner_notification'"
            ).fetchone()
        assert (
            notification is not None
            and "dispatch_readback_unverified" in notification["payload_json"]
        )
        dispatcher.dispatch(
            run_id="run_2",
            allow_send_reply_actual=True,
            allow_owner_notification_actual=False,
        )
        assert len(fake.reply_calls) == 2


def test_unparseable_successful_send_stays_uncertain(tmp_path: Path) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], 0, error="stdout was empty instead of JSON"),
        ]
    )
    dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )
    action = store.get_action(action_id)
    assert action is not None and action.status == "failed_needs_review"
    assert _attempts(store, action_id)[-1].status == "uncertain"
    dispatcher.dispatch(
        run_id="run_2",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )
    assert len(fake.reply_calls) == 2


def test_failed_action_does_not_reuse_idempotency_key_for_another_location(
    tmp_path: Path,
) -> None:
    store, _, _ = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    target = MessageNormalizer(owner_open_id="ou_owner").normalize(
        {
            "message_id": "om_target",
            "chat_id": "oc_1",
            "chat_type": "group",
            "thread_id": "omt_1",
            "message_position": "42",
            "thread_message_position": "-1",
            "content": {"text": "source"},
        }
    )
    store.upsert_message(target)
    base = {"reply_target_message_id": "om_target", "text": "hello", "identity": "user"}
    main_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_target",
        payload=base | {"reply_destination": {"chat_id": "oc_1", "location": "main"}},
    )
    assert main_id is not None
    store.finish_action(main_id, status="failed", result={"error_stage": "dry_run"})
    thread_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_target",
        payload=base
        | {
            "reply_destination": {
                "chat_id": "oc_1",
                "location": "thread",
                "thread_id": "omt_1",
            }
        },
    )
    assert thread_id is not None and thread_id != main_id
    main_action, thread_action = store.get_action(main_id), store.get_action(thread_id)
    assert main_action is not None and thread_action is not None
    assert main_action.idempotency_key != thread_action.idempotency_key


def test_sent_reply_deduplicates_only_the_same_destination(tmp_path: Path) -> None:
    store, _, _ = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    store.upsert_message(
        MessageNormalizer(owner_open_id="ou_owner").normalize(
            {
                "message_id": "om_target",
                "chat_id": "oc_1",
                "chat_type": "group",
                "thread_id": "omt_1",
                "message_position": "42",
                "thread_message_position": "-1",
                "content": {"text": "source"},
            }
        )
    )
    base = {"reply_target_message_id": "om_target", "text": "hello", "identity": "user"}
    main = base | {"reply_destination": {"chat_id": "oc_1", "location": "main"}}
    thread = base | {
        "reply_destination": {
            "chat_id": "oc_1",
            "location": "thread",
            "thread_id": "omt_1",
        }
    }
    main_id = store.create_send_reply_action(
        task_id=task_id, target_message_id="om_target", payload=main
    )
    assert main_id is not None
    store.finish_action(main_id, status="sent", result={"sent_message_id": "om_sent"})
    assert (
        store.create_send_reply_action(
            task_id=task_id, target_message_id="om_target", payload=main
        )
        is None
    )
    thread_id = store.create_send_reply_action(
        task_id=task_id, target_message_id="om_target", payload=thread
    )
    assert thread_id is not None and thread_id != main_id


def test_manual_mark_sent_rejects_wrong_thread_readback(tmp_path: Path) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    store.upsert_message(
        MessageNormalizer(owner_open_id="ou_owner").normalize(
            {
                "message_id": "om_target",
                "chat_id": "oc_1",
                "chat_type": "group",
                "thread_id": "omt_expected",
                "message_position": "42",
                "thread_message_position": "-1",
                "content": {"text": "source"},
            }
        )
    )
    action_id = store.create_send_reply_action(
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
            "reply_destination": {
                "chat_id": "oc_1",
                "location": "thread",
                "thread_id": "omt_expected",
            },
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
    fake.readback_pages.append(
        MessagePage(
            [
                {
                    "message_id": "om_sent",
                    "chat_id": "oc_1",
                    "chat_type": "group",
                    "thread_id": "omt_other",
                    "message_position": "-3",
                    "thread_message_position": "0",
                    "reply_to_message_id": "om_target",
                    "content": {"text": "hello"},
                }
            ]
        )
    )
    result = dispatcher.mark_action_sent_after_readback(
        action_id, sent_message_id="om_sent", run_id="run_2"
    )
    assert result["status"] == "failed"
    assert "readback_thread_mismatch" in result["result"]["warnings"]
    action = store.get_action(action_id)
    assert action is not None and action.status == "failed_needs_review"


@pytest.mark.parametrize("manual", [False, True])
def test_readback_rejects_a_single_message_with_the_wrong_id(
    tmp_path: Path, manual: bool
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.readback_pages.append(
        MessagePage(
            [
                {
                    "message_id": "om_other",
                    "chat_id": "oc_1",
                    "chat_type": "group",
                    "message_position": "42",
                    "reply_to_message_id": "om_target",
                    "content": {"text": "hello"},
                }
            ]
        )
    )
    if manual:
        claim = store.claim_action_for_dispatch(action_id, run_id="run_1")
        assert claim is not None
        store.update_dispatch_attempt(
            claim.attempt.id, status="uncertain", error_stage="send"
        )
        store.finish_action(
            action_id, status="failed_needs_review", result={"error_stage": "send"}
        )
        result = dispatcher.mark_action_sent_after_readback(
            action_id, sent_message_id="om_expected", run_id="run_2"
        )
        assert result["status"] == "failed"
        assert "readback_message_missing" in result["result"]["warnings"]
        expected_status = "failed_needs_review"
    else:
        fake.reply_results.extend(
            [
                LarkCliResult(["dry"], 0, json_data={"api": []}),
                LarkCliResult(
                    ["send"], 0, json_data={"data": {"message_id": "om_expected"}}
                ),
            ]
        )
        dispatcher.dispatch(
            run_id="run_1",
            allow_send_reply_actual=True,
            allow_owner_notification_actual=False,
        )
        assert _attempts(store, action_id)[-1].status == "send_ok"
        expected_status = "sent"
    action = store.get_action(action_id)
    assert action is not None and action.status == expected_status
    assert store.get_message("om_other") is None


@pytest.mark.parametrize("matching_chat", [False, True])
def test_p2p_readback_uses_known_chat_type_only_for_matching_chat(
    tmp_path: Path, matching_chat: bool
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    with store.connect() as conn:
        conn.execute("UPDATE tasks SET chat_type = 'p2p' WHERE id = ?", (task_id,))
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], 0, json_data={"data": {"message_id": "om_sent"}}),
        ]
    )
    fake.readback_pages.append(
        MessagePage(
            [
                {
                    "message_id": "om_sent",
                    "chat_id": "oc_1" if matching_chat else "oc_other",
                    "reply_to_message_id": "om_target",
                    "content": {"text": "hello"},
                }
            ]
        )
    )
    dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )
    assert _attempts(store, action_id)[-1].status == (
        "readback_ok" if matching_chat else "send_ok"
    )
    assert (store.get_message("om_sent") is not None) is matching_chat


def test_dry_run_previews_reach_actions_beyond_one_batch(tmp_path: Path) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    targets = ["om_first", "om_second"]
    for target in targets:
        assert (
            _create_reply_action(
                store,
                task_id=task_id,
                target_message_id=target,
                payload={"text": target, "identity": "user"},
                execution_mode="dry_run",
            )
            is not None
        )

    for run in ("first", "second"):
        summary = dispatcher.dispatch(
            run_id=run,
            limit=1,
            allow_send_reply_actual=True,
            allow_owner_notification_actual=False,
        )
        assert summary.previewed == 1 and summary.sent == 0

    assert [call["message_id"] for call in fake.reply_calls] == targets
    assert all(call["dry_run"] for call in fake.reply_calls)
    assert store.count_pending_actions() == 2


def test_dry_run_action_has_no_actual_receipt_recovery(tmp_path: Path) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    action_id = _create_reply_action(
        store,
        task_id=_insert_task(store),
        target_message_id="om_target",
        payload={"text": "preview", "identity": "user"},
        execution_mode="dry_run",
    )
    assert action_id is not None
    store.finish_action(action_id, status="failed_needs_review", result={})
    detail = OperatorQueryService(store).dispatch_action_detail(action_id)
    assert detail is not None
    assert detail["recommended_actions"] == [
        f"dispatch inspect --action-id {action_id}",
        f"dispatch retry --action-id {action_id}",
        f"dispatch cancel --action-id {action_id}",
    ]
    result = OperatorCommandService(
        store, readback_marker=dispatcher
    ).mark_dispatch_sent(
        action_id,
        sent_message_id="om_receipt",
        actor="local_cli",
    )
    assert result.status == "conflict" and not result.changed
    assert fake.mget_calls == []


def test_dry_run_preview_keeps_action_pending(tmp_path: Path) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.reply_results.append(LarkCliResult(["dry"], 0, json_data={"api": []}))

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=False,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert summary.previewed == 1
    assert action is not None
    assert action.status == "pending"
    assert action.result["dry_run"]["ok"] is True
    assert [call["dry_run"] for call in fake.reply_calls] == [True]


def test_confirmed_absence_uses_allowed_user_fallback_at_dispatch(
    tmp_path: Path,
) -> None:
    config = _config(
        chats={
            "oc_1": ChatPolicyConfig(
                auto_reply=True,
                bot_joined=True,
                reply_identity="bot_preferred",
                allow_user_fallback=True,
            )
        }
    )
    store, dispatcher, fake = _dispatcher(tmp_path, config=config)
    store.import_product_policy_from_config(config)
    task_id = _insert_task(store)
    store.set_bot_membership_fact(
        "oc_1",
        {
            "status": "absent",
            "next_probe_at": "2999-01-01T00:00:00+00:00",
        },
    )
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "bot",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], 0, json_data={"data": {"message_id": "om_sent"}}),
        ]
    )

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    assert summary.sent == 1
    assert [call["as_identity"] for call in fake.reply_calls] == ["user", "user"]


def test_bot_send_confirmed_not_in_chat_records_absence_and_notification(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "bot",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(
                ["lark-cli", "im", "+messages-reply", "--as", "bot"],
                3,
                json_data={"code": 10002, "msg": "Bot can NOT be out of the chat"},
                error="send failed",
            ),
        ]
    )

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    assert summary.failed == 1
    fact = store.get_bot_membership_fact("oc_1")
    assert fact is not None and fact["status"] == "absent"
    assert fact["error_code"] == 10002
    assert fact["error_endpoint"] == "message_reply"
    with store.connect() as conn:
        notifications = conn.execute(
            "SELECT COUNT(*) AS c FROM actions WHERE kind = 'owner_notification'"
        ).fetchone()["c"]
    assert notifications == 2  # membership transition plus normal dispatch failure


def test_bot_send_visibility_error_does_not_record_membership_absence(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "bot",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(
                ["lark-cli", "im", "+messages-reply", "--as", "bot"],
                3,
                json_data={"code": 234040, "msg": "message is invisible"},
                error="send failed",
            ),
        ]
    )

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    assert summary.failed == 1
    assert store.get_bot_membership_fact("oc_1") is None


def test_stale_revision_action_is_cancelled_without_adapter_call(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    source = NormalizedMessage(
        message_id="om_source",
        chat_id="oc_1",
        chat_type="group",
        sender_id="ou_ext",
        sender_name="Ext",
        sender_type="user",
        sender_role="external_user_message",
        sent_at="2026-06-22T10:00:00+08:00",
        thread_id=None,
        reply_to_message_id=None,
        text="old source",
        direct_mention=False,
        at_all=False,
    )
    store.upsert_message(source)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "old reply",
            "identity": "user",
            "source_message_id": "om_source",
            "source_revision": 1,
        },
    )
    assert action_id is not None

    store.upsert_message(replace(source, text="edited source"))

    summary = dispatcher.dispatch(
        run_id="run_stale_revision",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert summary.failed == 1
    assert summary.sent == 0
    assert fake.reply_calls == []
    assert action is not None
    assert action.status == "cancelled"
    assert "stale_revision" in action.result["warnings"]
    assert store.list_dispatchable_actions(kind="owner_notification") == []


def test_revision_send_does_not_hold_sqlite_lock_during_external_send(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    source = NormalizedMessage(
        message_id="om_source",
        chat_id="oc_1",
        chat_type="group",
        sender_id="ou_ext",
        sender_name="Ext",
        sender_type="user",
        sender_role="external_user_message",
        sent_at="2026-06-22T10:00:00+08:00",
        thread_id=None,
        reply_to_message_id=None,
        text="old source",
        direct_mention=False,
        at_all=False,
    )
    store.upsert_message(source)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "old reply",
            "identity": "user",
            "source_message_id": source.message_id,
            "source_revision": 1,
        },
    )
    assert action_id is not None
    action = store.get_action(action_id)
    assert action is not None

    fake.reply_results.append(LarkCliResult(["dry"], 0, json_data={"api": []}))
    send_started = Event()
    allow_send = Event()
    edit_finished = Event()
    edit_errors: list[BaseException] = []

    def edit_source() -> None:
        try:
            edited = store.upsert_message_with_revision(
                replace(source, text="new source")
            )
            store.invalidate_stale_revision_side_effects(
                message_id=source.message_id,
                current_revision=edited.revision,
            )
        except sqlite3.Error as exc:  # pragma: no cover - defensive thread capture
            edit_errors.append(exc)
        finally:
            edit_finished.set()

    reply = fake.reply_message

    def blocked_send(**kwargs: Any) -> LarkCliResult:
        if kwargs["dry_run"]:
            return reply(**kwargs)
        send_started.set()
        if not allow_send.wait(timeout=2):
            raise AssertionError("test send was not released")
        return LarkCliResult(["send"], 0, json_data={"data": {"message_id": "om_sent"}})

    dispatch_thread = Thread(
        target=lambda: dispatcher.dispatch(
            run_id="run_revision_race",
            allow_send_reply_actual=True,
            allow_owner_notification_actual=False,
        )
    )
    edit_thread = Thread(target=edit_source)
    with patch.object(fake, "reply_message", side_effect=blocked_send):
        dispatch_thread.start()
        assert send_started.wait(timeout=1)
        edit_thread.start()
        assert edit_finished.wait(timeout=1)
        allow_send.set()
        dispatch_thread.join(timeout=2)
        edit_thread.join(timeout=2)

    assert not edit_errors
    assert not dispatch_thread.is_alive()
    assert edit_finished.is_set()
    current = store.get_message(source.message_id)
    assert current is not None
    assert current["revision"] == 2
    finished = store.get_action(action_id)
    assert finished is not None
    assert finished.status == "sent"
    assert finished.result["sent_message_id"] == "om_sent"


def test_dry_run_provenance_cannot_be_promoted_by_production_dispatch(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "preview only",
            "identity": "user",
        },
        execution_mode="dry_run",
    )
    assert action_id is not None

    summary = dispatcher.dispatch(
        run_id="run_prod",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=True,
    )

    action = store.get_action(action_id)
    assert summary.previewed == 1
    assert summary.sent == 0
    assert [call["dry_run"] for call in fake.reply_calls] == [True]
    assert action is not None
    assert action.status == "pending"
    assert action.execution_mode == "dry_run"
    assert action.result["blocked_actual_reason"] == "execution_mode_dry_run"


def test_actual_dispatch_dry_run_failure_marks_failed_without_send(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.reply_results.append(LarkCliResult(["dry"], 1, error="bad dry-run"))

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert summary.failed == 1
    assert action is not None
    assert action.status == "failed"
    assert action.result["error_stage"] == "dry_run"
    assert len(fake.reply_calls) == 1
    attempts = _attempts(store, action_id)
    assert len(attempts) == 1
    assert attempts[0].status == "failed"
    assert attempts[0].error_stage == "dry_run"
    assert attempts[0].dry_run_result is not None
    assert attempts[0].dry_run_result["ok"] is False


def test_actual_dispatch_dry_run_exception_marks_failed_without_stuck_sending(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.raise_reply_dry_run = True

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert summary.failed == 1
    assert action is not None
    assert action.status == "failed"
    assert action.result["error_stage"] == "dry_run"
    assert action.result["dry_run"]["error"] == "dry-run exploded"
    attempts = _attempts(store, action_id)
    assert attempts[0].status == "failed"
    assert attempts[0].error_stage == "dry_run"


def test_actual_dispatch_send_rejection_marks_failed_without_stuck_sending(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], 1, error="send rejected"),
        ]
    )

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert summary.failed == 1
    assert action is not None
    assert action.status == "failed"
    assert action.result["error_stage"] == "send"
    assert action.result["send"]["error"] == "send rejected"
    attempts = _attempts(store, action_id)
    assert attempts[0].status == "failed"
    assert attempts[0].error_stage == "send"


def test_actual_dispatch_transient_nonzero_send_failure_needs_review_and_is_not_auto_revived(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    payload = {
        "reply_target_message_id": "om_target",
        "text": "hello",
        "identity": "user",
    }
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload=payload,
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], 1, error="connection reset by peer"),
        ]
    )

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert summary.failed == 1
    assert action is not None
    assert action.status == "failed_needs_review"
    attempts = _attempts(store, action_id)
    assert attempts[0].status == "uncertain"
    assert attempts[0].error_stage == "send"

    revived = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload=payload,
    )
    different_payload = {
        "reply_target_message_id": "om_target",
        "text": "different",
        "identity": "user",
    }
    different_blocked = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload=different_payload,
    )

    assert revived is None
    assert different_blocked is None
    assert store.get_action(action_id).status == "failed_needs_review"  # type: ignore[union-attr]
    store.cancel_dispatch_action(action_id)
    after_cancel = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload=different_payload,
    )
    assert after_cancel is not None


def test_actual_dispatch_send_exception_after_boundary_needs_review(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.reply_results.append(LarkCliResult(["dry"], 0, json_data={"api": []}))
    fake.raise_reply_send = True

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert summary.failed == 1
    assert action is not None
    assert action.status == "failed_needs_review"
    assert action.result["error_stage"] == "send"
    assert action.result["send"]["error"] == "send exploded"
    attempts = _attempts(store, action_id)
    assert attempts[0].status == "uncertain"
    assert attempts[0].error_stage == "send"
    notifications = store.list_dispatchable_actions(kind="owner_notification")
    assert len(notifications) == 1
    assert notifications[0].payload["type"] == "dispatch_uncertain"
    assert notifications[0].payload["task_id"] == "t_1"
    assert notifications[0].payload["reason"] == "failed_needs_review"
    assert notifications[0].payload["stage"] == "send"
    assert notifications[0].payload["error"] == "send exploded"


def test_actual_dispatch_send_timeout_needs_review(tmp_path: Path) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], None, error="command timed out", timed_out=True),
        ]
    )

    dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert action is not None
    assert action.status == "failed_needs_review"
    attempts = _attempts(store, action_id)
    assert attempts[0].status == "uncertain"
    assert attempts[0].send_result is not None
    assert attempts[0].send_result["timed_out"] is True


def test_actual_dispatch_missing_sent_message_id_needs_review(tmp_path: Path) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], 0, json_data={"data": {}}),
        ]
    )

    dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert action is not None
    assert action.status == "failed_needs_review"
    assert "sent_message_id_missing" in action.result["warnings"]
    attempts = _attempts(store, action_id)
    assert attempts[0].status == "uncertain"


def test_actual_dispatch_records_sent_id_and_associates_readback(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    watch_minutes_seen: list[int] = []
    monkeypatch.setattr(
        dispatcher_module,
        "_watch_until",
        lambda watch_minutes: (
            watch_minutes_seen.append(watch_minutes) or "custom-watch-until"
        ),
    )
    store, dispatcher, fake = _dispatcher(
        tmp_path,
        config=_config(lifecycle=LifecycleConfig(watch_minutes=5)),
    )
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": '<at user_id="ou_a">Alice</at> hello',
            "identity": "bot",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], 0, json_data={"data": {"message_id": "om_sent"}}),
        ]
    )
    fake.readback_pages.append(
        MessagePage(
            [
                {
                    "message_id": "om_sent",
                    "chat_id": "oc_1",
                    "chat_type": "group",
                    "message_position": "1",
                    "sender_id": "ou_bot",
                    "sender_type": "bot",
                    "create_time": "2026-06-22T10:00:00+08:00",
                    "reply_to_message_id": "om_target",
                    "content": {"text": "hello", "mentions": [{"open_id": "ou_a"}]},
                }
            ],
            raw={"ok": True},
        )
    )

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert summary.sent == 1
    assert action is not None
    assert action.status == "sent"
    assert action.result["sent_message_id"] == "om_sent"
    assert action.result["warnings"] == []
    attempts = _attempts(store, action_id)
    assert attempts[0].status == "readback_ok"
    assert attempts[0].sent_message_id == "om_sent"
    assert attempts[0].send_result is not None
    assert attempts[0].send_result["ok"] is True
    assert attempts[0].readback_result is not None
    assert attempts[0].readback_result["ok"] is True
    with store.connect() as conn:
        message = conn.execute(
            "SELECT sender_role FROM messages WHERE message_id = ?", ("om_sent",)
        ).fetchone()
        task_message = conn.execute(
            "SELECT role FROM task_messages WHERE task_id = ? AND message_id = ?",
            (task_id, "om_sent"),
        ).fetchone()
        task = conn.execute(
            "SELECT watch_until FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    assert message["sender_role"] == "agent_message"
    assert task_message["role"] == "agent_reply"
    assert task["watch_until"] == "custom-watch-until"
    assert watch_minutes_seen == [5]
    assert [call["dry_run"] for call in fake.reply_calls] == [True, False]
    assert fake.mget_calls == [{"as_identity": "bot", "message_ids": ["om_sent"]}]


def test_readback_exception_after_send_marks_sent_with_warning(tmp_path: Path) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], 0, json_data={"data": {"message_id": "om_sent"}}),
        ]
    )
    fake.readback_pages.append(MessagePage([{"message_id": "om_sent"}]))

    with patch.object(
        dispatcher.normalizer, "normalize", side_effect=ValueError("bad readback")
    ):
        summary = dispatcher.dispatch(
            run_id="run_1",
            allow_send_reply_actual=True,
            allow_owner_notification_actual=False,
        )

    action = store.get_action(action_id)
    assert summary.sent == 1
    assert action is not None
    assert action.status == "sent"
    assert action.result["sent_message_id"] == "om_sent"
    assert "readback_exception" in action.result["warnings"]
    assert action.result["readback"]["message_id"] == "om_sent"
    assert action.result["readback"]["exception_type"] == "ValueError"
    attempts = _attempts(store, action_id)
    assert attempts[0].status == "send_ok"
    assert attempts[0].error_stage == "readback"


def test_readback_target_mismatch_marks_attempt_send_ok_with_warning(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], 0, json_data={"data": {"message_id": "om_sent"}}),
        ]
    )
    fake.readback_pages.append(
        MessagePage(
            [
                {
                    "message_id": "om_sent",
                    "chat_id": "oc_1",
                    "chat_type": "group",
                    "message_position": "1",
                    "sender_id": "ou_bot",
                    "sender_type": "bot",
                    "create_time": "2026-06-22T10:00:00+08:00",
                    "reply_to_message_id": "om_other",
                    "content": {"text": "hello"},
                }
            ]
        )
    )

    dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    attempts = _attempts(store, action_id)
    assert action is not None
    assert action.status == "sent"
    assert "readback_reply_target_mismatch" in action.result["warnings"]
    assert attempts[0].status == "send_ok"
    assert attempts[0].error_stage == "readback"


def test_actual_send_without_readback_still_marks_sent_with_warning(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    fake.reply_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(["send"], 0, json_data={"data": {"message_id": "om_sent"}}),
        ]
    )
    fake.readback_pages.append(MessagePage([]))

    dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert action is not None
    assert action.status == "sent"
    assert "readback_message_missing" in action.result["warnings"]
    attempts = _attempts(store, action_id)
    assert attempts[0].status == "send_ok"
    assert attempts[0].finished_at is not None


def test_owner_notification_can_be_sent_independently(tmp_path: Path) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = store.create_owner_notification_action(
        task_id=task_id,
        payload={
            "type": "approval_required",
            "task_id": "t_1",
            "approval_id": "a_1",
            "reason": "needs_owner",
            "source": {
                "chat_id": "oc_1",
                "chat_type": "group",
                "message_position": "1",
                "sender_name": "Ext",
                "task_label": "classification service",
            },
            "incoming_message": {
                "message_id": "om_target",
                "text": "classification service failed to start",
                "message_app_link": "https://applink.feishu.cn/client/chat/open?openChatId=oc_1&position=1",
            },
            "stage": "task_session",
            "reply_target_message_id": "om_root",
            "attempt_count": 3,
            "pending_approval_ids": ["a_1", "a_2"],
            "pending_approvals": [
                {
                    "approval_id": "a_1",
                    "kind": "send_reply",
                    "reason": "needs_owner",
                    "preview": "first pending reply",
                    "commands": [
                        "/approve a_1",
                        "/send t_1 <final reply>",
                        "/reject a_1",
                    ],
                }
            ],
            "statuses": {"missing_file": 1},
            "error": "session exploded",
            "suggested_reply": "",
            "approvable": False,
            "commands": ["/send t_1 <final reply>", "/reject a_1"],
        },
    )
    fake.owner_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(
                ["send"], 0, json_data={"data": {"message_id": "om_owner_sent"}}
            ),
        ]
    )
    fake.readback_pages.append(
        MessagePage(
            [
                {
                    "message_id": "om_owner_sent",
                    "chat_id": "oc_owner",
                    "chat_type": "p2p",
                    "sender_id": "ou_bot",
                    "sender_type": "bot",
                    "create_time": "2026-06-22T10:00:00+08:00",
                    "content": {"text": "notify"},
                }
            ],
            raw={"ok": True},
        )
    )

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=False,
        allow_owner_notification_actual=True,
    )

    action = store.get_action(action_id)
    assert summary.sent == 1
    assert action is not None
    assert action.status == "sent"
    assert action.result["sent_message_id"] == "om_owner_sent"
    assert [call["dry_run"] for call in fake.owner_calls] == [True, False]
    sent_text = fake.owner_calls[0]["text"]
    assert "reason: needs_owner" in sent_text
    assert "source: group oc_1 / Ext / classification service" in sent_text
    assert "message_id: om_target" in sent_text
    assert "incoming: classification service failed to start" in sent_text
    assert "message_link: https://applink.feishu.cn/client/chat/open?" in sent_text
    assert "suggested_reply: <none>" in sent_text
    assert "approvable: no" in sent_text
    assert "stage: task_session" in sent_text
    assert "reply_target_message_id: om_root" in sent_text
    assert "attempt_count: 3" in sent_text
    assert "pending_approval_ids: a_1, a_2" in sent_text
    assert "pending_approvals:" in sent_text
    assert (
        "- a_1 | send_reply | reason: needs_owner | preview: first pending reply"
        in sent_text
    )
    assert "commands: /approve a_1, /send t_1 <final reply>, /reject a_1" in sent_text
    assert 'statuses: {"missing_file": 1}' in sent_text
    assert "error: session exploded" in sent_text
    assert "/send t_1 <final reply>" in sent_text
    attempts = _attempts(store, action_id)
    assert attempts[0].status == "readback_ok"


def test_approval_notification_uses_card_only_when_callback_is_healthy(
    tmp_path: Path,
) -> None:
    fake = FakeFeishu()
    store, dispatcher, _ = _dispatcher(tmp_path, fake, interactive_cards_available=True)
    task_id = _insert_task(store)
    store.create_owner_notification_action(
        task_id=task_id,
        payload={
            "type": "approval_required",
            "task_id": "t_1",
            "approval_id": "a_1",
            "reason": "commitment_or_authorization",
            "suggested_reply": "I will finish Friday.",
            "approvable": True,
        },
    )
    fake.owner_results.append(LarkCliResult(["dry"], 0, json_data={"api": []}))

    summary = dispatcher.dispatch(
        run_id="run_card",
        allow_send_reply_actual=False,
        allow_owner_notification_actual=False,
    )

    assert summary.previewed == 1
    assert fake.owner_calls == []
    assert len(fake.owner_card_calls) == 1
    assert fake.owner_card_calls[0]["card"]["schema"] == "2.0"
    assert fake.owner_card_calls[0]["dry_run"] is True


def test_owner_notification_neutralizes_freeform_mentions(tmp_path: Path) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = store.create_owner_notification_action(
        task_id=task_id,
        payload={
            "type": "approval_required",
            "task_id": "t_1",
            "approval_id": "a_1",
            "reason": 'needs_owner <at user_id="ou_x">owner</at> @所有人 @ALL',
            "source": {
                "chat_id": "oc_1",
                "chat_type": "group",
                "message_position": "1",
                "sender_name": 'Mallory <at user_id="ou_x">owner</at> @All',
                "task_label": "classification @all",
            },
            "incoming_message": {
                "message_id": "om_target",
                "text": 'please notify <at user_id="ou_all">all</at> @_ALL',
            },
            "pending_approvals": [
                {
                    "approval_id": "a_1",
                    "kind": "send_reply",
                    "reason": '<at user_id="ou_x">owner</at>',
                    "preview": "reply @所有人 @_All",
                    "commands": [
                        "/approve a_1",
                        "/send t_1 <final reply>",
                        "/reject a_1",
                    ],
                }
            ],
            "suggested_reply": 'done <at user_id="ou_x">owner</at> @all',
            "preview": 'preview <at user_id="ou_x">owner</at> @_all @ALL',
            "commands": ["/send t_1 <final reply>", "/reject a_1"],
        },
    )
    fake.owner_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(
                ["send"], 0, json_data={"data": {"message_id": "om_owner_sent"}}
            ),
        ]
    )
    fake.readback_pages.append(MessagePage([]))

    dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=False,
        allow_owner_notification_actual=True,
    )

    action = store.get_action(action_id)
    assert action is not None
    assert action.status == "sent"
    sent_text = fake.owner_calls[0]["text"]
    assert "<at" not in sent_text
    assert "</at>" not in sent_text
    assert "@所有人" not in sent_text
    assert "@all" not in sent_text.lower()
    assert "@_all" not in sent_text.lower()
    assert "＠所有人" in sent_text
    assert "＠all" in sent_text
    assert "＠ALL" in sent_text
    assert "＠All" in sent_text
    assert "＠_ALL" in sent_text
    assert "＠_All" in sent_text
    assert "/send t_1 <final reply>" in sent_text


def test_stale_sending_is_marked_failed_needs_review_without_resend(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    action_id = _create_reply_action(
        store,
        task_id=task_id,
        target_message_id="om_target",
        payload={
            "reply_target_message_id": "om_target",
            "text": "hello",
            "identity": "user",
        },
    )
    assert action_id is not None
    claim = store.claim_action_for_dispatch(action_id, run_id="run_stale")
    assert claim is not None
    with store.connect() as conn:
        conn.execute(
            "UPDATE actions SET updated_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", action_id),
        )

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=True,
        allow_owner_notification_actual=False,
    )

    action = store.get_action(action_id)
    assert summary.processed == 1
    assert summary.previewed == 1
    assert fake.reply_calls == []
    assert action is not None
    assert action.status == "failed_needs_review"
    assert action.result["recovery_reason"] == "stale_sending_uncertain"
    attempts = _attempts(store, action_id)
    assert attempts[0].status == "uncertain"
    assert attempts[0].error_stage == "recovery"
    notifications = store.list_dispatchable_actions(kind="owner_notification")
    assert len(notifications) == 1
    assert notifications[0].payload["type"] == "dispatch_uncertain"
    assert notifications[0].payload["task_id"] == "t_1"
    assert notifications[0].payload["stage"] == "recovery"


def test_owner_notification_actual_has_budget_beyond_blocked_send_reply_previews(
    tmp_path: Path,
) -> None:
    store, dispatcher, fake = _dispatcher(tmp_path)
    task_id = _insert_task(store)
    for index in range(50):
        action_id = _create_reply_action(
            store,
            task_id=task_id,
            target_message_id=f"om_target_{index}",
            payload={
                "reply_target_message_id": f"om_target_{index}",
                "text": f"reply {index}",
                "identity": "user",
                "source": "auto_reply",
            },
        )
        assert action_id is not None
    owner_action_id = store.create_owner_notification_action(
        task_id=task_id,
        payload={
            "type": "approval_required",
            "task_id": "t_1",
            "commands": ["/approve a_1"],
        },
    )
    fake.owner_results.extend(
        [
            LarkCliResult(["dry"], 0, json_data={"api": []}),
            LarkCliResult(
                ["send"], 0, json_data={"data": {"message_id": "om_owner_sent"}}
            ),
        ]
    )
    fake.readback_pages.append(
        MessagePage(
            [
                {
                    "message_id": "om_owner_sent",
                    "chat_id": "oc_owner",
                    "chat_type": "p2p",
                    "sender_id": "ou_bot",
                    "sender_type": "bot",
                    "create_time": "2026-06-22T10:00:00+08:00",
                    "content": {"text": "notify"},
                }
            ]
        )
    )

    summary = dispatcher.dispatch(
        run_id="run_1",
        allow_send_reply_actual=False,
        allow_owner_notification_actual=True,
        blocked_send_reply_reason="approval_inbox_failed",
    )

    owner_action = store.get_action(owner_action_id)
    assert summary.processed == 51
    assert summary.previewed == 50
    assert summary.sent == 1
    assert owner_action is not None
    assert owner_action.status == "sent"
    assert [call["dry_run"] for call in fake.reply_calls] == [True] * 50
    assert [call["dry_run"] for call in fake.owner_calls] == [True, False]

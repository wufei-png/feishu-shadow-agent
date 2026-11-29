from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from feishu_shadow_agent.config import (
    AppConfig,
    ChatPolicyConfig,
    DaemonConfig,
    LifecycleConfig,
    OwnerConfig,
    ReplyPolicyConfig,
    StorageConfig,
)
from feishu_shadow_agent.daemon import Daemon
from feishu_shadow_agent.feishu.lark_cli import LarkCliClient
from feishu_shadow_agent.ingestion import (
    IngestionService,
    MessageNormalizer,
    ResourceQuotaGuard,
    _filter_raws_in_window,
    _raw_sort_key,
)
from feishu_shadow_agent.jsonl import JSONLLogger
from feishu_shadow_agent.routing import MessageRouter
from feishu_shadow_agent.store.sqlite_store import SQLiteStore
from feishu_shadow_agent.types import HealthCheckResult, LarkCliResult, MessagePage


class FakeHealthSuite:
    run_id = "run_p2"

    def run(self, *, send_test: bool = False) -> list[HealthCheckResult]:
        return [HealthCheckResult("config_schema", "critical", "ok", "ok")]


class FakeFeishuClient:
    def __init__(self):
        self.search_pages: dict[
            tuple[str, bool, str | None], MessagePage | Exception
        ] = {}
        self.chat_pages: dict[tuple[str, str | None], MessagePage | Exception] = {}
        self.thread_pages: dict[tuple[str, str | None], MessagePage | Exception] = {}
        self.downloads: list[dict[str, str]] = []
        self.calls: list[str] = []
        self.search_page_sizes: list[int] = []
        self.search_page_limits: list[int] = []
        self.search_chat_ids: list[str | None] = []
        self.search_windows: list[tuple[str | None, str | None, str | None]] = []
        self.current_messages: dict[str, dict[str, Any]] = {}
        self.current_message_error: Exception | None = None
        self.write_download_files = True

    def version(self) -> LarkCliResult:
        return LarkCliResult(
            ["lark-cli", "--version"], 0, stdout="lark-cli version 1.0.56"
        )

    def auth_status(self, *, verify: bool = True) -> LarkCliResult:
        return LarkCliResult(["lark-cli", "auth"], 0, json_data={})

    def get_messages(self, *, as_identity: str, message_ids: list[str]) -> MessagePage:
        self.calls.append(f"mget:{as_identity}")
        if self.current_message_error is not None:
            raise self.current_message_error
        return MessagePage(
            [
                self.current_messages[item]
                for item in message_ids
                if item in self.current_messages
            ]
        )

    def owner_message(
        self,
        *,
        owner_open_id: str,
        text: str,
        idempotency_key: str,
        dry_run: bool = True,
    ) -> LarkCliResult:
        return LarkCliResult(["lark-cli", "im", "+messages-send"], 0, json_data={})

    def search_messages(
        self,
        *,
        chat_type: str,
        is_at_me: bool,
        start: str | None,
        end: str | None,
        chat_id: str | None = None,
        page_token: str | None = None,
        query: str = "",
        page_size: int = 50,
        page_limit: int = 1,
    ) -> MessagePage:
        self.calls.append(f"search:{chat_type}:{is_at_me}:{page_token}")
        self.search_chat_ids.append(chat_id)
        self.search_windows.append((chat_id, start, end))
        self.search_page_sizes.append(page_size)
        self.search_page_limits.append(page_limit)
        value = self.search_pages.get(
            (chat_type, is_at_me, page_token), MessagePage([])
        )
        if isinstance(value, Exception):
            raise value
        return value

    def list_chat_messages(
        self,
        *,
        chat_id: str,
        start: str | None,
        end: str | None,
        page_token: str | None = None,
        page_size: int = 50,
        order: str = "asc",
    ) -> MessagePage:
        self.calls.append(f"chat:{chat_id}:{page_token}")
        value = self.chat_pages.get((chat_id, page_token), MessagePage([]))
        if isinstance(value, Exception):
            raise value
        return value

    def list_p2p_messages(
        self,
        *,
        user_id: str,
        start: str | None,
        end: str | None,
        page_token: str | None = None,
        page_size: int = 50,
    ) -> MessagePage:
        self.calls.append(f"p2p:{user_id}:{page_token}")
        return MessagePage([])

    def list_thread_messages(
        self,
        *,
        thread_id: str,
        page_token: str | None = None,
        page_size: int = 50,
    ) -> MessagePage:
        self.calls.append(f"thread:{thread_id}:{page_token}")
        value = self.thread_pages.get((thread_id, page_token), MessagePage([]))
        if isinstance(value, Exception):
            raise value
        return value

    def download_resource(
        self,
        *,
        message_id: str,
        file_key: str,
        resource_type: str,
        output: str,
    ) -> LarkCliResult:
        self.downloads.append(
            {
                "message_id": message_id,
                "file_key": file_key,
                "resource_type": resource_type,
                "output": output,
            }
        )
        if self.write_download_files:
            path = Path(output)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"resource")
        return LarkCliResult(
            ["lark-cli", "im", "+messages-resources-download"], 0, json_data={}
        )


class PartialFailureFeishuClient(FakeFeishuClient):
    def download_resource(self, **kwargs: Any) -> LarkCliResult:
        super().download_resource(**kwargs)
        return LarkCliResult(
            ["lark-cli", "im", "+messages-resources-download"],
            1,
            stderr="download interrupted",
        )


class BotNotInChatFeishuClient(FakeFeishuClient):
    def download_resource(self, **kwargs: Any) -> LarkCliResult:
        super().download_resource(**kwargs)
        return LarkCliResult(
            [
                "lark-cli",
                "im",
                "+messages-resources-download",
                "--as",
                "bot",
            ],
            1,
            json_data={"code": 10002, "msg": "Bot can NOT be out of the chat"},
            error="download failed",
        )


class FailingOnceRouter:
    def __init__(self, store: SQLiteStore):
        self.inner = MessageRouter(store=store)
        self.failed = False

    def route(self, *args: Any, **kwargs: Any):
        if not self.failed:
            self.failed = True
            raise RuntimeError("route failed after message insert")
        return self.inner.route(*args, **kwargs)


class FailingAuditStore(SQLiteStore):
    def __init__(self, path: Path):
        super().__init__(path)
        self.fail_next_audit = True

    def _record_routing_audit(self, *args: Any, **kwargs: Any) -> None:
        if self.fail_next_audit:
            self.fail_next_audit = False
            raise RuntimeError("audit failed after route mutation")
        return super()._record_routing_audit(*args, **kwargs)


class FailingResourceStore(SQLiteStore):
    def __init__(self, path: Path):
        super().__init__(path)
        self.fail_next_resource = True

    def upsert_resource(self, *args: Any, **kwargs: Any) -> None:
        if self.fail_next_resource:
            self.fail_next_resource = False
            raise RuntimeError("resource store failed")
        return super().upsert_resource(*args, **kwargs)


def _config(**kwargs: Any) -> AppConfig:
    return AppConfig(owner=OwnerConfig(open_id="ou_owner", name="Owner"), **kwargs)


def _seed_policy(store: SQLiteStore, config: AppConfig) -> None:
    store.import_product_policy_from_config(config)


def _allow_test_groups(store: SQLiteStore, *chat_ids: str) -> None:
    clock = store.clock
    store.clock = lambda: "2026-06-22T01:59:59+00:00"
    try:
        for chat_id in chat_ids or ("oc_1",):
            store.upsert_chat_product_policy(
                {"chat_id": chat_id, **ChatPolicyConfig().model_dump()}, actor="test"
            )
    finally:
        store.clock = clock


def _message(
    message_id: str,
    *,
    chat_id: str = "oc_1",
    chat_type: str = "group",
    sender_id: str = "ou_ext",
    sender_type: str = "user",
    create_time: str = "2026-06-22T10:00:00+08:00",
    text: str = "hello",
    mentions: list[dict[str, str]] | None = None,
    thread_id: str | None = None,
    reply_to: str | None = None,
    image_key: str | None = None,
) -> dict[str, Any]:
    content: dict[str, Any] = {"text": text}
    if mentions is not None:
        content["mentions"] = mentions
    if image_key:
        content["image_key"] = image_key
    raw: dict[str, Any] = {
        "message_id": message_id,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "sender_id": sender_id,
        "sender_type": sender_type,
        "create_time": create_time,
        "content": content,
    }
    if thread_id:
        raw["thread_id"] = thread_id
    if reply_to:
        raw["reply_to_message_id"] = reply_to
    return raw


def test_normalizer_marks_mentions_sender_roles_and_resources() -> None:
    normalizer = MessageNormalizer(owner_open_id="ou_owner")

    direct = normalizer.normalize(
        _message("om_1", mentions=[{"open_id": "ou_owner"}], image_key="img_1"),
        default_chat_type="group",
    )
    at_all = normalizer.normalize(
        _message("om_2", text="@所有人 hello", mentions=[{"id": "all"}]),
        default_chat_type="group",
    )
    html_direct = normalizer.normalize(
        {
            "message_id": "om_html_direct",
            "chat_id": "oc_1",
            "chat_type": "group",
            "sender": {"id": "ou_ext", "sender_type": "user"},
            "create_time": "2026-06-22 10:00",
            "content": '<at user_id="ou_owner">Owner</at> hello',
        },
        default_chat_type="group",
    )
    html_at_all = normalizer.normalize(
        {
            "message_id": "om_html_all",
            "chat_id": "oc_1",
            "chat_type": "group",
            "sender": {"id": "ou_ext", "sender_type": "user"},
            "create_time": "2026-06-22 10:00",
            "content": '<at user_id="all"></at> hello',
        },
        default_chat_type="group",
    )
    rendered_at_all = normalizer.normalize(
        _message("om_rendered_all", text="@_all hello"),
        default_chat_type="group",
    )
    owner = normalizer.normalize(
        _message("om_3", sender_id="ou_owner"),
        default_chat_type="group",
    )
    bot = normalizer.normalize(
        _message("om_4", sender_id="cli_bot", sender_type="bot"),
        default_chat_type="group",
    )
    app_bot = normalizer.normalize(
        _message("om_5", sender_id="cli_app", sender_type="app"),
        default_chat_type="group",
    )
    markdown_resources = normalizer.normalize(
        _message(
            "om_6", text="![Image](img_v3_0212t_abc-123)\n[file](file_v2_xyz-456)"
        ),
        default_chat_type="group",
    )
    merge_forward = normalizer.normalize(
        {
            **_message(
                "om_7",
                text=(
                    "<forwarded_messages>\n"
                    "[Image: img_v3_0212t_forwarded-123]\n"
                    "[file](file_v2_forwarded-456)\n"
                    '<folder key="file_v2_folder-789" name="assets"/>\n'
                    "RuntimeError: engine failed\n"
                    "</forwarded_messages>"
                ),
            ),
            "msg_type": "merge_forward",
        },
        default_chat_type="p2p",
    )

    assert direct.direct_mention is True
    assert direct.resources[0].file_key == "img_1"
    assert at_all.at_all is True
    assert at_all.direct_mention is False
    assert html_direct.direct_mention is True
    assert html_direct.mentions == ["ou_owner"]
    assert html_at_all.at_all is True
    assert html_at_all.direct_mention is False
    assert rendered_at_all.at_all is True
    assert rendered_at_all.direct_mention is False
    assert owner.sender_role == "owner_message"
    assert bot.sender_role == "bot_message"
    assert app_bot.sender_role == "bot_message"
    assert {
        (resource.resource_type, resource.file_key)
        for resource in markdown_resources.resources
    } == {
        ("image", "img_v3_0212t_abc-123"),
        ("file", "file_v2_xyz-456"),
    }
    assert "RuntimeError: engine failed" in merge_forward.text
    assert {
        (resource.message_id, resource.resource_type, resource.file_key)
        for resource in merge_forward.resources
    } == {
        ("om_7", "image", "img_v3_0212t_forwarded-123"),
        ("om_7", "file", "file_v2_forwarded-456"),
    }


def test_raw_batch_time_helpers_treat_naive_lark_timestamps_as_china_time() -> None:
    raws = [
        _message("om_11", create_time="2026-06-22 11:00"),
        _message("om_10", create_time="2026-06-22 10:00"),
    ]

    ordered = sorted(raws, key=_raw_sort_key)
    filtered = _filter_raws_in_window(
        raws,
        start="2026-06-22T02:30:00Z",
        end="2026-06-22T03:30:00Z",
    )

    assert [raw["message_id"] for raw in ordered] == ["om_10", "om_11"]
    assert [raw["message_id"] for raw in filtered] == ["om_11"]


def test_group_ingest_drains_pages_sorts_dedupes_and_advances_checkpoint(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    fake = FakeFeishuClient()
    fake.search_pages[("group", True, None)] = MessagePage(
        [
            _message(
                "om_2",
                create_time="2026-06-22T10:02:00+08:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
            _message(
                "om_1",
                create_time="2026-06-22T10:01:00+08:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
        ],
        next_page_token="p2",
        has_more=True,
    )
    fake.search_pages[("group", True, "p2")] = MessagePage(
        [
            _message(
                "om_1",
                create_time="2026-06-22T10:01:00+08:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
            _message(
                "om_3",
                create_time="2026-06-22T10:03:00+08:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
        ]
    )
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(daemon=DaemonConfig(overlap_seconds=120)),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    result = service.ingest_group_at_me(run_id="run_1")

    assert result.processed == 4
    activation_id = store.list_chat_policy_activations()[0]["activation_id"]
    assert fake.search_chat_ids == ["oc_1", "oc_1"]
    assert store.get_checkpoint(f"ingest.group_at_me.oc_1.{activation_id}") == {
        "last_success_at": "2026-06-22T02:10:00+00:00",
        "last_drain": {
            "completed_at": "2026-06-22T02:10:00+00:00",
            "messages_fetched": 4,
            "pages_fetched": 2,
        },
    }
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"] == 3
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 1
        routes = [
            row["route"]
            for row in conn.execute("SELECT route FROM routing_audits ORDER BY id")
        ]
    assert routes == ["new_task", "ignore", "attach_task", "attach_task"]


def test_group_search_scopes_queries_and_reactivation_to_current_policy(
    tmp_path: Path,
) -> None:
    now = ["2026-06-22T10:00:00+08:00"]
    store = SQLiteStore(tmp_path / "agent.sqlite3", clock=lambda: now[0])
    store.import_product_policy_from_config(_config(chats={"oc_1": ChatPolicyConfig()}))
    fake = FakeFeishuClient()
    fake.search_pages[("group", True, None)] = MessagePage(
        [
            _message(
                "om_before",
                create_time="2026-06-22T09:59:00+08:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
            _message(
                "om_after",
                create_time="2026-06-22T10:01:00+08:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
            _message(
                "om_other",
                chat_id="oc_other",
                create_time="2026-06-22T10:01:00+08:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
        ]
    )
    now[0] = "2026-06-22T10:05:00+08:00"
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: now[0],
    )
    assert service.ingest_group_at_me(run_id="first").processed == 1
    assert fake.search_chat_ids == ["oc_1"]
    assert fake.search_windows[0][1] == "2026-06-22T02:00:01+00:00"
    assert store.get_message("om_before") is None
    assert store.get_message("om_after") is not None
    assert store.get_message("om_other") is None

    store.delete_chat_product_policy("oc_1", actor="owner")
    now[0] = "2026-06-22T11:00:00+08:00"
    store.upsert_chat_product_policy(
        {"chat_id": "oc_1", **ChatPolicyConfig().model_dump()}, actor="owner"
    )
    fake.search_pages[("group", True, None)] = MessagePage(
        [
            _message(
                "om_gap",
                create_time="2026-06-22T10:30:00+08:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
            _message(
                "om_new",
                create_time="2026-06-22T11:01:00+08:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
        ]
    )
    now[0] = "2026-06-22T11:05:00+08:00"
    assert service.ingest_group_at_me(run_id="second").processed == 1
    assert fake.search_windows[-1][1] == "2026-06-22T03:00:01+00:00"
    assert store.get_message("om_gap") is None
    assert store.get_message("om_new") is not None


def test_group_activation_excludes_ambiguous_same_second(tmp_path: Path) -> None:
    store = SQLiteStore(
        tmp_path / "agent.sqlite3", clock=lambda: "2026-06-22T02:00:00.900000+00:00"
    )
    store.upsert_chat_product_policy(
        {"chat_id": "oc_1", **ChatPolicyConfig().model_dump()}, actor="owner"
    )
    assert store.list_chat_policy_activations()[0]["activated_at"] == (
        "2026-06-22T02:00:00.900000+00:00"
    )
    fake = FakeFeishuClient()
    fake.search_pages[("group", True, None)] = MessagePage(
        [
            _message(
                "om_old",
                create_time="2026-06-22T02:00:00.100000+00:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
            _message(
                "om_ambiguous",
                create_time="2026-06-22T02:00:00.950000+00:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
            _message(
                "om_new",
                create_time="2026-06-22T02:00:01+00:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
        ]
    )
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T02:00:02+00:00",
    )
    assert service.ingest_group_at_me(run_id="run").processed == 1
    assert fake.search_windows[0][1] == "2026-06-22T02:00:01+00:00"
    assert store.get_message("om_old") is None
    assert store.get_message("om_ambiguous") is None
    assert store.get_message("om_new") is not None


def test_legacy_group_and_watch_checkpoints_do_not_replay_old_history(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(
        tmp_path / "agent.sqlite3", clock=lambda: "2026-01-01T00:00:00+00:00"
    )
    store.upsert_chat_product_policy(
        {"chat_id": "oc_1", **ChatPolicyConfig().model_dump()}, actor="owner"
    )
    store.set_checkpoint(
        "ingest.group_at_me", {"last_success_at": "2026-06-22T02:00:00+00:00"}
    )
    fake = FakeFeishuClient()
    fake.search_pages[("group", True, None)] = MessagePage(
        [
            _message(
                "om_old",
                create_time="2026-02-01T00:00:00+00:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
            _message(
                "om_recent",
                create_time="2026-06-22T02:01:00+00:00",
                mentions=[{"open_id": "ou_owner"}],
            ),
        ]
    )
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(daemon=DaemonConfig(overlap_seconds=120)),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T02:10:00+00:00",
    )

    assert service.ingest_group_at_me(run_id="upgrade").processed == 1
    assert fake.search_windows[0][1] == "2026-06-22T01:58:00+00:00"
    assert store.get_message("om_old") is None
    assert store.get_message("om_recent") is not None

    for old_key in ("active_watch.chat.oc_1", "active_watch.thread.omt_1"):
        store.set_checkpoint(old_key, {"last_success_at": "2026-06-22T02:00:00+00:00"})
        window = service._window(
            f"{old_key}.123",
            source="active_watch",
            run_id="upgrade",
            not_before="2026-01-01T00:00:00+00:00",
            legacy_checkpoint_key=old_key,
        )
        assert window.start == "2026-06-22T01:58:00+00:00"


def test_group_removed_during_pagination_discards_in_flight_batch(
    tmp_path: Path,
) -> None:
    class RemovingClient(FakeFeishuClient):
        store: SQLiteStore

        def search_messages(self, **kwargs: Any) -> MessagePage:
            assert kwargs["page_limit"] == 1
            self.store.delete_chat_product_policy("oc_1", actor="owner")
            return MessagePage(
                [_message("om_1", mentions=[{"open_id": "ou_owner"}])],
                next_page_token="next",
                has_more=True,
            )

    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    fake = RemovingClient()
    fake.store = store
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    result = service.ingest_group_at_me(run_id="run_1")
    assert result.ok is False
    assert result.processed == 0
    assert store.get_message("om_1") is None


def test_failed_pagination_does_not_advance_checkpoint(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    fake.search_pages[("p2p", False, None)] = MessagePage(
        [_message("om_1", chat_type="p2p")],
        next_page_token="p2",
        has_more=True,
    )
    fake.search_pages[("p2p", False, "p2")] = RuntimeError("boom")
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    try:
        service.ingest_p2p(run_id="run_1")
    except RuntimeError:
        pass
    else:  # pragma: no cover - defensive
        raise AssertionError("pagination failure did not raise")

    assert store.get_checkpoint("ingest.p2p") is None


def test_missing_next_cursor_does_not_advance_checkpoint(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    fake.search_pages[("p2p", False, None)] = MessagePage(
        [_message("om_1", chat_type="p2p")], has_more=True
    )
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    with pytest.raises(RuntimeError, match="without a next token"):
        service.ingest_p2p(run_id="run_1")

    assert store.get_checkpoint("ingest.p2p") is None


def test_accepted_cli_warning_is_logged(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    fake.search_pages[("p2p", False, None)] = MessagePage(
        [], warnings=("warning: reactions_partial_failed",)
    )
    log_path = tmp_path / "agent.jsonl"
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(log_path),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    service.ingest_p2p(run_id="run_1")

    records = [json.loads(line) for line in log_path.read_text().splitlines()]
    warnings = [
        record for record in records if record["event"] == "message_page_cli_warning"
    ]
    assert warnings[0]["data"]["warnings"] == ["warning: reactions_partial_failed"]


def test_bounded_fixed_window_resumes_across_more_than_two_page_caps(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    fake.search_pages[("p2p", False, None)] = MessagePage(
        [_message("om_1", chat_type="p2p")],
        next_page_token="p2",
        has_more=True,
    )
    fake.search_pages[("p2p", False, "p2")] = MessagePage(
        [_message("om_2", chat_type="p2p")],
        next_page_token="p3",
        has_more=True,
    )
    fake.search_pages[("p2p", False, "p3")] = MessagePage(
        [_message("om_3", chat_type="p2p")]
    )
    config = _config(
        daemon=DaemonConfig(overlap_seconds=120, ingest_search_max_pages=1)
    )

    for run_id in ("run_1", "run_2"):
        result = IngestionService(
            store=store,
            feishu_client=fake,
            config=config,
            logger=JSONLLogger(tmp_path / "agent.jsonl"),
            clock=lambda: "2026-06-22T10:10:00+08:00",
        ).ingest_p2p(run_id=run_id)
        assert result.processed == 1
        checkpoint = store.get_checkpoint("ingest.p2p")
        assert checkpoint is not None
        assert "last_success_at" not in checkpoint
        assert checkpoint["backlog"]["reason"] == "page_cap_exhausted"

    result = IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    ).ingest_p2p(run_id="run_3")

    assert result.processed == 1
    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None
    assert checkpoint["last_success_at"] == "2026-06-22T02:10:00+00:00"
    assert "backlog" not in checkpoint
    assert checkpoint["last_drain"]["pages_fetched"] == 3
    assert checkpoint["last_drain"]["messages_fetched"] == 3
    assert fake.calls[-3:] == [
        "search:p2p:False:None",
        "search:p2p:False:p2",
        "search:p2p:False:p3",
    ]
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"] == 3


def test_search_batch_preserves_page_cap_and_resume_token(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    fake.search_pages[("p2p", False, None)] = MessagePage(
        [
            _message("om_1", chat_type="p2p"),
            _message("om_2", chat_type="p2p"),
        ],
        next_page_token="p3",
        has_more=True,
        page_count=2,
    )
    config = _config(daemon=DaemonConfig(ingest_search_max_pages=2))

    IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    ).ingest_p2p(run_id="run_1")

    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None
    assert checkpoint["backlog"]["reason"] == "page_cap_exhausted"
    assert checkpoint["backlog"]["next_page_token"] == "p3"
    assert checkpoint["backlog"]["pages_fetched"] == 2
    assert checkpoint["backlog"]["messages_fetched"] == 2
    assert fake.search_page_limits == [2]


def test_ingestion_sources_rotate_first_chance_across_ticks(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")

    def stage_names() -> list[str]:
        service = IngestionService(
            store=store,
            feishu_client=FakeFeishuClient(),
            config=_config(),
            logger=JSONLLogger(tmp_path / "agent.jsonl"),
        )
        return [stage.__name__ for stage in service.ordered_ingestion_stages()]

    assert stage_names() == ["ingest_group_at_me", "ingest_p2p", "run_active_watch"]
    assert stage_names() == ["ingest_p2p", "run_active_watch", "ingest_group_at_me"]
    assert stage_names() == ["run_active_watch", "ingest_group_at_me", "ingest_p2p"]


def test_message_cap_is_applied_as_page_size_and_resumes(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    fake.search_pages[("p2p", False, None)] = MessagePage(
        [_message("om_1", chat_type="p2p")],
        next_page_token="p2",
        has_more=True,
    )
    fake.search_pages[("p2p", False, "p2")] = MessagePage(
        [_message("om_2", chat_type="p2p")]
    )
    config = _config(daemon=DaemonConfig(ingest_search_max_messages=1))

    IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
    ).ingest_p2p(run_id="run_1")
    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None
    assert checkpoint["backlog"]["reason"] == "message_cap_exhausted"

    IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
    ).ingest_p2p(run_id="run_2")

    assert fake.search_page_sizes == [1, 1]
    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None and "backlog" not in checkpoint


def test_processing_budget_replays_current_page_without_skipping_or_duplicates(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    fake.search_pages[("p2p", False, None)] = MessagePage(
        [
            _message(
                "om_1",
                chat_type="p2p",
                create_time="2026-06-22T10:01:00+08:00",
            )
        ],
        next_page_token="p2",
        has_more=True,
    )
    fake.search_pages[("p2p", False, "p2")] = MessagePage(
        [
            _message(
                "om_3",
                chat_type="p2p",
                create_time="2026-06-22T10:03:00+08:00",
            ),
            _message(
                "om_2",
                chat_type="p2p",
                create_time="2026-06-22T10:02:00+08:00",
            ),
        ],
        next_page_token="p3",
        has_more=True,
    )
    fake.search_pages[("p2p", False, "p3")] = MessagePage(
        [
            _message(
                "om_4",
                chat_type="p2p",
                create_time="2026-06-22T10:04:00+08:00",
            )
        ]
    )
    config = _config(
        daemon=DaemonConfig(
            ingest_tick_budget_seconds=1,
            ingest_search_max_pages=1,
        )
    )

    def service_with_clock(values: list[float]) -> IngestionService:
        iterator = iter(values)
        return IngestionService(
            store=store,
            feishu_client=fake,
            config=config,
            logger=JSONLLogger(tmp_path / "agent.jsonl"),
            clock=lambda: "2026-06-22T10:10:00+08:00",
            monotonic=lambda: next(iterator, values[-1]),
        )

    service_with_clock([0.0, 0.0, 0.0]).ingest_p2p(run_id="run_1")

    # The second page reaches its page cap, but deadline exhaustion while
    # routing om_3 must replay p2 rather than advance to p3.
    service_with_clock([0.0, 0.0, 0.0, 1.0]).ingest_p2p(run_id="run_2")
    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None
    assert "last_success_at" not in checkpoint
    assert checkpoint["backlog"]["reason"] == "tick_budget_exhausted"
    assert checkpoint["backlog"]["fetch_reason"] == "page_cap_exhausted"
    assert checkpoint["backlog"]["next_page_token"] == "p2"
    assert checkpoint["backlog"]["processing"]["completed_items"] == 1

    service_with_clock([0.0, 0.0, 0.0]).ingest_p2p(run_id="run_3")
    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None
    assert checkpoint["backlog"]["reason"] == "page_cap_exhausted"
    assert checkpoint["backlog"]["next_page_token"] == "p3"
    assert "processing" not in checkpoint["backlog"]

    service_with_clock([0.0, 0.0, 0.0]).ingest_p2p(run_id="run_4")

    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None
    assert checkpoint["last_success_at"] == "2026-06-22T02:10:00+00:00"
    assert "backlog" not in checkpoint
    assert fake.calls[-4:] == [
        "search:p2p:False:None",
        "search:p2p:False:p2",
        "search:p2p:False:p2",
        "search:p2p:False:p3",
    ]
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"] == 4
        routes = [
            row["route"]
            for row in conn.execute("SELECT route FROM routing_audits ORDER BY id")
        ]
    assert routes == ["new_task", "attach_task", "attach_task", "attach_task"]


def test_processing_cursor_replays_from_start_when_the_fetched_prefix_changes(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    original = _message(
        "om_2",
        chat_type="p2p",
        create_time="2026-06-22T10:02:00+08:00",
    )
    later = _message(
        "om_3",
        chat_type="p2p",
        create_time="2026-06-22T10:03:00+08:00",
    )
    fake.search_pages[("p2p", False, None)] = MessagePage([original, later])
    config = _config(daemon=DaemonConfig(ingest_tick_budget_seconds=1))

    first_clock = iter([0.0, 0.0, 0.0, 1.0])
    IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
        monotonic=lambda: next(first_clock, 1.0),
    ).ingest_p2p(run_id="run_1")

    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None
    assert checkpoint["backlog"]["processing"]["completed_items"] == 1

    # A late earlier message changes the replayed prefix.  Replaying all items
    # is safe; trusting only the old item count would skip om_2 instead.
    early = _message(
        "om_1",
        chat_type="p2p",
        create_time="2026-06-22T10:01:00+08:00",
    )
    fake.search_pages[("p2p", False, None)] = MessagePage([early, original, later])
    second_clock = iter([0.0, 0.0, 0.0, 0.0, 0.0])
    IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
        monotonic=lambda: next(second_clock, 0.0),
    ).ingest_p2p(run_id="run_2")

    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None and "backlog" not in checkpoint
    with store.connect() as conn:
        message_ids = {
            row["message_id"] for row in conn.execute("SELECT message_id FROM messages")
        }
    assert message_ids == {"om_1", "om_2", "om_3"}
    assert "ingestion_processing_cursor_reset" in (tmp_path / "agent.jsonl").read_text(
        encoding="utf-8"
    )


def test_processing_cursor_ignores_nonsemantic_replay_enrichment(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    first = _message(
        "om_1",
        chat_type="p2p",
        create_time="2026-06-22T10:01:00+08:00",
    )
    second = _message(
        "om_2",
        chat_type="p2p",
        create_time="2026-06-22T10:02:00+08:00",
    )
    fake.search_pages[("p2p", False, None)] = MessagePage([first, second])
    config = _config(daemon=DaemonConfig(ingest_tick_budget_seconds=1))

    first_clock = iter([0.0, 0.0, 0.0, 1.0])
    IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
        monotonic=lambda: next(first_clock, 1.0),
    ).ingest_p2p(run_id="run_1")

    replayed_first = dict(first)
    replayed_first["reactions"] = [{"reaction_type": {"emoji_type": "THUMBSUP"}}]
    fake.search_pages[("p2p", False, None)] = MessagePage([replayed_first, second])
    second_clock = iter([0.0, 0.0, 0.0])
    IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
        monotonic=lambda: next(second_clock, 0.0),
    ).ingest_p2p(run_id="run_2")

    with store.connect() as conn:
        routes = [
            row["route"]
            for row in conn.execute("SELECT route FROM routing_audits ORDER BY id")
        ]
    assert routes == ["new_task", "attach_task"]
    assert "ingestion_processing_cursor_reset" not in (
        tmp_path / "agent.jsonl"
    ).read_text(encoding="utf-8")


def test_processing_cursor_replays_position_enrichment(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    first = _message("om_1", chat_type="p2p", create_time="2026-06-22T10:01:00+08:00")
    second = _message("om_2", chat_type="p2p", create_time="2026-06-22T10:02:00+08:00")
    fake.search_pages[("p2p", False, None)] = MessagePage([first, second])
    config = _config(daemon=DaemonConfig(ingest_tick_budget_seconds=1))

    first_clock = iter([0.0, 0.0, 0.0, 1.0])
    IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
        monotonic=lambda: next(first_clock, 1.0),
    ).ingest_p2p(run_id="run_1")

    fake.search_pages[("p2p", False, None)] = MessagePage(
        [first | {"message_position": "42"}, second]
    )
    second_clock = iter([0.0, 0.0, 0.0, 0.0])
    IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
        monotonic=lambda: next(second_clock, 0.0),
    ).ingest_p2p(run_id="run_2")

    row = store.get_message("om_1")
    assert row is not None and json.loads(row["raw_json"])["message_position"] == "42"
    assert row["revision"] == 1
    assert "ingestion_processing_cursor_reset" in (tmp_path / "agent.jsonl").read_text(
        encoding="utf-8"
    )


def test_position_conflict_refetches_current_snapshot_and_stays_blocked_on_failure(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    fake = FakeFeishuClient()
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    first = _message("om_1", thread_id="omt_1", mentions=[{"open_id": "ou_owner"}]) | {
        "message_position": "42",
        "thread_message_position": "-1",
    }
    conflict = first | {"message_position": "-3", "thread_message_position": "0"}
    service.process_raw_message(
        first, source="group_at_me", default_chat_type="group", run_id="run_1"
    )
    fake.current_message_error = RuntimeError("mget unavailable")
    with pytest.raises(RuntimeError, match="mget unavailable"):
        service.process_raw_message(
            conflict, source="group_at_me", default_chat_type="group", run_id="run_2"
        )
    row = store.get_message("om_1")
    assert row is not None and json.loads(row["raw_json"])["reply_position_conflict"]

    fake.current_message_error = None
    fake.current_messages["om_1"] = conflict
    service.process_raw_message(
        conflict, source="group_at_me", default_chat_type="group", run_id="run_3"
    )
    row = store.get_message("om_1")
    assert row is not None
    raw = json.loads(row["raw_json"])
    assert "reply_position_conflict" not in raw
    assert raw["thread_message_position"] == "0"
    assert fake.calls.count("mget:user") == 2


def test_fetch_reserve_leaves_time_to_process_before_the_tick_deadline(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    fake.search_pages[("p2p", False, None)] = MessagePage(
        [_message("om_1", chat_type="p2p")],
        next_page_token="p2",
        has_more=True,
    )
    fake.search_pages[("p2p", False, "p2")] = MessagePage(
        [_message("om_2", chat_type="p2p")]
    )
    config = _config(daemon=DaemonConfig(ingest_tick_budget_seconds=10))

    # The soft fetch deadline is five seconds before the ten-second deadline.
    # It stops before p2, leaving enough time to route the first fetched page.
    first_clock = iter([0.0, 0.0, 5.0, 5.0])
    first = IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
        monotonic=lambda: next(first_clock, 5.0),
    ).ingest_p2p(run_id="run_1")

    assert first.processed == 1
    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None
    assert checkpoint["backlog"]["reason"] == "tick_budget_exhausted"
    assert checkpoint["backlog"]["next_page_token"] == "p2"
    assert "processing" not in checkpoint["backlog"]

    second_clock = iter([0.0, 0.0, 0.0])
    second = IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
        monotonic=lambda: next(second_clock, 0.0),
    ).ingest_p2p(run_id="run_2")

    assert second.processed == 1
    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None and "backlog" not in checkpoint
    assert fake.calls == ["search:p2p:False:None", "search:p2p:False:p2"]


def test_invalid_resumed_page_token_restarts_fixed_window_without_duplicates(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    config = _config(daemon=DaemonConfig(ingest_search_max_pages=1))
    first = _message("om_1", chat_type="p2p")
    second = _message("om_2", chat_type="p2p")
    fake.search_pages[("p2p", False, None)] = MessagePage(
        [first], next_page_token="expired", has_more=True
    )
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    service.ingest_p2p(run_id="run_1")
    fake.search_pages[("p2p", False, "expired")] = RuntimeError("invalid page token")

    with pytest.raises(RuntimeError, match="invalid page token"):
        IngestionService(
            store=store,
            feishu_client=fake,
            config=config,
            logger=JSONLLogger(tmp_path / "agent.jsonl"),
            clock=lambda: "2026-06-22T10:10:00+08:00",
        ).ingest_p2p(run_id="run_2")

    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None
    assert checkpoint["backlog"]["next_page_token"] is None
    assert checkpoint["backlog"]["restart_count"] == 1
    fake.search_pages[("p2p", False, None)] = MessagePage(
        [first], next_page_token="fresh", has_more=True
    )
    fake.search_pages[("p2p", False, "fresh")] = MessagePage([second])
    IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    ).ingest_p2p(run_id="run_3")
    IngestionService(
        store=store,
        feishu_client=fake,
        config=config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    ).ingest_p2p(run_id="run_4")

    checkpoint = store.get_checkpoint("ingest.p2p")
    assert checkpoint is not None and "backlog" not in checkpoint
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"] == 2


def test_existing_message_without_route_audit_is_routed_on_retry(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    router = FailingOnceRouter(store)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        router=router,  # type: ignore[arg-type]
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    raw = _message("om_retry", chat_type="p2p", sender_id="ou_a")

    try:
        service.process_raw_message(
            raw, source="p2p", default_chat_type="p2p", run_id="run_1"
        )
    except RuntimeError:
        pass
    else:  # pragma: no cover - defensive
        raise AssertionError("router failure did not raise")

    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"] == 1
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM routing_audits").fetchone()["c"]
            == 0
        )

    retried = service.process_raw_message(
        raw, source="p2p", default_chat_type="p2p", run_id="run_1"
    )

    assert retried is not None
    assert retried.decision.route == "new_task"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 1
        audit = conn.execute(
            "SELECT route FROM routing_audits WHERE message_id = ?",
            ("om_retry",),
        ).fetchone()
    assert audit["route"] == "new_task"


def test_route_audit_failure_rolls_back_task_mutation(tmp_path: Path) -> None:
    store = FailingAuditStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    raw = _message("om_audit_retry", chat_type="p2p", sender_id="ou_a")

    with pytest.raises(RuntimeError, match="audit failed"):
        service.process_raw_message(
            raw, source="p2p", default_chat_type="p2p", run_id="run_1"
        )

    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 0
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM routing_audits").fetchone()["c"]
            == 0
        )

    retried = service.process_raw_message(
        raw, source="p2p", default_chat_type="p2p", run_id="run_1"
    )

    assert retried is not None
    assert retried.decision.route == "new_task"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 1
        audit = conn.execute(
            "SELECT route FROM routing_audits WHERE message_id = ?",
            ("om_audit_retry",),
        ).fetchone()
    assert audit["route"] == "new_task"


def test_resource_store_failure_is_retried_for_duplicate_message(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    store = FailingResourceStore(tmp_path / "agent.sqlite3")
    fake = FakeFeishuClient()
    cfg = _config(chats={"oc_1": ChatPolicyConfig(bot_joined=True)})
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    raw = _message(
        "om_resource_retry", mentions=[{"open_id": "ou_owner"}], image_key="img_retry"
    )

    with pytest.raises(RuntimeError, match="resource store failed"):
        service.process_raw_message(
            raw, source="group_at_me", default_chat_type="group", run_id="run_1"
        )

    with store.connect() as conn:
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM routing_audits").fetchone()["c"]
            == 1
        )
        assert conn.execute("SELECT COUNT(*) AS c FROM resources").fetchone()["c"] == 0
    assert len(fake.downloads) == 1

    retried = service.process_raw_message(
        raw,
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    assert retried is not None
    assert retried.decision.reason == "duplicate_message"
    assert len(fake.downloads) == 2
    with store.connect() as conn:
        resource = conn.execute(
            "SELECT download_status FROM resources WHERE file_key = ?",
            ("img_retry",),
        ).fetchone()
    assert resource["download_status"] == "downloaded"


def test_p2p_burst_window_attaches_single_active_sender_candidate(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    first = service.process_raw_message(
        _message(
            "om_1",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_a",
            create_time="2026-06-22T10:00:00+08:00",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    second = service.process_raw_message(
        _message(
            "om_2",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_a",
            text="https://example.com",
            create_time="2026-06-22T10:00:20+08:00",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    third = service.process_raw_message(
        _message(
            "om_3",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_a",
            text="好滴好滴",
            create_time="2026-06-22T10:00:40+08:00",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert first is not None and first.decision.route == "new_task"
    assert second is not None and second.decision.route == "attach_task"
    assert second.decision.reason == "burst_window"
    assert second.decision.matched_by == "burst_window"
    assert third is not None and third.decision.route == "attach_task"
    assert third.decision.reason == "burst_window"
    assert third.decision.matched_by == "burst_window"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 1
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM task_messages").fetchone()["c"] == 3
        )


def test_p2p_burst_window_expired_uses_router_placeholder(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(lifecycle=LifecycleConfig(burst_attach_seconds=60)),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    first = service.process_raw_message(
        _message(
            "om_1",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_a",
            create_time="2026-06-22T10:00:00+08:00",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    second = service.process_raw_message(
        _message(
            "om_2",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_a",
            create_time="2026-06-22T10:02:01+08:00",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert first is not None and first.decision.route == "new_task"
    assert second is not None and second.decision.route == "ambiguous"
    assert second.decision.reason == "router_placeholder"
    with store.connect() as conn:
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM task_messages").fetchone()["c"] == 1
        )


def test_group_at_me_burst_window_attaches_same_sender_same_chat(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store, "oc_group")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    first = service.process_raw_message(
        _message(
            "om_1",
            chat_id="oc_group",
            chat_type="group",
            sender_id="ou_a",
            mentions=[{"open_id": "ou_owner"}],
            create_time="2026-06-22T10:00:00+08:00",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    second = service.process_raw_message(
        _message(
            "om_2",
            chat_id="oc_group",
            chat_type="group",
            sender_id="ou_a",
            mentions=[{"open_id": "ou_owner"}],
            create_time="2026-06-22T10:00:30+08:00",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    assert first is not None and first.decision.route == "new_task"
    assert second is not None and second.decision.route == "attach_task"
    assert second.decision.reason == "burst_window"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 1
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM task_messages").fetchone()["c"] == 2
        )


def test_active_watch_same_sender_within_burst_window_still_uses_router_placeholder(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    first = service.process_raw_message(
        _message(
            "om_1",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_a",
            create_time="2026-06-22T10:00:00+08:00",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    second = service.process_raw_message(
        _message(
            "om_2",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_a",
            create_time="2026-06-22T10:00:30+08:00",
        ),
        source="active_watch",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert first is not None and first.decision.route == "new_task"
    assert second is not None and second.decision.route == "ambiguous"
    assert second.decision.reason == "router_placeholder"
    with store.connect() as conn:
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM task_messages").fetchone()["c"] == 1
        )


def test_burst_window_attaches_when_only_one_of_multiple_candidates_is_eligible(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    task_ids: list[int] = []
    for message_id, sent_at in (
        ("om_old_root", "2026-06-22T09:58:00+08:00"),
        ("om_recent_root", "2026-06-22T10:00:10+08:00"),
    ):
        message = service.normalizer.normalize(
            _message(
                message_id,
                chat_id="ou_chat",
                chat_type="p2p",
                sender_id="ou_a",
                create_time=sent_at,
            ),
            default_chat_type="p2p",
        )
        store.upsert_message(message)
        task = store.create_task_for_message(
            message,
            watch_until="2026-06-22T12:10:00+08:00",
        )
        task_ids.append(task.id)

    result = service.process_raw_message(
        _message(
            "om_3",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_a",
            create_time="2026-06-22T10:00:20+08:00",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert result is not None and result.decision.route == "attach_task"
    assert result.decision.reason == "burst_window"
    assert result.decision.matched_by == "burst_window"
    assert result.decision.candidates_count == 2
    assert result.task is not None and result.task.id == task_ids[1]
    with store.connect() as conn:
        assert (
            conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM task_messages
                WHERE task_id = ? AND message_id = ?
                """,
                (task_ids[1], "om_3"),
            ).fetchone()["c"]
            == 1
        )
        assert (
            conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM task_messages
                WHERE task_id = ? AND message_id = ?
                """,
                (task_ids[0], "om_3"),
            ).fetchone()["c"]
            == 0
        )


def test_burst_window_multiple_same_sender_candidates_uses_router_placeholder(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    for message_id, sent_at in (
        ("om_root_1", "2026-06-22T10:00:00+08:00"),
        ("om_root_2", "2026-06-22T10:00:10+08:00"),
    ):
        message = service.normalizer.normalize(
            _message(
                message_id,
                chat_id="ou_chat",
                chat_type="p2p",
                sender_id="ou_a",
                create_time=sent_at,
            ),
            default_chat_type="p2p",
        )
        store.upsert_message(message)
        store.create_task_for_message(
            message,
            watch_until="2026-06-22T12:10:00+08:00",
        )

    result = service.process_raw_message(
        _message(
            "om_3",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_a",
            create_time="2026-06-22T10:00:20+08:00",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert result is not None and result.decision.route == "ambiguous"
    assert result.decision.reason == "router_placeholder"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 2
        assert (
            conn.execute("SELECT COUNT(*) AS c FROM task_messages").fetchone()["c"] == 2
        )


def test_p2p_single_active_without_candidate_creates_new_task(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    first = service.process_raw_message(
        _message("om_1", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    second = service.process_raw_message(
        _message("om_2", chat_id="ou_chat", chat_type="p2p", sender_id="ou_b"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert first is not None and first.decision.route == "new_task"
    assert second is not None and second.decision.route == "new_task"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 2


def test_top_level_reply_to_string_uses_reply_shortcut(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_root", mentions=[{"open_id": "ou_owner"}]),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    reply = _message("om_reply", sender_id="ou_other")
    reply["reply_to"] = "om_root"

    attached = service.process_raw_message(
        reply,
        source="active_watch",
        default_chat_type="group",
        run_id="run_1",
    )

    assert attached is not None
    assert attached.decision.route == "attach_task"
    assert attached.decision.matched_by == "reply_to_msg"
    with store.connect() as conn:
        row = conn.execute(
            "SELECT reply_to_message_id FROM messages WHERE message_id = ?",
            ("om_reply",),
        ).fetchone()
    assert row["reply_to_message_id"] == "om_root"


def test_thread_unique_match_uses_thread_shortcut(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_root", thread_id="omt_1", mentions=[{"open_id": "ou_owner"}]),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert created is not None and created.task is not None

    attached = service.process_raw_message(
        _message("om_thread_follow", thread_id="omt_1", sender_id="ou_other"),
        source="active_watch",
        default_chat_type="group",
        run_id="run_1",
    )

    assert attached is not None
    assert attached.decision.route == "attach_task"
    assert attached.decision.matched_by == "thread"


@pytest.mark.parametrize("root_in_main", [False, True])
def test_active_watch_includes_main_when_root_with_thread_is_in_main(
    tmp_path: Path, root_in_main: bool
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    fake = FakeFeishuClient()
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    root = _message(
        "om_root", thread_id="omt_1", mentions=[{"open_id": "ou_owner"}]
    ) | {
        "message_position": "42" if root_in_main else "-3",
        "thread_message_position": "-1" if root_in_main else "0",
    }
    service.process_raw_message(
        root, source="group_at_me", default_chat_type="group", run_id="run_1"
    )
    fake.chat_pages[("oc_1", None)] = MessagePage(
        [
            _message(
                "om_main_follow",
                reply_to="om_root",
                create_time="2026-06-22T10:09:00+08:00",
            )
        ]
    )
    fake.thread_pages[("omt_1", None)] = MessagePage(
        [
            _message(
                "om_thread_follow",
                thread_id="omt_1",
                create_time="2026-06-22T10:09:10+08:00",
            )
        ]
    )
    service.run_active_watch(run_id="run_2")
    assert "thread:omt_1:None" in fake.calls
    assert ("chat:oc_1:None" in fake.calls) is root_in_main
    assert (store.get_message("om_main_follow") is not None) is root_in_main
    assert store.get_message("om_thread_follow") is not None


def test_reply_to_wins_over_conflicting_thread_and_burst_signals(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    reply_root = service.normalizer.normalize(
        _message("om_reply_root", sender_id="ou_a", thread_id="omt_reply"),
        default_chat_type="group",
    )
    thread_root = service.normalizer.normalize(
        _message(
            "om_thread_root",
            sender_id="ou_conflict",
            thread_id="omt_conflict",
            create_time="2026-06-22T10:00:10+08:00",
        ),
        default_chat_type="group",
    )
    for root in (reply_root, thread_root):
        store.upsert_message(root)
        store.create_task_for_message(root, watch_until="2026-06-22T12:10:00+08:00")

    result = service.process_raw_message(
        _message(
            "om_conflict",
            sender_id="ou_conflict",
            thread_id="omt_conflict",
            reply_to="om_reply_root",
            mentions=[{"open_id": "ou_owner"}],
            create_time="2026-06-22T10:00:20+08:00",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    assert result is not None and result.task is not None
    assert result.decision.route == "attach_task"
    assert result.decision.matched_by == "reply_to_msg"
    assert result.task.root_message_id == "om_reply_root"
    assert result.decision.candidates_count == 2


def test_thread_wins_over_conflicting_burst_signal(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    thread_root = service.normalizer.normalize(
        _message("om_thread_root", sender_id="ou_a", thread_id="omt_match"),
        default_chat_type="group",
    )
    burst_root = service.normalizer.normalize(
        _message(
            "om_burst_root",
            sender_id="ou_conflict",
            thread_id="omt_other",
            create_time="2026-06-22T10:00:10+08:00",
        ),
        default_chat_type="group",
    )
    for root in (thread_root, burst_root):
        store.upsert_message(root)
        store.create_task_for_message(root, watch_until="2026-06-22T12:10:00+08:00")

    result = service.process_raw_message(
        _message(
            "om_conflict",
            sender_id="ou_conflict",
            thread_id="omt_match",
            mentions=[{"open_id": "ou_owner"}],
            create_time="2026-06-22T10:00:20+08:00",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    assert result is not None and result.task is not None
    assert result.decision.route == "attach_task"
    assert result.decision.matched_by == "thread"
    assert result.task.root_message_id == "om_thread_root"
    assert result.decision.candidates_count == 2


def test_cross_chat_reply_reference_cannot_attach_foreign_task(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store, "oc_foreign", "oc_local")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    foreign_root = service.normalizer.normalize(
        _message("om_foreign", chat_id="oc_foreign", sender_id="ou_a"),
        default_chat_type="group",
    )
    store.upsert_message(foreign_root)
    foreign_task = store.create_task_for_message(
        foreign_root, watch_until="2026-06-22T12:10:00+08:00"
    )

    result = service.process_raw_message(
        _message(
            "om_local",
            chat_id="oc_local",
            sender_id="ou_b",
            reply_to="om_foreign",
            mentions=[{"open_id": "ou_owner"}],
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    assert result is not None and result.task is not None
    assert result.decision.route == "new_task"
    assert result.task.chat_id == "oc_local"
    assert result.task.id != foreign_task.id
    assert store.find_task_ids_for_message("om_local") == [result.task.id]


def test_edited_message_can_return_to_earlier_content_after_current_readback(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    fake = FakeFeishuClient()
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
    )
    original = _message("om_reverted", text="A")
    edited = _message("om_reverted", text="B")
    service.process_raw_message(
        original, source="group_at_me", default_chat_type="group", run_id="run_1"
    )
    service.process_raw_message(
        edited, source="group_at_me", default_chat_type="group", run_id="run_2"
    )
    fake.current_messages["om_reverted"] = original

    service.process_raw_message(
        original, source="group_at_me", default_chat_type="group", run_id="run_3"
    )

    stored = store.get_message("om_reverted")
    assert stored is not None
    assert (stored["text"], stored["revision"]) == ("A", 3)
    assert fake.calls.count("mget:user") == 1


def test_older_poll_snapshot_uses_current_readback_without_rolling_back(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    fake = FakeFeishuClient()
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
    )
    original = _message("om_stale", text="A")
    edited = _message("om_stale", text="B")
    for raw in (original, edited):
        service.process_raw_message(
            raw, source="group_at_me", default_chat_type="group", run_id="run_1"
        )
    fake.current_messages["om_stale"] = edited

    service.process_raw_message(
        original, source="group_at_me", default_chat_type="group", run_id="run_2"
    )

    stored = store.get_message("om_stale")
    assert stored is not None
    assert (stored["text"], stored["revision"]) == ("B", 2)
    assert fake.calls.count("mget:user") == 1


def test_historical_snapshot_readback_failure_preserves_current_revision(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    fake = FakeFeishuClient()
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
    )
    original = _message("om_retry", text="A")
    edited = _message("om_retry", text="B")
    for raw in (original, edited):
        service.process_raw_message(
            raw, source="group_at_me", default_chat_type="group", run_id="run_1"
        )
    fake.current_message_error = RuntimeError("readback unavailable")

    with pytest.raises(RuntimeError, match="readback unavailable"):
        service.process_raw_message(
            original, source="group_at_me", default_chat_type="group", run_id="run_2"
        )

    stored = store.get_message("om_retry")
    assert stored is not None
    assert (stored["text"], stored["revision"]) == ("B", 2)


def test_revision_keeps_original_task_despite_new_conflicting_signals(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    original = service.process_raw_message(
        _message(
            "om_original",
            sender_id="ou_a",
            mentions=[{"open_id": "ou_owner"}],
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert original is not None and original.task is not None
    conflicting_root = service.normalizer.normalize(
        _message(
            "om_conflicting_root",
            sender_id="ou_b",
            thread_id="omt_conflicting",
        ),
        default_chat_type="group",
    )
    store.upsert_message(conflicting_root)
    conflicting_task = store.create_task_for_message(
        conflicting_root, watch_until="2026-06-22T12:10:00+08:00"
    )

    revised = service.process_raw_message(
        _message(
            "om_original",
            sender_id="ou_a",
            text="edited",
            thread_id="omt_conflicting",
            reply_to="om_conflicting_root",
            mentions=[{"open_id": "ou_owner"}],
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_2",
    )

    assert revised is not None and revised.task is not None
    assert revised.decision.route == "attach_task"
    assert revised.decision.reason == "source_revision"
    assert revised.decision.matched_by == "source_revision"
    assert revised.task.id == original.task.id
    assert revised.task.id != conflicting_task.id


def test_owner_takeover_closes_task_and_cancels_pending_work(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_1", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    store.insert_action_for_test(idempotency_key="reply_1", task_id=created.task.id)
    store.insert_approval_for_test(short_id="a_1", task_id=created.task.id)

    takeover = service.process_raw_message(
        _message(
            "om_owner",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_owner",
            reply_to="om_1",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert takeover is not None and takeover.decision.route == "human_taken_over"
    with store.connect() as conn:
        task = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (created.task.id,)
        ).fetchone()
        action = conn.execute(
            "SELECT status FROM actions WHERE idempotency_key = ?", ("reply_1",)
        ).fetchone()
        approval = conn.execute(
            "SELECT status FROM approvals WHERE short_id = ?", ("a_1",)
        ).fetchone()
    assert task["status"] == "human_taken_over"
    assert action["status"] == "cancelled"
    assert approval["status"] == "expired"


def test_owner_takeover_cancels_pending_approval_notification(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_1", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    approval_id = store.create_send_reply_approval(
        task_id=created.task.id,
        preview="manual reply",
        payload={"reply_target_message_id": "om_1", "text": "manual reply"},
        notify_payload={"reason": "needs_owner_approval"},
    )
    with store.connect() as conn:
        notification = conn.execute(
            "SELECT id, status, approval_id FROM actions WHERE kind = 'owner_notification'"
        ).fetchone()
    assert notification["status"] == "pending"
    assert notification["approval_id"] == approval_id

    takeover = service.process_raw_message(
        _message(
            "om_owner",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_owner",
            reply_to="om_1",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert takeover is not None and takeover.decision.route == "human_taken_over"
    dispatchable_ids = {action.id for action in store.list_dispatchable_actions()}
    with store.connect() as conn:
        approval = conn.execute(
            "SELECT status FROM approvals WHERE id = ?", (approval_id,)
        ).fetchone()
        notification_after = conn.execute(
            "SELECT status FROM actions WHERE id = ?",
            (notification["id"],),
        ).fetchone()
    assert approval["status"] == "expired"
    assert notification_after["status"] == "cancelled"
    assert notification["id"] not in dispatchable_ids


def test_owner_takeover_expires_tool_action_pending_approval(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_1", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    store.insert_approval_for_test(
        short_id="a_tool", task_id=created.task.id, kind="tool_action"
    )

    takeover = service.process_raw_message(
        _message(
            "om_owner",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_owner",
            reply_to="om_1",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert takeover is not None and takeover.decision.route == "human_taken_over"
    with store.connect() as conn:
        task = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (created.task.id,)
        ).fetchone()
        approval = conn.execute(
            "SELECT status FROM approvals WHERE short_id = ?", ("a_tool",)
        ).fetchone()
    assert task["status"] == "human_taken_over"
    assert approval["status"] == "expired"


def test_p2p_owner_message_without_structural_match_does_not_take_over(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_1", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    store.insert_action_for_test(idempotency_key="reply_1", task_id=created.task.id)
    store.insert_approval_for_test(short_id="a_1", task_id=created.task.id)

    result = service.process_raw_message(
        _message("om_owner", chat_id="ou_chat", chat_type="p2p", sender_id="ou_owner"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert result is not None
    assert result.decision.route == "ignore"
    assert result.decision.reason == "owner_message_not_task_intervention"
    with store.connect() as conn:
        task = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (created.task.id,)
        ).fetchone()
        action = conn.execute(
            "SELECT status FROM actions WHERE idempotency_key = ?", ("reply_1",)
        ).fetchone()
        approval = conn.execute(
            "SELECT status FROM approvals WHERE short_id = ?", ("a_1",)
        ).fetchone()
    assert task["status"] == "watching"
    assert action["status"] == "pending"
    assert approval["status"] == "pending"


def test_owner_takeover_accepts_top_level_reply_to_string(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_root", mentions=[{"open_id": "ou_owner"}]),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    owner_reply = _message("om_owner_reply", sender_id="ou_owner")
    owner_reply["reply_to"] = "om_root"

    takeover = service.process_raw_message(
        owner_reply,
        source="active_watch",
        default_chat_type="group",
        run_id="run_1",
    )

    assert takeover is not None
    assert takeover.decision.route == "human_taken_over"
    with store.connect() as conn:
        task = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (created.task.id,)
        ).fetchone()
    assert task["status"] == "human_taken_over"


def test_owner_takeover_matches_thread_watch_key_without_task_thread_id(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_root", mentions=[{"open_id": "ou_owner"}]),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    follow_up = service.process_raw_message(
        _message("om_follow", sender_id="ou_a", reply_to="om_root", thread_id="omt_1"),
        source="active_watch",
        default_chat_type="group",
        run_id="run_1",
    )
    assert follow_up is not None and follow_up.decision.route == "attach_task"

    takeover = service.process_raw_message(
        _message("om_owner_thread", sender_id="ou_owner", thread_id="omt_1"),
        source="active_watch",
        default_chat_type="group",
        run_id="run_1",
    )

    assert takeover is not None
    assert takeover.decision.route == "human_taken_over"
    with store.connect() as conn:
        task = conn.execute(
            "SELECT status, thread_id FROM tasks WHERE id = ?",
            (created.task.id,),
        ).fetchone()
    assert task["status"] == "human_taken_over"
    assert task["thread_id"] is None


def test_sent_user_identity_agent_message_is_self_message(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_root", mentions=[{"open_id": "ou_owner"}]),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    store.insert_action_for_test(
        idempotency_key="reply_sent",
        task_id=created.task.id,
        status="sent",
        result={"sent_message_id": "om_agent_reply"},
    )

    agent_reply = service.process_raw_message(
        _message(
            "om_agent_reply",
            sender_id="ou_owner",
            reply_to="om_root",
            text="agent reply sent as user",
        ),
        source="active_watch",
        default_chat_type="group",
        run_id="run_1",
    )

    assert agent_reply is not None
    assert agent_reply.decision.route == "ignore"
    assert agent_reply.decision.reason == "self_message"
    with store.connect() as conn:
        task = conn.execute(
            "SELECT status, last_agent_reply, watch_until FROM tasks WHERE id = ?",
            (created.task.id,),
        ).fetchone()
        task_message = conn.execute(
            "SELECT role FROM task_messages WHERE task_id = ? AND message_id = ?",
            (created.task.id, "om_agent_reply"),
        ).fetchone()
    assert task["status"] == "watching"
    assert task["last_agent_reply"] == "agent reply sent as user"
    assert task["watch_until"] == "2026-06-22T04:10:00+00:00"
    assert task_message["role"] == "agent_reply"


def test_closed_recall_records_router_placeholder(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_1", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    store.update_task_after_agent(task_id=created.task.id, status="closed")

    recalled = service.process_raw_message(
        _message("om_2", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert recalled is not None
    assert recalled.decision.route == "ambiguous"
    assert recalled.decision.reason == "closed_recall_router_placeholder"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 1
        audit = conn.execute(
            """
            SELECT route, route_reason, candidates_count, matched_by,
                   target_task_id, router_called
            FROM routing_audits
            WHERE message_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            ("om_2",),
        ).fetchone()
    assert tuple(audit) == (
        "ambiguous",
        "closed_recall_router_placeholder",
        1,
        None,
        None,
        0,
    )


def test_closed_recall_multiple_candidates_remains_ambiguous_with_audit(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    for message_id in ("om_old_1", "om_old_2"):
        message = service.normalizer.normalize(
            _message(
                message_id,
                chat_id="ou_chat",
                chat_type="p2p",
                sender_id=message_id,
                text="共同故障",
            ),
            default_chat_type="p2p",
        )
        store.upsert_message(message)
        task = store.create_task_for_message(
            message,
            watch_until="2026-06-22T02:10:00+00:00",
        )
        store.update_task_after_agent(task_id=task.id, status="closed")

    recalled = service.process_raw_message(
        _message(
            "om_conflict",
            chat_id="ou_chat",
            chat_type="p2p",
            sender_id="ou_new",
            text="共同故障",
        ),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert recalled is not None
    assert recalled.decision.route == "ambiguous"
    assert recalled.decision.reason == "closed_recall_router_placeholder"
    with store.connect() as conn:
        task_count = conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
        audit = conn.execute(
            """
            SELECT route, route_reason, candidates_count, matched_by,
                   target_task_id, router_called
            FROM routing_audits
            WHERE message_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            ("om_conflict",),
        ).fetchone()
    assert task_count == 2
    assert tuple(audit) == (
        "ambiguous",
        "closed_recall_router_placeholder",
        2,
        None,
        None,
        0,
    )


@pytest.mark.parametrize("close_mode", ["operator", "takeover"])
def test_owner_controlled_task_is_excluded_from_closed_recall(
    tmp_path: Path, close_mode: str
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_1", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    if close_mode == "operator":
        store.close_task_by_operator(created.task.id)
    else:
        store.close_task_for_owner_takeover(created.task.id)

    routed = service.process_raw_message(
        _message("om_2", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert routed is not None and routed.task is not None
    assert routed.decision.route == "new_task"
    with store.connect() as conn:
        task_count = conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
        audit = conn.execute(
            """
            SELECT route, route_reason, candidates_count, matched_by,
                   target_task_id, router_called
            FROM routing_audits
            WHERE message_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            ("om_2",),
        ).fetchone()
    assert task_count == 2
    assert tuple(audit) == (
        "new_task",
        "new_trigger",
        0,
        "new_trigger",
        routed.task.id,
        0,
    )


def test_lifecycle_watch_minutes_controls_new_task_watch_until(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(lifecycle=LifecycleConfig(watch_minutes=5)),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    created = service.process_raw_message(
        _message("om_1", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert created is not None and created.task is not None
    with store.connect() as conn:
        task = conn.execute(
            "SELECT watch_until FROM tasks WHERE id = ?", (created.task.id,)
        ).fetchone()
    assert task["watch_until"] == "2026-06-22T02:15:00+00:00"


def test_active_task_lookup_compares_mixed_offsets_as_instants(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    message = MessageNormalizer(owner_open_id="ou_owner").normalize(
        _message("om_mixed_offset", mentions=[{"open_id": "ou_owner"}]),
        default_chat_type="group",
    )
    store.upsert_message(message)
    task = store.create_task_for_message(
        message,
        watch_until="2026-06-22T01:00:00+08:00",
    )

    assert (
        store.get_active_tasks_for_chat("oc_1", now="2026-06-21T18:00:00+00:00") == []
    )

    with store.connect() as conn:
        conn.execute(
            "UPDATE tasks SET watch_until = ? WHERE id = ?",
            ("2026-06-21T23:00:00-07:00", task.id),
        )
    assert [
        row.id
        for row in store.get_active_tasks_for_chat(
            "oc_1", now="2026-06-22T05:00:00+00:00"
        )
    ] == [task.id]


def test_lifecycle_closed_recall_days_bounds_historical_candidates(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(lifecycle=LifecycleConfig(closed_recall_days=1)),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_1", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    store.update_task_after_agent(task_id=created.task.id, status="closed")
    with store.connect() as conn:
        conn.execute(
            "UPDATE tasks SET updated_at = ? WHERE id = ?",
            ("2026-06-20T10:10:00+08:00", created.task.id),
        )

    routed = service.process_raw_message(
        _message("om_2", chat_id="ou_chat", chat_type="p2p", sender_id="ou_a"),
        source="p2p",
        default_chat_type="p2p",
        run_id="run_1",
    )

    assert routed is not None
    assert routed.decision.route == "new_task"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 2


def test_unrelated_closed_task_does_not_block_new_group_task(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    old_task = service.process_raw_message(
        _message(
            "om_old",
            chat_id="oc_1",
            sender_id="ou_a",
            text="分类服务启动失败",
            mentions=[{"open_id": "ou_owner"}],
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert old_task is not None and old_task.task is not None
    store.update_task_after_agent(task_id=old_task.task.id, status="closed")

    new_task = service.process_raw_message(
        _message(
            "om_new",
            chat_id="oc_1",
            sender_id="ou_b",
            text="新的报表权限问题",
            mentions=[{"open_id": "ou_owner"}],
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    assert new_task is not None and new_task.task is not None
    assert new_task.decision.route == "new_task"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 2
        audit = conn.execute(
            """
            SELECT route, route_reason, candidates_count, matched_by,
                   target_task_id, router_called
            FROM routing_audits
            WHERE message_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            ("om_new",),
        ).fetchone()
    assert tuple(audit) == (
        "new_task",
        "new_trigger",
        0,
        "new_trigger",
        new_task.task.id,
        0,
    )


def test_reply_to_closed_task_enters_recall_placeholder(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    old_task = service.process_raw_message(
        _message(
            "om_old",
            chat_id="oc_1",
            sender_id="ou_a",
            text="分类服务启动失败",
            mentions=[{"open_id": "ou_owner"}],
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert old_task is not None and old_task.task is not None
    store.insert_action_for_test(
        idempotency_key="reply_sent_for_recall",
        task_id=old_task.task.id,
        status="sent",
        result={"sent_message_id": "om_agent_reply"},
    )
    agent_reply = service.process_raw_message(
        _message(
            "om_agent_reply",
            chat_id="oc_1",
            sender_id="ou_owner",
            reply_to="om_old",
            text="agent reply",
        ),
        source="active_watch",
        default_chat_type="group",
        run_id="run_1",
    )
    assert agent_reply is not None
    assert agent_reply.decision.reason == "self_message"
    store.update_task_after_agent(task_id=old_task.task.id, status="closed")

    recalled = service.process_raw_message(
        _message(
            "om_reply",
            chat_id="oc_1",
            sender_id="ou_b",
            text="我这边也是这个问题",
            mentions=[{"open_id": "ou_owner"}],
            reply_to="om_agent_reply",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    assert recalled is not None
    assert recalled.decision.route == "ambiguous"
    assert recalled.decision.reason == "closed_recall_router_placeholder"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 1
        task_message = conn.execute(
            """
            SELECT role
            FROM task_messages
            WHERE task_id = ? AND message_id = ?
            """,
            (old_task.task.id, "om_agent_reply"),
        ).fetchone()
        audit = conn.execute(
            """
            SELECT route, route_reason, candidates_count, matched_by,
                   target_task_id, router_called
            FROM routing_audits
            WHERE message_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            ("om_reply",),
        ).fetchone()
    assert task_message["role"] == "agent_reply"
    assert tuple(audit) == (
        "ambiguous",
        "closed_recall_router_placeholder",
        1,
        None,
        None,
        0,
    )


def test_resource_status_downloaded_and_bot_not_joined(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config(
        chats={
            "oc_1": ChatPolicyConfig(bot_joined=True),
            "oc_2": ChatPolicyConfig(bot_joined=False),
        }
    )
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    service.process_raw_message(
        _message("om_img", mentions=[{"open_id": "ou_owner"}], image_key="img_1"),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    service_no_bot = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    service_no_bot.process_raw_message(
        _message(
            "om_img_2",
            chat_id="oc_2",
            mentions=[{"open_id": "ou_owner"}],
            image_key="img_2",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    service.resources.process(
        MessageNormalizer(owner_open_id="ou_owner").normalize(
            _message(
                "om_img",
                mentions=[{"open_id": "ou_owner"}],
                image_key="img_1",
            ),
            default_chat_type="group",
        ),
        run_id="run_2",
    )

    assert fake.downloads[0]["file_key"] == "img_1"
    assert len(fake.downloads) == 1
    assert fake.downloads[0]["output"].startswith("data/resources/om_img/image_")
    assert ".bin.part-" in fake.downloads[0]["output"]
    assert not Path(fake.downloads[0]["output"]).is_absolute()
    with store.connect() as conn:
        statuses = {
            row["file_key"]: row["download_status"]
            for row in conn.execute("SELECT file_key, download_status FROM resources")
        }
        stored_path = conn.execute(
            "SELECT path FROM resources WHERE file_key = ?",
            ("img_1",),
        ).fetchone()["path"]
    assert statuses == {"img_1": "downloaded", "img_2": "bot_not_joined"}
    assert stored_path.startswith("data/resources/om_img/image_")
    assert ".part-" not in stored_path
    assert (tmp_path / stored_path).read_bytes() == b"resource"
    assert not Path(stored_path).is_absolute()


def test_unknown_group_does_not_store_or_download_resources(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config()
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    service.process_raw_message(
        _message(
            "om_unknown_img",
            chat_id="oc_unknown",
            mentions=[{"open_id": "ou_owner"}],
            image_key="img_unknown",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    with store.connect() as conn:
        resource = conn.execute(
            "SELECT download_status, raw_json FROM resources WHERE file_key = ?",
            ("img_unknown",),
        ).fetchone()
    assert resource is None
    assert store.get_message("om_unknown_img") is None


def test_resource_download_disabled_skips_even_when_auto_reply_enabled(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config(
        reply_policy=ReplyPolicyConfig(unknown_group_auto_reply=True),
        chats={
            "oc_1": ChatPolicyConfig(
                auto_reply=True, bot_joined=True, resource_download=False
            )
        },
    )
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    service.process_raw_message(
        _message(
            "om_img_skip", mentions=[{"open_id": "ou_owner"}], image_key="img_skip"
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    with store.connect() as conn:
        resource = conn.execute(
            "SELECT download_status, raw_json FROM resources WHERE file_key = ?",
            ("img_skip",),
        ).fetchone()
    assert fake.downloads == []
    assert resource["download_status"] == "skipped"
    assert "disabled_by_chat_policy" in resource["raw_json"]


def test_resource_download_policy_uses_db_instead_of_runtime_yaml_config(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    db_policy = _config(
        chats={"oc_1": ChatPolicyConfig(bot_joined=True, resource_download=False)}
    )
    runtime_config = _config(
        chats={"oc_1": ChatPolicyConfig(bot_joined=True, resource_download=True)}
    )
    _seed_policy(store, db_policy)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=runtime_config,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    service.process_raw_message(
        _message(
            "om_db_policy_img",
            mentions=[{"open_id": "ou_owner"}],
            image_key="img_db_policy",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    with store.connect() as conn:
        resource = conn.execute(
            "SELECT download_status, raw_json FROM resources WHERE file_key = ?",
            ("img_db_policy",),
        ).fetchone()
    assert fake.downloads == []
    assert resource["download_status"] == "skipped"
    assert "explicit_chat" in resource["raw_json"]
    assert "disabled_by_chat_policy" in resource["raw_json"]


def test_resource_download_success_without_file_records_missing_file(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = FakeFeishuClient()
    fake.write_download_files = False
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config(chats={"oc_1": ChatPolicyConfig(bot_joined=True)})
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    service.process_raw_message(
        _message(
            "om_missing_file",
            mentions=[{"open_id": "ou_owner"}],
            image_key="img_missing",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    with store.connect() as conn:
        resource = conn.execute(
            "SELECT download_status, path FROM resources WHERE file_key = ?",
            ("img_missing",),
        ).fetchone()
    assert resource["download_status"] == "missing_file"
    assert resource["path"] is None
    assert (tmp_path / "data/resources/om_missing_file").is_dir()


def test_failed_resource_download_never_publishes_partial_file(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = PartialFailureFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config(chats={"oc_1": ChatPolicyConfig(bot_joined=True)})
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
    )

    service.process_raw_message(
        _message(
            "om_partial", mentions=[{"open_id": "ou_owner"}], image_key="img_partial"
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    with store.connect() as conn:
        resource = conn.execute(
            "SELECT download_status, path FROM resources WHERE file_key = ?",
            ("img_partial",),
        ).fetchone()
    assert resource["download_status"] == "failed"
    assert resource["path"] is None
    assert not list((tmp_path / "data/resources").rglob("*.*"))


def test_confirmed_bot_not_in_chat_download_records_runtime_absence(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = BotNotInChatFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config(chats={"oc_1": ChatPolicyConfig(bot_joined=True)})
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
    )

    service.process_raw_message(
        _message(
            "om_missing_bot",
            mentions=[{"open_id": "ou_owner"}],
            image_key="img_missing_bot",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    with store.connect() as conn:
        resource = conn.execute(
            "SELECT download_status FROM resources WHERE file_key = ?",
            ("img_missing_bot",),
        ).fetchone()
    fact = store.get_bot_membership_fact("oc_1")
    assert resource["download_status"] == "bot_invisible"
    assert fact is not None
    assert fact["status"] == "absent"
    assert fact["error_code"] == 10002
    assert fact["error_endpoint"] == "resource_download"


def test_resource_quota_guard_removes_only_stale_managed_partial_downloads(
    tmp_path: Path,
) -> None:
    config = _config()
    guard = ResourceQuotaGuard(config=config, base_dir=tmp_path)
    guard.resource_root.mkdir(parents=True)
    stale = guard.resource_root / f"image_deadbeef.bin.part-{'a' * 32}"
    recent = guard.resource_root / f"file_deadbeef.bin.part-{'b' * 32}"
    unrelated = guard.resource_root / "notes.part-old"
    for path in (stale, recent, unrelated):
        path.write_bytes(b"partial")
    stale.touch()
    recent.touch()
    unrelated.touch()
    stale_mtime = 1_000.0
    stale.chmod(0o600)
    os.utime(stale, (stale_mtime, stale_mtime))

    deleted = guard.cleanup_stale_partial_downloads(now=2_000.0)

    assert deleted == 1
    assert not stale.exists()
    assert recent.exists()
    assert unrelated.exists()


def test_resource_quota_counts_download_over_existing_final_as_replacement(
    tmp_path: Path,
) -> None:
    config = _config(storage=StorageConfig(max_resource_dir_bytes=100))
    guard = ResourceQuotaGuard(config=config, base_dir=tmp_path)
    target_dir = guard.resource_root / "om_replace"
    target_dir.mkdir(parents=True)
    final_path = target_dir / "image_deadbeef.bin"
    temporary_path = target_dir / f"image_deadbeef.bin.part-{'a' * 32}"
    other_path = guard.resource_root / "other.bin"
    final_path.write_bytes(b"o" * 60)
    temporary_path.write_bytes(b"n" * 60)
    other_path.write_bytes(b"x" * 30)

    decision = guard.after_download(
        temporary_path,
        attempted_path="data/resources/om_replace/image_deadbeef.bin",
        replacing_path=final_path,
    )

    assert decision.allow is True
    assert temporary_path.exists()


def test_resource_download_rejects_symlinked_parent(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    resource_parent = tmp_path / "data/resources"
    resource_parent.mkdir(parents=True)
    (resource_parent / "om_symlink").symlink_to(outside, target_is_directory=True)
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config(chats={"oc_1": ChatPolicyConfig(bot_joined=True)})
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
    )

    service.process_raw_message(
        _message(
            "om_symlink", mentions=[{"open_id": "ou_owner"}], image_key="img_link"
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    with store.connect() as conn:
        resource = conn.execute(
            "SELECT download_status, path, raw_json FROM resources WHERE file_key = ?",
            ("img_link",),
        ).fetchone()
    assert fake.downloads == []
    assert resource["download_status"] == "failed"
    assert resource["path"] is None
    assert "symbolic link" in resource["raw_json"]
    assert list(outside.iterdir()) == []


def test_oversized_resource_download_is_deleted_and_marked_too_large(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config(
        storage=StorageConfig(max_resource_bytes=4),
        chats={"oc_1": ChatPolicyConfig(bot_joined=True)},
    )
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    service.process_raw_message(
        _message(
            "om_too_large", mentions=[{"open_id": "ou_owner"}], image_key="img_large"
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    with store.connect() as conn:
        resource = conn.execute(
            "SELECT download_status, path, raw_json FROM resources WHERE file_key = ?",
            ("img_large",),
        ).fetchone()
    assert fake.downloads[0]["file_key"] == "img_large"
    assert resource["download_status"] == "too_large"
    assert resource["path"] is None
    assert "resource_too_large" in resource["raw_json"]
    assert not Path(fake.downloads[0]["output"]).exists()
    assert not list((tmp_path / "data/resources").rglob("*.bin"))


@pytest.mark.parametrize(
    ("max_bytes", "max_dir_bytes", "expected_status"),
    [(4, 64, "too_large"), (64, 4, "quota_exceeded")],
)
def test_resource_limit_records_failed_temporary_file_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    max_bytes: int,
    max_dir_bytes: int,
    expected_status: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    unlink = Path.unlink

    def fail_partial_unlink(path: Path, missing_ok: bool = False) -> None:
        if ".bin.part-" in path.name:
            raise PermissionError("simulated cleanup failure")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_partial_unlink)
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config(
        storage=StorageConfig(
            max_resource_bytes=max_bytes, max_resource_dir_bytes=max_dir_bytes
        ),
        chats={"oc_1": ChatPolicyConfig(bot_joined=True)},
    )
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
    )

    service.process_raw_message(
        _message(
            "om_cleanup_failure",
            mentions=[{"open_id": "ou_owner"}],
            image_key="img_cleanup_failure",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    with store.connect() as conn:
        resource = conn.execute(
            "SELECT download_status, path, raw_json FROM resources WHERE file_key = ?",
            ("img_cleanup_failure",),
        ).fetchone()
    assert resource["download_status"] == expected_status
    assert resource["path"] is None
    assert (
        json.loads(resource["raw_json"])["delete_error"] == "simulated cleanup failure"
    )
    resource_root = tmp_path / "data/resources"
    assert not list(resource_root.rglob("*.bin"))
    partials = list(resource_root.rglob("*.bin.part-*"))
    assert len(partials) == 1 and partials[0].read_bytes() == b"resource"
    events = [
        json.loads(line) for line in (tmp_path / "agent.jsonl").read_text().splitlines()
    ]
    blocked = next(
        event
        for event in events
        if event["event"] == "resource_download_blocked_by_quota"
    )
    assert blocked["data"]["details"]["delete_error"] == "simulated cleanup failure"


def test_resource_dir_quota_deletes_download_and_blocks_following_resources(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config(
        storage=StorageConfig(max_resource_dir_bytes=4),
        chats={"oc_1": ChatPolicyConfig(bot_joined=True)},
    )
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    raw = _message(
        "om_quota", mentions=[{"open_id": "ou_owner"}], image_key="img_quota"
    )
    raw["content"]["file_key"] = "file_quota"

    service.process_raw_message(
        raw,
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    with store.connect() as conn:
        resources = conn.execute(
            "SELECT file_key, download_status, path, raw_json FROM resources ORDER BY file_key"
        ).fetchall()
    assert len(fake.downloads) == 1
    assert {row["file_key"]: row["download_status"] for row in resources} == {
        "file_quota": "quota_exceeded",
        "img_quota": "quota_exceeded",
    }
    assert all(row["path"] is None for row in resources)
    assert any("blocked_after_prior_quota" in row["raw_json"] for row in resources)
    assert not Path(fake.downloads[0]["output"]).exists()
    assert not list((tmp_path / "data/resources").rglob("*.bin"))


def test_resource_dir_quota_blocks_following_message_in_same_service(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config(
        storage=StorageConfig(max_resource_dir_bytes=4),
        chats={"oc_1": ChatPolicyConfig(bot_joined=True)},
    )
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    service.process_raw_message(
        _message(
            "om_quota_first",
            mentions=[{"open_id": "ou_owner"}],
            image_key="img_quota_first",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    service.process_raw_message(
        _message(
            "om_quota_second",
            mentions=[{"open_id": "ou_owner"}],
            image_key="img_quota_second",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    with store.connect() as conn:
        resources = conn.execute(
            """
            SELECT message_id, file_key, download_status, path, raw_json
            FROM resources
            ORDER BY message_id
            """
        ).fetchall()
    assert [download["file_key"] for download in fake.downloads] == ["img_quota_first"]
    assert {row["file_key"]: row["download_status"] for row in resources} == {
        "img_quota_first": "quota_exceeded",
        "img_quota_second": "quota_exceeded",
    }
    assert all(row["path"] is None for row in resources)
    second = next(row for row in resources if row["file_key"] == "img_quota_second")
    assert "blocked_after_prior_quota" in second["raw_json"]
    assert not list((tmp_path / "data/resources").rglob("*.bin"))


def test_active_watch_ignores_unmatched_resource_message_without_download(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config(chats={"oc_1": ChatPolicyConfig(bot_joined=True)})
    _seed_policy(store, cfg)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=cfg,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    service.process_raw_message(
        _message("om_root", mentions=[{"open_id": "ou_owner"}]),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )

    ignored = service.process_raw_message(
        _message("om_unmatched", sender_id="ou_other", image_key="img_unmatched"),
        source="active_watch",
        default_chat_type="group",
        run_id="run_1",
    )

    assert ignored is not None and ignored.decision.route == "ignore"
    assert fake.downloads == []
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM resources").fetchone()["c"] == 0


def test_active_watch_suppresses_real_rendered_at_all_from_watched_sender(
    tmp_path: Path,
) -> None:
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_root", sender_id="ou_a", mentions=[{"open_id": "ou_owner"}]),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert created is not None and created.task is not None

    at_all = service.process_raw_message(
        _message("om_all", sender_id="ou_a", text="@_all please check"),
        source="active_watch",
        default_chat_type="group",
        run_id="run_1",
    )

    assert at_all is not None
    assert at_all.decision.route == "ignore"
    assert at_all.decision.reason == "at_all_suppressed"


def test_group_active_watch_only_processes_watch_key_followups(tmp_path: Path) -> None:
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(daemon=DaemonConfig(overlap_seconds=120)),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message(
            "om_root",
            chat_id="oc_1",
            sender_id="ou_a",
            mentions=[{"open_id": "ou_owner"}],
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    direct_mention_new_task = _message(
        "om_new_at",
        chat_id="oc_1",
        sender_id="ou_b",
        text="新的权限问题",
        mentions=[{"open_id": "ou_owner"}],
        create_time="2026-06-22T10:06:00+08:00",
    )
    follow_up = _message(
        "om_follow",
        chat_id="oc_1",
        sender_id="ou_a",
        text="还是同一个问题",
        create_time="2026-06-22T10:07:00+08:00",
    )
    fake.chat_pages[("oc_1", None)] = MessagePage([direct_mention_new_task, follow_up])

    result = service.run_active_watch(run_id="run_1")

    assert result.processed == 1
    assert store.get_message("om_follow") is not None
    assert store.get_message("om_new_at") is None


def test_group_active_watch_leaves_new_direct_mention_for_group_ingest(
    tmp_path: Path,
) -> None:
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(daemon=DaemonConfig(overlap_seconds=120)),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )
    created = service.process_raw_message(
        _message(
            "om_root",
            chat_id="oc_1",
            sender_id="ou_a",
            mentions=[{"open_id": "ou_owner"}],
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    direct_mention_new_task = _message(
        "om_new_at",
        chat_id="oc_1",
        sender_id="ou_b",
        text="新的权限问题",
        mentions=[{"open_id": "ou_owner"}],
    )
    fake.chat_pages[("oc_1", None)] = MessagePage([direct_mention_new_task])

    active_watch_result = service.run_active_watch(run_id="run_1")
    fake.search_pages[("group", True, None)] = MessagePage([direct_mention_new_task])
    group_result = service.ingest_group_at_me(run_id="run_1")

    assert active_watch_result.processed == 0
    assert group_result.processed == 1
    assert store.get_message("om_new_at") is not None
    with store.connect() as conn:
        audit = conn.execute(
            "SELECT route, route_reason FROM routing_audits WHERE message_id = ? ORDER BY id DESC LIMIT 1",
            ("om_new_at",),
        ).fetchone()
    assert audit["route"] == "ambiguous"
    assert audit["route_reason"] == "router_placeholder"


def test_thread_active_watch_filters_by_checkpoint_window(tmp_path: Path) -> None:
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(daemon=DaemonConfig(overlap_seconds=120)),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:20:00+08:00",
    )
    created = service.process_raw_message(
        _message(
            "om_thread_root",
            thread_id="omt_1",
            mentions=[{"open_id": "ou_owner"}],
            create_time="2026-06-22T10:00:00+08:00",
        ),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    activation_id = store.list_chat_policy_activations()[0]["activation_id"]
    checkpoint_key = f"active_watch.thread.omt_1.{activation_id}"
    store.set_checkpoint(
        checkpoint_key, {"last_success_at": "2026-06-22T10:10:00+08:00"}
    )
    fake.thread_pages[("omt_1", None)] = MessagePage(
        [
            _message(
                "om_old_thread",
                thread_id="omt_1",
                create_time="2026-06-22T10:07:59+08:00",
            ),
            _message(
                "om_new_thread",
                thread_id="omt_1",
                create_time="2026-06-22T10:11:00+08:00",
            ),
        ]
    )

    result = service.run_active_watch(run_id="run_1")

    assert result.processed == 1
    assert store.get_checkpoint(checkpoint_key) == {
        "last_success_at": "2026-06-22T02:20:00+00:00",
        "last_drain": {
            "completed_at": "2026-06-22T02:20:00+00:00",
            "messages_fetched": 2,
            "pages_fetched": 1,
        },
    }
    assert store.get_message("om_old_thread") is None
    assert store.get_message("om_new_thread") is not None


def test_thread_active_watch_target_comes_from_watch_key_without_task_thread_id(
    tmp_path: Path,
) -> None:
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(daemon=DaemonConfig(overlap_seconds=120)),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:20:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_root", mentions=[{"open_id": "ou_owner"}]),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    attached = service.process_raw_message(
        _message("om_follow", reply_to="om_root", thread_id="omt_1"),
        source="active_watch",
        default_chat_type="group",
        run_id="run_1",
    )
    assert attached is not None and attached.decision.route == "attach_task"
    fake.thread_pages[("omt_1", None)] = MessagePage(
        [
            _message(
                "om_thread_new",
                thread_id="omt_1",
                create_time="2026-06-22T10:19:00+08:00",
            ),
        ]
    )

    result = service.run_active_watch(run_id="run_1")

    assert result.processed == 1
    assert fake.calls == ["thread:omt_1:None"]
    assert store.get_message("om_thread_new") is not None
    with store.connect() as conn:
        task = conn.execute(
            "SELECT thread_id FROM tasks WHERE id = ?",
            (created.task.id,),
        ).fetchone()
    assert task["thread_id"] is None


def test_group_watch_does_not_read_an_unverified_thread(tmp_path: Path) -> None:
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:20:00+08:00",
    )
    created = service.process_raw_message(
        _message("om_root", mentions=[{"open_id": "ou_owner"}]),
        source="group_at_me",
        default_chat_type="group",
        run_id="run_1",
    )
    assert created is not None and created.task is not None
    with store.connect() as conn:
        conn.execute(
            "DELETE FROM task_watch_keys WHERE task_id = ?", (created.task.id,)
        )
        conn.execute(
            "INSERT INTO task_watch_keys(task_id, key, created_at) VALUES (?, ?, ?)",
            (created.task.id, "thread:omt_unknown", "2026-06-22T02:00:00+00:00"),
        )

    service.run_active_watch(run_id="run_1")

    assert not any(call.startswith("thread:") for call in fake.calls)


def test_daemon_tick_runs_p2_stages_in_order(tmp_path: Path) -> None:
    fake = FakeFeishuClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    cfg = _config()
    _seed_policy(store, cfg)
    daemon = Daemon(
        store=store,
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        health_suite=FakeHealthSuite(),  # type: ignore[arg-type]
        tick_interval_seconds=1,
        dry_run=True,
        app_config=cfg,
        feishu_client=fake,
    )

    results = daemon.run_one_tick(run_id="run_1")

    assert [result.name for result in results] == [
        "bot_membership",
        "processing_retries",
        "approval_inbox",
        "group_at_me",
        "p2p",
        "active_watch",
        "dispatch",
        "retention",
    ]
    assert fake.calls == []
    assert next(result for result in results if result.name == "p2p").ok is False


def test_dry_run_slow_p2p_scope_preserves_group_ingestion_budget(
    tmp_path: Path,
) -> None:
    monotonic_time = [0.0]

    class SlowScopeClient(FakeFeishuClient):
        def auth_status(self, *, verify: bool = True) -> LarkCliResult:
            monotonic_time[0] = 31.0
            return LarkCliResult(["lark-cli", "auth"], 1, error="timeout")

    store = SQLiteStore(tmp_path / "agent.sqlite3")
    _allow_test_groups(store)
    fake = SlowScopeClient()
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(daemon=DaemonConfig(ingest_tick_budget_seconds=30)),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
        monotonic=lambda: monotonic_time[0],
        dry_run=True,
    )

    p2p = service.ingest_p2p(run_id="run")
    group = service.ingest_group_at_me(run_id="run")
    assert "search:group:True:None" in fake.calls
    assert p2p.ok is False and group.ok is True
    assert not any(call.startswith("search:p2p") for call in fake.calls)


def test_dry_run_p2p_enumeration_bounds_each_cli_request(tmp_path: Path) -> None:
    monotonic_time = [0.0]
    timeouts: list[int] = []

    def runner(argv: list[str], timeout: int) -> LarkCliResult:
        timeouts.append(timeout)
        monotonic_time[0] += 4
        if "auth" in argv:
            return LarkCliResult(
                argv, 0, json_data={"identities": {"bot": {"openId": "ou_bot"}}}
            )
        return LarkCliResult(
            argv,
            0,
            json_data={
                "data": {
                    "chats": [],
                    "has_more": True,
                    "page_token": f"p{len(timeouts)}",
                }
            },
        )

    service = IngestionService(
        store=SQLiteStore(tmp_path / "agent.sqlite3"),
        feishu_client=LarkCliClient(timeout_seconds=30, runner=runner),
        config=_config(daemon=DaemonConfig(ingest_tick_budget_seconds=30)),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        monotonic=lambda: monotonic_time[0],
        dry_run=True,
    )
    with pytest.raises(RuntimeError, match="enumeration time budget exhausted"):
        service._dry_run_p2p_scope()
    assert timeouts == [10, 6, 2]
    assert service.ingest_deadline == 42.0


def test_dry_run_queries_only_fully_enumerated_non_bot_p2p_chats(
    tmp_path: Path,
) -> None:
    class ScopedClient(FakeFeishuClient):
        def __init__(self) -> None:
            super().__init__()
            self.finished_enumerating = False

        def auth_status(self, *, verify: bool = True) -> LarkCliResult:
            return LarkCliResult(
                ["lark-cli"], 0, json_data={"identities": {"bot": {"openId": "ou_bot"}}}
            )

        def list_user_p2p_chats(self, *, page_token: str | None = None) -> MessagePage:
            if page_token is None:
                return MessagePage(
                    [
                        {
                            "chat_id": "oc_bot",
                            "chat_mode": "p2p",
                            "p2p_target_id": "ou_bot",
                            "p2p_target_type": "user",
                        }
                    ],
                    has_more=True,
                    next_page_token="next",
                )
            assert page_token == "next"
            self.finished_enumerating = True
            return MessagePage(
                [
                    {
                        "chat_id": "oc_person",
                        "chat_mode": "p2p",
                        "p2p_target_id": "ou_person",
                        "p2p_target_type": "user",
                    }
                ]
            )

        def search_messages(self, **kwargs: Any) -> MessagePage:
            assert self.finished_enumerating
            assert kwargs["chat_id"] == "oc_person"
            return super().search_messages(**kwargs)

    fake = ScopedClient()
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        dry_run=True,
    )

    result = service.ingest_p2p(run_id="run_1")

    assert result.ok
    assert fake.search_chat_ids == ["oc_person"]


@pytest.mark.parametrize("mode", ["missing_bot", "incomplete_page", "unknown_peer"])
def test_dry_run_p2p_fails_closed_without_complete_identity_and_pagination(
    tmp_path: Path, mode: str
) -> None:
    class IncompleteClient(FakeFeishuClient):
        def auth_status(self, *, verify: bool = True) -> LarkCliResult:
            payload = (
                {}
                if mode == "missing_bot"
                else {"identities": {"bot": {"openId": "ou_bot"}}}
            )
            return LarkCliResult(["lark-cli"], 0, json_data=payload)

        def list_user_p2p_chats(self, *, page_token: str | None = None) -> MessagePage:
            if mode == "incomplete_page":
                return MessagePage([], has_more=True)
            return MessagePage([{"chat_id": "oc_x", "chat_mode": "p2p"}])

    fake = IncompleteClient()
    service = IngestionService(
        store=SQLiteStore(tmp_path / "agent.sqlite3"),
        feishu_client=fake,
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        dry_run=True,
    )

    result = service.ingest_p2p(run_id="run_1")

    assert not result.ok
    assert "enumeration failed" in (result.error or "")
    assert not fake.search_chat_ids


def test_approval_inbox_placeholder_does_not_write_checkpoint(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "agent.sqlite3")
    service = IngestionService(
        store=store,
        feishu_client=FakeFeishuClient(),
        config=_config(),
        logger=JSONLLogger(tmp_path / "agent.jsonl"),
        clock=lambda: "2026-06-22T10:10:00+08:00",
    )

    result = service.run_approval_inbox_placeholder(run_id="run_1")

    assert result.name == "approval_inbox"
    assert result.ok is True
    assert store.get_checkpoint("approval_inbox") is None

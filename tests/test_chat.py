from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from workstation.cli import run_cli
from workstation.config import AccountConfig, ConfigError, Credential
from workstation.http import TransportError
from workstation.providers.chat import probe_telegram, run_chat

_RC = AccountConfig("work", "chat", "rocketchat", "https://chat.example.invalid", "work")
_NONE = Credential(type="none")


class Pages:
    def __init__(self, *responses: dict[str, Any] | TransportError) -> None:
        self.responses = iter(responses)
        self.calls: list[tuple[str, dict[str, str]]] = []

    def request_json(
        self, account: AccountConfig, cred: Credential, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        assert method == "GET" and "body" not in kwargs
        self.calls.append((path, kwargs["params"]))
        response = next(self.responses)
        if isinstance(response, TransportError):
            raise response
        return response


@pytest.mark.parametrize(
    ("action", "route", "field", "selector", "history"),
    [
        ("channels", "channels.list.joined", "channels", "R", "channels.history"),
        ("groups", "groups.list", "groups", "group:R", "groups.history"),
        ("dms", "im.list", "ims", "dm:R", "im.history"),
    ],
)
def test_rocket_room_roundtrip(action: str, route: str, field: str, selector: str, history: str) -> None:
    tx = Pages(
        {field: [{"_id": "R", "name": "staff", "usernames": ["alex", "sam"], "e2eKeyId": "not for output"}]},
        {"messages": [{"_id": "m1", "msg": "hi", "u": {"username": "alex"}, "tmid": "parent"}]},
        {"messages": [{"_id": "m2", "msg": "hi again"}]},
    )
    room, = run_chat(_RC, _NONE, tx, action)
    assert tx.calls[0][0] == f"/api/v1/{route}"
    assert room.id == selector and "not for output" not in str(room.to_dict())
    if action == "dms":
        assert "@alex" in room.title and "@sam" in room.title
    msg, = run_chat(_RC, _NONE, tx, "history", channel=room.id)
    assert msg.author == "alex" and msg.extra == {"thread_id": "parent", "room_id": "R", "channel": selector}
    assert tx.calls[1][0] == f"/api/v1/{history}" and tx.calls[1][1]["roomId"] == "R"
    hit, = run_chat(_RC, _NONE, tx, "search", query="hi", channel=room.id)
    assert tx.calls[2][1]["roomId"] == "R" and hit.extra["channel"] == room.id


def test_rocket_thread_and_pagination() -> None:
    tx = Pages(
        {"threads": [{"_id": "parent", "tcount": 2}]},
        {"total": 2, "messages": [{"_id": "a", "tmid": "parent"}]},
        {"total": 2, "messages": [{"_id": "b", "tmid": "parent"}]},
    )
    root, = run_chat(_RC, _NONE, tx, "threads", channel="group:R")
    assert tx.calls[0][0] == "/api/v1/chat.getThreadsList" and tx.calls[0][1]["rid"] == "R"
    assert root.extra["reply_count"] == 2
    replies = run_chat(_RC, _NONE, tx, "thread", item_id=root.extra["thread_id"], limit=2)
    assert [reply.id for reply in replies] == ["a", "b"]
    assert tx.calls[2] == ("/api/v1/chat.getThreadMessages", {"tmid": "parent", "count": "1", "offset": "1"})
    with pytest.raises(ValueError, match="--id"):
        run_chat(_RC, _NONE, tx, "thread")


def test_rocket_global_search_stops_at_repeated_page_or_request_cap() -> None:
    repeated = {"messages": [{"_id": "m1", "rid": "R"}], "total": 1000}
    tx = Pages(repeated, repeated)
    item, = run_chat(_RC, _NONE, tx, "search", query="release")
    assert item.extra["room_id"] == "R"
    assert tx.calls[0] == ("/api/v1/chat.search", {"searchText": "release", "offset": "0", "count": "20"})
    assert tx.calls[1][1]["offset"] == "1"
    tx = Pages(*({"messages": [{"_id": str(i)}], "total": 10000} for i in range(10)))
    assert len(run_chat(_RC, _NONE, tx, "search", query="release", limit=99999)) == 10
    with pytest.raises(TransportError):
        run_chat(_RC, _NONE, Pages({"success": False, "error": "denied"}), "search", query="release")


def test_legacy_search_windows_include_private_rooms_and_never_report_false_empty() -> None:
    tx = Pages(
        TransportError("HTTP 400: error-roomId-param-not-provided"),
        {"channels": [{"_id": "C"}]}, {"messages": []},
        {"groups": [{"_id": "G"}]}, {"messages": [{"_id": "a", "ts": "2025"}]},
        {"ims": [{"_id": f"D{i}"} for i in range(5)]},
        {"messages": [{"_id": "b", "ts": "2026"}]}, {"messages": []}, {"messages": []}, {"messages": []},
        {"channels": []}, {"groups": []}, {"ims": [{"_id": "D4"}], "total": 10}, {"messages": []},
    )
    hits = run_chat(_RC, _NONE, tx, "search", query="report", limit=2)
    assert [hit.extra["channel"] for hit in hits] == ["dm:D0", "group:G"]
    assert hits[0].extra["next_id"] == "rooms:1"
    assert [params["roomId"] for _, params in tx.calls if "roomId" in params] == ["C", "G", "D0", "D1", "D2", "D3"]
    with pytest.raises(TransportError, match="room page too short"):
        run_chat(_RC, _NONE, tx, "search", query="report", item_id=hits[0].extra["next_id"])
    assert tx.calls[-1][1]["offset"] == "4"
    empty = Pages(
        {"channels": []}, {"groups": []}, {"ims": [{"_id": f"D{i}"} for i in range(5)]},
        *({"messages": []} for _ in range(4)),
    )
    note, = run_chat(_RC, _NONE, empty, "search", query="report", item_id="rooms:1")
    assert note.badges == ("continuation",) and note.extra["next_id"] == "rooms:2"


def _chat(cid: int, kind: str, name: str, date: str) -> dict[str, Any]:
    return {
        "name": name, "id": cid, "type": kind,
        "messages": [
            {"type": "message", "id": 1, "date": "2024-01-01", "text": "First"},
            {
                "type": "message", "id": 2, "date": date, "from": "Alex", "photo": "private.jpg",
                "text": ["Release ", {"type": "text_link", "text": "notes", "href": "hidden"}],
            },
            {"type": "service", "id": 3, "text": "service data"},
        ],
    }


def _export(path: Path) -> AccountConfig:
    return AccountConfig(
        "archive", "chat", "telegram_export", "local://telegram-export", "archive", extra={"export_path": str(path)}
    )


def test_desktop_export_cli_rich_text_latest_and_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EVI_WORKSTATION_CREDS_DIR", raising=False)
    monkeypatch.delenv("EVI_WORKSTATION_CONFIG", raising=False)
    export = tmp_path / "result.json"
    export.write_text(json.dumps({"chats": {"list": [
        _chat(12, "personal_chat", "Alex", "2025-01-02"), _chat(15, "private_group", "Work", "2025-01-03"),
    ]}}))
    export.chmod(0o600)
    monkeypatch.setenv("EVI_BROKER_CONFIG", str(export))
    (tmp_path / "workstation.toml").write_text(
        '[accounts.archive]\ndomain="chat"\nprovider="telegram_export"\nbase_url="local://telegram-export"\n'
        'export_path="env://EVI_BROKER_CONFIG"\n'
    )
    creds = tmp_path / ".creds" / "archive.json"
    creds.parent.mkdir()
    creds.write_text('{"type":"none"}')
    creds.chmod(0o600)
    args = ["--root", str(tmp_path), "chat"]
    _, listed = run_cli([*args, "channels"], transport=Pages())
    assert [(item.id, item.title) for item in listed.items] == [("12", "Alex"), ("15", "Work")]
    _, history = run_cli([*args, "history", "--channel", "12"], transport=Pages())
    assert [item.snippet for item in history.items] == ["Release notes", "First"]
    assert history.items[0].author == "Alex" and history.items[0].extra == {"chat_id": "12"}
    assert all(value not in history.to_json() for value in ("private.jpg", "hidden", str(export)))
    _, search = run_cli([*args, "search", "--query", "RELEASE notes", "--limit", "1"], transport=Pages())
    assert [item.title for item in search.items] == ["Work"]
    _, scoped = run_cli([*args, "search", "--query", "First", "--channel", "12"], transport=Pages())
    assert [item.title for item in scoped.items] == ["Alex"]


def test_desktop_single_chat_no_agent_path_and_no_draft(tmp_path: Path) -> None:
    path = tmp_path / "result.json"
    path.write_text(json.dumps(_chat(42, "private_supergroup", "Work", "2025-01-01")))
    path.chmod(0o400)
    acc = _export(path)
    assert str(path) not in probe_telegram(acc, _NONE)
    item, = run_chat(acc, _NONE, Pages(), "history", channel="42", limit=1)
    assert item.snippet == "Release notes"
    with pytest.raises(ValueError, match="Unknown Telegram chat"):
        run_chat(acc, _NONE, Pages(), "history", channel=str(path))
    with pytest.raises(ValueError, match="only"):
        run_chat(replace(acc, mode="draft"), _NONE, Pages(), "draft", channel="42", body="text")
    with pytest.raises(ConfigError, match="read_only"):
        run_chat(replace(acc, mode="read_write"), _NONE, Pages(), "channels")


@pytest.mark.parametrize("unsafe", ["world", "symlink", "parent", "hardlink", "fifo", "owner", "size", "bad-json"])
def test_desktop_rejects_unsafe_files(unsafe: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "private"
    root.mkdir()
    path = root / "result.json"
    path.write_text(json.dumps(_chat(42, "personal_chat", "Private", "2025-01-01")))
    path.chmod(0o600)
    link = tmp_path / "alias"
    if unsafe == "world":
        path.chmod(0o644)
    elif unsafe == "symlink":
        link.symlink_to(path)
        path = link
    elif unsafe == "parent":
        link.symlink_to(root)
        path = link / path.name
    elif unsafe == "hardlink":
        link.hardlink_to(path)
    elif unsafe == "fifo":
        os.mkfifo(link, mode=0o600)
        path = link
    elif unsafe == "owner":
        monkeypatch.setattr(os, "geteuid", lambda: -1)
    elif unsafe == "bad-json":
        path.write_text("Private")
    acc = _export(path)
    if unsafe == "size":
        acc.extra["export_max_bytes"] = 16
    with pytest.raises(ConfigError) as error:
        probe_telegram(acc, _NONE)
    assert str(tmp_path) not in str(error.value) and "Private" not in str(error.value)


def test_desktop_refuses_non_operator_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EVI_BROKER_CONFIG", raising=False)
    for value in ["env://EVI_BROKER_CONFIG", "env://HOME", "file:///result.json", "../result.json", "/data/../x"]:
        account = replace(_export(tmp_path), extra={"export_path": value})
        with pytest.raises(ConfigError):
            run_chat(account, _NONE, Pages(), "channels", channel=str(tmp_path), item_id=str(tmp_path))


def test_desktop_numeric_id_collision_is_not_merged(tmp_path: Path) -> None:
    path = tmp_path / "result.json"
    path.write_text(json.dumps({"chats": {"list": [
        _chat(12, "personal_chat", "Alex", "2025-01-02"), _chat(12, "private_group", "Work", "2025-01-03"),
    ]}}))
    path.chmod(0o600)
    account = _export(path)
    with pytest.raises(ValueError, match="Unknown Telegram chat"):
        run_chat(account, _NONE, Pages(), "history", channel="12")
    chats = run_chat(account, _NONE, Pages(), "channels")
    assert [chat.id for chat in chats] == ["personal_chat:12", "private_group:12"]
    item, = run_chat(account, _NONE, Pages(), "history", channel=chats[0].id, limit=1)
    assert item.title == "Alex" and item.extra == {"chat_id": "personal_chat:12"}

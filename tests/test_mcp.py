from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from workstation.mcp import run_mcp

_ROOT = Path(__file__).resolve().parents[1]
_LIST = ["list", "--server", "catalog"]
_CALL = ["call", "--server", "catalog", "--tool", "lookup_entry", "--arguments"]
_TOKEN = 'synthetic-quote"-<&-token'

# Real, isolated stdio peer. No SDK, shell, network or host credentials.
_PEER = r'''
import json, os, signal, sys, time
from pathlib import Path

mode, probe = sys.argv[1:]
secret = os.environ.get("CATALOG_TOKEN", "missing")
print("private server stderr " + secret, file=sys.stderr)
Path(probe).write_text(json.dumps({
    "pid": os.getpid(), "keys": sorted(os.environ), "home": os.environ["HOME"],
    "authenticated": secret == 'synthetic-quote"-<&-token',
}))

def send(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)

def read(method):
    msg = json.loads(input())
    assert msg["jsonrpc"] == "2.0" and msg["method"] == method
    return msg

init = read("initialize")
assert init["params"]["capabilities"] == {} and init["params"]["protocolVersion"]
if mode == "timeout":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(20)
if mode == "flood":
    sys.stdout.write("x" * 300000)
    sys.exit()
if mode == "wrong-id":
    send(id=True, result={})
if mode == "malformed":
    print("not JSON " + secret, flush=True)
if mode == "rpc-error":
    send(id=init["id"], error={"code": -32000, "message": secret})
send(id=init["id"], result={
    "protocolVersion": "unsupported" if mode == "version" else "2025-06-18",
    "capabilities": {"tools": {}}, "serverInfo": {"name": "fixture", "version": "1"},
})
assert "id" not in read("notifications/initialized")
if mode in ("list", "schema-leak", "cursor-loop"):
    req = read("tools/list")
    send(method="notifications/tools/list_changed")
    send(id="p", method="ping")
    assert json.loads(input()) == {"jsonrpc": "2.0", "id": "p", "result": {}}
    send(id=req["id"], result={"tools": [
        {"name": "unapproved", "inputSchema": {"type": "object"}}
    ], "nextCursor": "next"})
    page = read("tools/list")
    assert page["id"] != req["id"] and page["params"] == {"cursor": "next"}
    result = {"tools": [{
        "name": "lookup_entry", "description": "Find an entry",
        "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
    }]}
    if mode == "schema-leak":
        result["tools"][0]["inputSchema"]["description"] = secret
    if mode == "cursor-loop":
        result["nextCursor"] = "next"
    send(id=page["id"], result=result)
else:
    req = read("tools/call")
    assert req["params"]["name"] == "lookup_entry"
    text = secret if mode in ("tool-error", "leak") else "found"
    if mode == "large":
        text = "z" * 90000
    send(id=req["id"], result={
        "isError": mode == "tool-error", "content": [{"type": "text", "text": text}],
        "structuredContent": req["params"]["arguments"],
    })
assert not sys.stdin.read()
'''


def _private(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def _prepare(root: Path, mode: str = "call", **changes: Any) -> Path:
    private = root / ".creds"
    private.mkdir(mode=0o700)
    script = root / "peer.py"
    script.write_text(_PEER, encoding="utf-8")
    token = root / "token"
    _private(token, _TOKEN)
    _private(private / "catalog.json", json.dumps({"type": "bearer", "token": token.as_uri()}))
    server = {
        "argv": [sys.executable, "-I", str(script), mode, str(root / "probe")],
        "tools": {"lookup_entry": True},
        "env": {"CATALOG_TOKEN": {"auth_ref": "catalog", "field": "token"}},
        "timeout_sec": 1 if mode == "timeout" else 4,
        **changes,
    }
    config = private / "mcp.servers.json"
    _private(config, json.dumps({"servers": {"catalog": server}}))
    return config


def _stopped(root: Path) -> dict[str, Any]:
    probe: dict[str, Any] = json.loads((root / "probe").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(probe["pid"], 0)
    assert not Path(probe["home"]).exists()
    return probe


def test_no_ambient_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configured = tmp_path / "other"
    configured.mkdir()
    _prepare(configured)
    monkeypatch.setenv("EVI_WORKSTATION_ROOT", str(configured))
    monkeypatch.setenv("EVI_WORKSTATION_CREDS_DIR", str(configured / ".creds"))
    result = run_mcp(tmp_path, _LIST)
    assert not result.ok and "not configured" in (result.error or "")
    assert not (configured / "probe").exists()


def test_server_discovery_fits_maximum_catalog(tmp_path: Path) -> None:
    config = _prepare(tmp_path)
    entry = json.loads(config.read_text())["servers"]["catalog"]
    names = [str(n).zfill(64) for n in range(32)]
    _private(config, json.dumps({"servers": dict.fromkeys(names, entry)}))
    result = json.loads(run_mcp(tmp_path, ["servers"]).to_json())
    assert result["ok"] and not result["truncated"]
    assert [item["id"] for item in result["items"]] == names


def test_catalog_filters_paginated_schemas(tmp_path: Path) -> None:
    _prepare(tmp_path, "list")
    servers = run_mcp(tmp_path, ["servers"])
    assert servers.ok and [item.id for item in servers.items] == ["catalog"]
    assert "peer.py" not in servers.to_json() and "CATALOG_TOKEN" not in servers.to_json()
    assert not (tmp_path / "probe").exists()
    result = run_mcp(tmp_path, _LIST)
    assert result.ok and not result.truncated
    assert [item.id for item in result.items] == ["lookup_entry"]
    assert result.items[0].extra["inputSchema"] == {
        "type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"],
    }
    assert "unapproved" not in result.to_json()
    _stopped(tmp_path)


def test_skill_passes_only_mapped_credentials_and_literal_payload(tmp_path: Path) -> None:
    _prepare(tmp_path)
    shutil.copytree(_ROOT / "skills/mcp", tmp_path / "skills/mcp")
    (tmp_path / "src").symlink_to(_ROOT / "src", target_is_directory=True)
    payload = {"q": "$(echo hello); --server unknown\n${CATALOG_TOKEN}", "argv": ["/not/used"], "n": [1, True]}
    run = subprocess.run(
        [sys.executable, "-I", str(tmp_path / "skills/mcp/scripts/run.py"), *_CALL, json.dumps(payload)],
        env={"UNRELATED_TOKEN": "unmapped", "EVI_WORKSTATION_CREDS_DIR": "/not/used", "WORKBENCH_RUNTIME": "unused"},
        capture_output=True, text=True, timeout=6, check=True,
    )
    assert run.stderr == "" and _TOKEN not in run.stdout
    result = json.loads(run.stdout)
    assert result["schema"] == "evi.workstation.v1" and result["ok"] and result["domain"] == "mcp"
    assert result["items"][0]["extra"] == {"text": ["found"], "structuredContent": payload}
    probe = _stopped(tmp_path)
    assert probe["authenticated"]
    assert set(probe["keys"]) <= {"HOME", "PATH", "CATALOG_TOKEN", "LC_CTYPE"}


@pytest.mark.parametrize("args", [
    ["list", "--server", "other"], ["list", "--server", "../catalog"], [*_LIST, "--tool", "unapproved"],
    [*_LIST, "--server", "catalog"], [*_LIST, "--command", "private"], [*_LIST, "--config", "private"],
    ["call", "--server", "catalog", "--tool", "unapproved", "--arguments", "{}"],
    [*_CALL, "[]"], [*_CALL, '{"q": 1, "q": 2}'], [*_CALL, '{"q": NaN}'], [*_CALL, "private"],
    [*_CALL, json.dumps({"q": "x" * 17_000})], [*_CALL, "{}", "--env", "private"],
])
def test_rejects_unapproved_request_before_start(tmp_path: Path, args: list[str]) -> None:
    _prepare(tmp_path)
    result = run_mcp(tmp_path, args)
    assert not result.ok and "private" not in result.to_json()
    assert not (tmp_path / "probe").exists()


@pytest.mark.parametrize("changes", [
    {"argv": "python3"}, {"argv": ["python3"]}, {"argv": ["/bin/false", "line\nbreak"]},
    {"tools": {}}, {"tools": {"*": True}}, {"tools": {"lookup_entry": 1}}, {"shell": True},
    {"timeout_sec": True}, {"timeout_sec": 0}, {"timeout_sec": 46}, {"env": {"API_TOKEN": "literal"}},
    {"env": {"LD_PRELOAD": {"auth_ref": "catalog", "field": "token"}}},
    {"env": {"API_TOKEN": {"auth_ref": "../catalog", "field": "token"}}},
    {"env": {"API_TOKEN": {"auth_ref": "catalog", "field": "__class__"}}},
])
def test_invalid_operator_configuration_fails_closed(tmp_path: Path, changes: dict[str, Any]) -> None:
    _prepare(tmp_path, **changes)
    result = run_mcp(tmp_path, _LIST)
    assert not result.ok and "configuration" in (result.error or "")
    assert not (tmp_path / "probe").exists()


@pytest.mark.parametrize("problem", ["permissions", "symlink", "hardlink", "directory", "dirlink", "credential"])
def test_private_grants_and_secrets(tmp_path: Path, problem: str) -> None:
    path = _prepare(tmp_path)
    if problem == "permissions":
        path.chmod(0o644)
    elif problem == "symlink":
        path.symlink_to(path.rename(tmp_path / "grants"))
    elif problem == "hardlink":
        (tmp_path / "copy").hardlink_to(path)
    elif problem == "directory":
        path.parent.chmod(0o755)
    elif problem == "dirlink":
        path.parent.symlink_to(path.parent.rename(tmp_path / "grants"), target_is_directory=True)
    else:
        (path.parent / "catalog.json").chmod(0o644)
    result = run_mcp(tmp_path, _LIST)
    assert not result.ok and str(tmp_path) not in result.to_json()
    assert not (tmp_path / "probe").exists()


@pytest.mark.parametrize(("mode", "message"), [
    ("timeout", "timed out"), ("flood", "output limit"), ("wrong-id", "response ID"), ("version", "protocol"),
    ("malformed", "invalid JSON"), ("rpc-error", "rejected"), ("tool-error", "failure"),
    ("leak", "withheld"), ("schema-leak", "withheld"), ("cursor-loop", "cursor"),
])
def test_failure_hides_output_and_reaps_peer(tmp_path: Path, mode: str, message: str) -> None:
    _prepare(tmp_path, mode)
    result = run_mcp(tmp_path, _LIST if mode in ("schema-leak", "cursor-loop") else [*_CALL, "{}"])
    assert not result.ok and message in (result.error or "")
    assert "synthetic-quote" not in result.to_json() and "private server stderr" not in result.to_json()
    _stopped(tmp_path)


def test_large_result_is_a_bounded_valid_card(tmp_path: Path) -> None:
    _prepare(tmp_path, "large")
    text = run_mcp(tmp_path, [*_CALL, "{}"]).to_json()
    result = json.loads(text)
    assert len(text.encode()) <= 15_500 and result["ok"] and result["truncated"]
    assert result["items"][0]["snippet"] == "z" * 600
    _stopped(tmp_path)

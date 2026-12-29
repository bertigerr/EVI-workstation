"""Broker skill for a fixed operator-owned set of local MCP servers and tools."""
from __future__ import annotations

import base64
import os
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

from workstation.config import ACCOUNT_ID_RE, WorkstationConfig, _read_private_file_text
from workstation.mcp_stdio import BridgeError, Session, connect, encode, parse_object
from workstation.schema import WorkstationItem, WorkstationResponse

_TOOL = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
_ENV = re.compile(
    r"(?:[A-Z][A-Z0-9_]{0,95}_)?(?:TOKEN|PAT|API_KEY|API_ID|API_HASH|SESSION|SECRET|PASSWORD|USERNAME|USER_ID)"
)
_FIELDS = {"token", "password", "username", "user_id"}
_INVALID_CONFIG = "Invalid MCP server configuration. Check .creds/mcp.servers.json."
_USAGE = "Expected servers, list --server ID [--tool NAME], or call --server ID --tool NAME --arguments JSON."


@dataclass(frozen=True, repr=False)
class _Server:
    argv: list[str]
    tools: frozenset[str]
    env: dict[str, dict[str, str]]
    timeout: int

    def environment(self, root: Path) -> dict[str, str]:
        # Never use discovery or caller-controlled EVI_WORKSTATION_* overrides.
        config = WorkstationConfig(root, root / ".creds", {})
        env: dict[str, str] = {}
        for name, binding in self.env.items():
            ref = binding["auth_ref"]
            if config.credential_permission_issue(ref):
                raise BridgeError("Unsafe MCP credential file. Check ownership and mode 0600.")
            credential = config.load_credential(ref)
            value = getattr(credential, binding["field"])
            if not value or "\0" in value:
                raise BridgeError("MCP credential field is unavailable.")
            env[name] = value
        return env


def _server(raw: object) -> _Server:
    if not isinstance(raw, dict) or raw.keys() - {"argv", "tools", "env", "timeout_sec"}:
        raise BridgeError(_INVALID_CONFIG)
    argv = raw.get("argv")
    tools = raw.get("tools")
    env = raw.get("env", {})
    timeout = raw.get("timeout_sec", 15)
    if (
        not isinstance(argv, list) or not 1 <= len(argv) <= 64
        or not all(isinstance(s, str) and 0 < len(s) <= 4096 and s.isprintable() for s in argv)
        or not Path(argv[0]).is_absolute()
        or not isinstance(tools, dict) or not 1 <= len(tools) <= 64
        or not all(_TOOL.fullmatch(key) and enabled is True for key, enabled in tools.items())
        or not isinstance(env, dict) or len(env) > 16
        or type(timeout) is not int or not 1 <= timeout <= 45
    ):
        raise BridgeError(_INVALID_CONFIG)
    for key, binding in env.items():
        if (
            not _ENV.fullmatch(key) or not isinstance(binding, dict) or binding.keys() != {"auth_ref", "field"}
            or not isinstance(binding["auth_ref"], str) or not ACCOUNT_ID_RE.fullmatch(binding["auth_ref"])
            or not isinstance(binding["field"], str) or binding["field"] not in _FIELDS
        ):
            raise BridgeError(_INVALID_CONFIG)
    return _Server(argv, frozenset(tools), env, timeout)


def _servers(root: Path) -> dict[str, _Server]:
    directory = root / ".creds"
    path = directory / "mcp.servers.json"  # Not an account ID or writable as an account credential.
    try:
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise BridgeError("MCP requires an operator-owned .creds directory with mode 0700, not a symlink.")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
            raise BridgeError("MCP requires a private regular .creds/mcp.servers.json file with mode 0600.")
        config = parse_object(_read_private_file_text(path))
    except FileNotFoundError:
        raise BridgeError("MCP is not configured. Ask the operator to set up .creds/mcp.servers.json.") from None
    except (OSError, ValueError, RecursionError):
        raise BridgeError(_INVALID_CONFIG) from None
    records = config.get("servers")
    if (
        config.keys() != {"servers"} or not isinstance(records, dict) or not 1 <= len(records) <= 32
        or not all(ACCOUNT_ID_RE.fullmatch(key) for key in records)
    ):
        raise BridgeError(_INVALID_CONFIG)
    return {key: _server(record) for key, record in records.items()}


def _arguments(argv: Sequence[str]) -> tuple[str, str, str, dict[str, Any]]:
    if len(argv) == 1 and argv[0] == "servers":
        return "servers", "", "", {}
    if len(argv) not in (3, 5, 7) or argv[0] not in {"list", "call"}:
        raise BridgeError(_USAGE)
    options = dict(zip(argv[1::2], argv[2::2], strict=True))
    if len(options) != len(argv) // 2 or not ACCOUNT_ID_RE.fullmatch(options.get("--server", "")):
        raise BridgeError(_USAGE)
    tool = options.get("--tool", "")
    if "--tool" in options and not _TOOL.fullmatch(tool):
        raise BridgeError(_USAGE)
    if argv[0] == "list" and not options.keys() - {"--server", "--tool"}:
        return "list", options["--server"], tool, {}
    if argv[0] != "call" or options.keys() != {"--server", "--tool", "--arguments"}:
        raise BridgeError(_USAGE)
    raw = options["--arguments"]
    try:
        if len(raw.encode()) > 16_384:
            raise BridgeError("MCP tool arguments exceed 16 KiB.")
        payload = parse_object(raw)
    except (ValueError, RecursionError):
        raise BridgeError("MCP tool arguments must be a valid JSON object.") from None
    return "call", options["--server"], tool, payload


def _checked_size(value: object, env: dict[str, str]) -> int:
    # Check before clipping text or copying a schema into a card. Broker scrubbing
    # is a second layer and is not present for a direct operator invocation.
    data = encode(value)
    for secret in env.values():
        variants = (encode(secret)[1:-1], quote(secret, safe="").encode(), quote_plus(secret).encode(),
                    base64.b64encode(secret.encode()).rstrip(b"="))
        if any(variant in data for variant in variants):
            raise BridgeError("MCP server echoed private credentials. Output withheld.")
    return len(data)


def _list(session: Session, server: str, allowed: frozenset[str], env: dict[str, str]) -> WorkstationResponse:
    items: list[WorkstationItem] = []
    seen: set[str] = set()
    truncated = False
    for tool in session.tools():
        name = tool["name"]
        if name not in allowed:
            continue
        schema = tool.get("inputSchema")
        description = tool.get("description", "")
        if (
            name in seen or not isinstance(schema, dict) or schema.get("type") != "object"
            or not isinstance(description, str)
        ):
            raise BridgeError("Invalid or ambiguous MCP tool schema.")
        seen.add(name)
        size = _checked_size(tool, env)
        extra = {"inputSchema": schema} if size <= 11_000 or len(encode(schema)) <= 11_000 else {}
        truncated |= not extra or len(description) > 600
        items.append(WorkstationItem(name, "mcp", server, "stdio", name, snippet=description[:600], extra=extra))
    return WorkstationResponse(True, "mcp", "list", server, tuple(items), truncated=truncated)


def _call(
    session: Session, server: str, tool: str, arguments: dict[str, Any], env: dict[str, str],
) -> WorkstationResponse:
    reply = session.request("tools/call", {"name": tool, "arguments": arguments})
    if reply.get("isError", False) is not False:
        raise BridgeError("MCP tool reported a failure. Check the inputs and server permissions.")
    content = reply.get("content")
    if not isinstance(content, list) or (
        "structuredContent" in reply and not isinstance(reply["structuredContent"], dict)
    ):
        raise BridgeError("Invalid MCP tool result.")
    texts: list[str] = []
    for part in content:
        if not isinstance(part, dict) or not isinstance(part.get("type"), str):
            raise BridgeError("Invalid MCP content block.")
        if part["type"] == "text":
            if not isinstance(part.get("text"), str):
                raise BridgeError("Invalid MCP text result.")
            texts.append(part["text"])
    extra: dict[str, Any] = {"text": texts}
    if "structuredContent" in reply:
        extra["structuredContent"] = reply["structuredContent"]
    size = _checked_size(extra, env)
    text = "\n".join(texts) or (encode(reply["structuredContent"]).decode() if "structuredContent" in reply else "")
    truncated = len(texts) != len(content) or size > 11_000
    item = WorkstationItem(tool, "mcp", server, "stdio", tool, snippet=text[:600], extra={} if size > 11_000 else extra)
    return WorkstationResponse(True, "mcp", "call", server, (item,), truncated=truncated)


def run_mcp(root: Path, argv: Sequence[str]) -> WorkstationResponse:
    action = "mcp"
    try:
        action, server, tool, payload = _arguments(argv)
        servers = _servers(root)
        if action == "servers":
            items = tuple(WorkstationItem(key, "mcp", key, "stdio", key) for key in servers)
            return WorkstationResponse(True, "mcp", action, "", items)
        selected = servers.get(server)
        if selected is None or (tool and tool not in selected.tools):
            raise BridgeError("MCP server or tool not allowed.")
        try:
            env = selected.environment(root)
        except (ValueError, OSError, RecursionError):
            raise BridgeError("MCP credential is missing or invalid. Check its reference and permissions.") from None
        with connect(selected.argv, env, selected.timeout) as session:
            if action == "list":
                return _list(session, server, frozenset((tool,)) if tool else selected.tools, env)
            return _call(session, server, tool, payload, env)
    except BridgeError as exc:
        message = str(exc)
    except TimeoutError:
        message = "MCP session timed out. Check the server before retrying."
    except OSError:
        message = "MCP server could not start or disconnected. Check its installation."
    except (ValueError, RecursionError):
        message = "MCP server returned invalid JSON."
    return WorkstationResponse(False, "mcp", action, "", error=message)

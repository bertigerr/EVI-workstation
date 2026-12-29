"""One short-lived MCP tools session, with a single deadline and a shared input budget."""
from __future__ import annotations

import contextlib
import json
import math
import os
import select
import signal
import subprocess
import time
from collections.abc import Iterator
from tempfile import TemporaryDirectory
from typing import Any

from workstation import __version__

_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_MAX_BYTES = 262_144


class BridgeError(Exception):
    """Only fixed, public messages are safe to return to the caller."""


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def encode(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _validate(value: object, depth: int) -> None:
    if depth > 64:
        raise ValueError("JSON nesting exceeds 64 levels")
    if isinstance(value, dict):
        for key, child in value.items():
            key.encode()
            _validate(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _validate(child, depth + 1)
    elif isinstance(value, str):
        value.encode()
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Invalid JSON number")


def parse_object(text: str) -> dict[str, Any]:
    obj = json.loads(text, object_pairs_hook=_unique_keys)
    if not isinstance(obj, dict):
        raise ValueError("Expected a JSON object")
    # Reject non-finite numbers, unpaired surrogates and excessively nested values
    # before they reach card serialization or secret checks.
    _validate(obj, 0)
    return obj


class Session:
    def __init__(self, reader: int, writer: int, deadline: float) -> None:
        self.reader = reader
        self.writer = writer
        self.deadline = deadline
        self.pending = bytearray()
        self.remaining = _MAX_BYTES
        self.messages = 128
        self.request_id = 0
        os.set_blocking(writer, False)

    def _timeout(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def _send(self, obj: dict[str, Any]) -> None:
        data = memoryview(encode({"jsonrpc": "2.0", **obj}) + b"\n")
        while data:
            if not select.select([], [self.writer], [], self._timeout())[1]:
                raise TimeoutError
            data = data[os.write(self.writer, data):]

    def _receive(self) -> dict[str, Any]:
        if not self.messages:
            raise BridgeError("MCP message limit exceeded.")
        self.messages -= 1
        while (end := self.pending.find(b"\n")) < 0:
            if not select.select([self.reader], [], [], self._timeout())[0]:
                raise TimeoutError
            block = os.read(self.reader, min(16_384, self.remaining + 1))
            if not block:
                raise BridgeError("MCP server closed its output before replying.")
            self.remaining -= len(block)
            if self.remaining < 0:
                raise BridgeError("MCP output limit exceeded.")
            self.pending.extend(block)
        line = self.pending[:end].decode("utf-8")
        del self.pending[:end + 1]
        message = parse_object(line)
        if message.get("jsonrpc") != "2.0":
            raise BridgeError("Invalid MCP JSON-RPC message.")
        return message

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.request_id += 1
        self._send({"id": self.request_id, "method": method, "params": params})
        while True:
            msg = self._receive()
            if "method" in msg:
                if not isinstance(msg["method"], str) or "error" in msg or "result" in msg:
                    raise BridgeError("Invalid MCP server request.")
                if "id" not in msg:  # Notifications do not complete our request.
                    continue
                if type(msg["id"]) not in (str, int):
                    raise BridgeError("Invalid MCP server request ID.")
                if msg["method"] == "ping":
                    self._send({"id": msg["id"], "result": {}})
                else:
                    self._send({"id": msg["id"], "error": {"code": -32601, "message": "Method not found"}})
                continue
            if type(msg.get("id")) is not int or msg["id"] != self.request_id:
                raise BridgeError("Mismatched MCP response ID.")
            if "error" in msg:
                raise BridgeError("MCP server rejected the request.")
            result = msg.get("result")
            if not isinstance(result, dict):
                raise BridgeError("Invalid MCP response.")
            return result

    def initialize(self) -> None:
        result = self.request("initialize", {
            "protocolVersion": _VERSIONS[0], "capabilities": {},
            "clientInfo": {"name": "evi-workstation", "version": __version__},
        })
        caps = result.get("capabilities")
        if result.get("protocolVersion") not in _VERSIONS:
            raise BridgeError("Unsupported MCP protocol version.")
        if not isinstance(caps, dict) or not isinstance(caps.get("tools"), dict):
            raise BridgeError("MCP server does not advertise tools.")
        self._send({"method": "notifications/initialized"})

    def tools(self) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {}
        seen: set[str] = set()
        for _ in range(16):
            page = self.request("tools/list", params)
            tools = page.get("tools")
            if not isinstance(tools, list):
                raise BridgeError("Invalid MCP tool list.")
            for tool in tools:
                if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                    raise BridgeError("Invalid MCP tool description.")
                yield tool
            cursor = page.get("nextCursor")
            if cursor is None:
                return
            if not isinstance(cursor, str) or not cursor or len(cursor) > 4096 or cursor in seen:
                raise BridgeError("Invalid MCP pagination cursor.")
            seen.add(cursor)
            params = {"cursor": cursor}
        raise BridgeError("MCP tool list exceeds the page limit.")


@contextlib.contextmanager
def connect(argv: list[str], env: dict[str, str], timeout: int) -> Iterator[Session]:
    # Core's guard kills its whole group on cancellation, including SIGKILL.
    # Do not let a server escape that group. Direct CLI runs own a separate group.
    standalone = "WORKBENCH_RUNTIME" not in os.environ
    deadline = time.monotonic() + timeout
    with TemporaryDirectory() as home, subprocess.Popen(
        argv, cwd=home, env={"HOME": home, "PATH": os.defpath, **env},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=standalone, bufsize=0,
    ) as proc:
        try:
            if proc.stdin is None or proc.stdout is None:
                raise BridgeError("MCP pipes unavailable.")
            session = Session(proc.stdout.fileno(), proc.stdin.fileno(), deadline)
            session.initialize()
            yield session
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=0.2)
            if standalone:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
            proc.wait()

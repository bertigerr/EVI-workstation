"""Stdlib-only HTTPS/JSON transport with self-hosted CA bundle and auth support."""
from __future__ import annotations

import base64
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Protocol

from workstation import __version__
from workstation.config import AccountConfig, Credential


class TransportError(RuntimeError):
    """Raised on HTTP/network/JSON errors without leaking credentials."""


class JsonTransport(Protocol):
    def request_json(
        self,
        account: AccountConfig,
        cred: Credential,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        allow_read_post: bool = False,
        required_mode: str = "read_write",
    ) -> Any: ...


def build_auth_headers(cred: Credential) -> dict[str, str]:
    if cred.type == "none":
        return {}
    if cred.type == "bearer":
        return {"Authorization": f"Bearer {cred.token}"}
    if cred.type == "basic":
        raw = f"{cred.username}:{cred.password}".encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
    if cred.type == "rocketchat":
        return {"X-Auth-Token": cred.token, "X-User-Id": cred.user_id}
    if cred.type == "header":
        if not cred.header:
            raise TransportError("Custom header credential missing 'header' name")
        return {cred.header: cred.token}
    raise TransportError(f"Unsupported credential type: {cred.type!r}")


def build_url(account: AccountConfig, path: str, params: dict[str, str] | None = None) -> str:
    parsed = urllib.parse.urlsplit(account.base_url)
    if parsed.scheme not in {"https", "http"}:
        raise TransportError(f"Account {account.id!r} base_url must use https:// (got {parsed.scheme!r})")
    if parsed.scheme == "http" and not account.allow_insecure_http:
        raise TransportError(
            f"Account {account.id!r} uses insecure http://; set allow_insecure_http = true only for trusted local tests"
        )
    full = f"{account.base_url.rstrip('/')}/{path.lstrip('/')}"
    if params:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v != ""})
        if query:
            sep = "&" if "?" in full else "?"
            full = f"{full}{sep}{query}"
    return full


def build_ssl_context(account: AccountConfig) -> ssl.SSLContext | None:
    if not account.base_url.startswith("https://"):
        return None
    if account.ca_bundle:
        return ssl.create_default_context(cafile=account.ca_bundle)
    return ssl.create_default_context()


class UrllibTransport:
    """Default Python stdlib HTTPS+JSON transport."""

    def request_json(
        self,
        account: AccountConfig,
        cred: Credential,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        allow_read_post: bool = False,
        required_mode: str = "read_write",
    ) -> Any:
        upper = method.upper()
        if upper not in {"GET", "HEAD"} and not (upper == "POST" and allow_read_post):
            account.require_mode(required_mode)
        url = build_url(account, path, params)
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": f"evi-workstation/{__version__}",
            **build_auth_headers(cred),
        }
        if extra_headers:
            headers.update(extra_headers)
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=upper)  # noqa: S310
        ctx = build_ssl_context(account)
        try:
            with urllib.request.urlopen(req, timeout=account.timeout_sec, context=ctx) as resp:  # noqa: S310
                raw = resp.read(account.max_response_bytes + 1)
        except urllib.error.HTTPError as exc:
            detail = exc.read(512).decode("utf-8", errors="replace").strip()
            raise TransportError(f"HTTP {exc.code} from {account.id}: {detail[:200]}") from None
        except urllib.error.URLError as exc:
            raise TransportError(f"Network error talking to {account.id}: {exc.reason}") from None

        if len(raw) > account.max_response_bytes:
            raise TransportError(
                f"Response from {account.id} exceeded max_response_bytes ({account.max_response_bytes})"
            )
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise TransportError(f"Invalid JSON from {account.id}: {exc.msg}") from None

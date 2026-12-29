"""Stdlib-only HTTPS/JSON transport with self-hosted CA bundle and auth support."""
from __future__ import annotations

import base64
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPException
from typing import Any, Protocol

from workstation import __version__
from workstation.config import AccountConfig, Credential

_PATH_SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_SAFE_REPO_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_DIGITS_RE = re.compile(r"^[0-9]{1,20}$")


def safe_path_segment(value: str, label: str) -> str:
    """Validate and URL-encode a single API path segment, blocking traversal and query/fragment injection."""
    clean = value.strip()
    if (
        not clean
        or clean in {".", ".."}
        or "/" in clean
        or "\\" in clean
        or "?" in clean
        or "#" in clean
        or "%" in clean
        or any(ord(ch) < 32 or ch.isspace() for ch in clean)
        or not _PATH_SEG_RE.fullmatch(clean)
    ):
        raise ValueError(f"Invalid {label}: {value!r}")
    return urllib.parse.quote(clean, safe="")


def safe_repo_slug(value: str, label: str = "repository") -> str:
    """Validate an `<owner>/<repo>` slug and return a safely quoted path fragment."""
    owner, sep, repo = value.strip().partition("/")
    if not sep or "/" in repo or not _SAFE_REPO_PART_RE.fullmatch(owner) or not _SAFE_REPO_PART_RE.fullmatch(repo):
        raise ValueError(f"Invalid {label} (expected owner/repo): {value!r}")
    return f"{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"


def safe_numeric_id(value: str, label: str) -> str:
    clean = value.strip()
    if not _DIGITS_RE.fullmatch(clean):
        raise ValueError(f"Invalid numeric {label}: {value!r}")
    return clean


def redact_credential_text(text: str, cred: Credential) -> str:
    out = text
    basic = build_auth_headers(cred)["Authorization"].removeprefix("Basic ") if cred.type == "basic" else ""
    for secret in (basic, cred.token, cred.password):
        if secret:
            out = out.replace(secret, "***REDACTED***")
            out = out.replace(urllib.parse.quote(secret, safe=""), "***REDACTED***")
    return out


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so custom headers (PRIVATE-TOKEN, X-Auth-Token, Authorization) never leak."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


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
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ctx) if ctx is not None else urllib.request.HTTPHandler(),
            _NoRedirectHandler(),
        )
        try:
            with opener.open(req, timeout=account.timeout_sec) as resp:  # noqa: S310
                raw = resp.read(account.max_response_bytes + 1)
        except urllib.error.HTTPError as exc:
            with exc:
                if 300 <= exc.code < 400:
                    raise TransportError(
                        f"HTTP redirect ({exc.code}) blocked for {account.id} to prevent credential leakage"
                    ) from None
                status = f"HTTP {exc.code} from {account.id}"
                try:
                    detail_bytes = exc.read(513)
                except (HTTPException, OSError):
                    raise TransportError(status) from None
                # A cut-off credential cannot be reliably redacted.
                if len(detail_bytes) > 512:
                    raise TransportError(status) from None
                detail = redact_credential_text(detail_bytes.decode("utf-8", errors="replace"), cred).strip()
                raise TransportError(f"{status}: {detail[:200]}") from None
        except urllib.error.URLError as exc:
            reason = redact_credential_text(str(exc.reason), cred)
            raise TransportError(f"Network error talking to {account.id}: {reason}") from None
        except (HTTPException, OSError) as exc:
            # Protocol errors may include a malformed status line or a credential-bearing URL.
            raise TransportError(f"Network error talking to {account.id}: {type(exc).__name__}") from None
        except ValueError:
            raise TransportError(f"Invalid HTTP request or response for {account.id}") from None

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
        except (ValueError, RecursionError):
            raise TransportError(f"Invalid JSON from {account.id}") from None

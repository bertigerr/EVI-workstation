from __future__ import annotations

from email.message import Message
from http.client import BadStatusLine, IncompleteRead
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from workstation.config import AccountConfig, Credential
from workstation.http import TransportError, UrllibTransport

_ACCOUNT = AccountConfig("work", "tracker", "jira_dc", "http://site.test", "work", allow_insecure_http=True)


@pytest.mark.parametrize("body", [b'"\xff"', b"<html>not JSON</html>"])
def test_invalid_json_is_a_transport_failure(body: bytes) -> None:
    with patch("urllib.request.build_opener") as opener:
        opener.return_value.open.return_value = BytesIO(body)
        with pytest.raises(TransportError, match="Invalid JSON from work"):
            UrllibTransport().request_json(_ACCOUNT, Credential("none"), "GET", "/")


def test_decoder_recursion_failure_stays_within_the_account() -> None:
    with patch("urllib.request.build_opener") as opener, patch("json.loads", side_effect=RecursionError):
        opener.return_value.open.return_value = BytesIO(b"[]")
        with pytest.raises(TransportError, match="Invalid JSON from work"):
            UrllibTransport().request_json(_ACCOUNT, Credential("none"), "GET", "/")


@pytest.mark.parametrize("error", [BadStatusLine("private body"), IncompleteRead(b"private body"), TimeoutError()])
def test_protocol_failures_do_not_expose_raw_details(error: Exception) -> None:
    with patch("urllib.request.build_opener") as opener:
        opener.return_value.open.side_effect = error
        with pytest.raises(TransportError, match="Network error talking to work") as exc:
            UrllibTransport().request_json(_ACCOUNT, Credential("none"), "GET", "/")
        assert "private body" not in str(exc.value)


def test_http_error_closes_response_and_redacts_basic_auth() -> None:
    cred = Credential("basic", username="user", password="abc")
    body = BytesIO(b"Rejected Basic dXNlcjphYmM= and abc")
    with patch("urllib.request.build_opener") as opener:
        opener.return_value.open.side_effect = HTTPError(_ACCOUNT.base_url, 401, "Denied", Message(), body)
        with pytest.raises(TransportError, match="HTTP 401 from work: Rejected") as exc:
            UrllibTransport().request_json(_ACCOUNT, cred, "GET", "/")
    assert body.closed
    assert "dXNlcjphYmM=" not in str(exc.value) and "abc" not in str(exc.value)


def test_broken_error_body_preserves_http_status() -> None:
    class BrokenBody(BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            raise IncompleteRead(b"truncated")

    body = BrokenBody()
    with patch("urllib.request.build_opener") as opener:
        opener.return_value.open.side_effect = HTTPError(_ACCOUNT.base_url, 503, "Unavailable", Message(), body)
        with pytest.raises(TransportError, match="HTTP 503 from work"):
            UrllibTransport().request_json(_ACCOUNT, Credential("none"), "GET", "/")
    assert body.closed

from __future__ import annotations

import json
from typing import Any

import pytest

from workstation.config import AccountConfig, Credential
from workstation.http import TransportError
from workstation.providers.tracker import run_tracker
from workstation.providers.wiki import run_wiki
from workstation.schema import WorkstationItem, WorkstationResponse


class ReadOnlyTransport:
    def __init__(self, path: str, data: object) -> None:
        self.path = path
        self.data = data
        self.params: dict[str, str] = {}

    def request_json(
        self, account: AccountConfig, cred: Credential, method: str, path: str, *,
        params: dict[str, str] | None = None, **kwargs: Any,
    ) -> Any:
        assert method == "GET" and path == self.path and not kwargs
        self.params = params or {}
        return self.data


def _wire(item: WorkstationItem, action: str) -> dict[str, Any]:
    response = WorkstationResponse(
        ok=True, domain=item.domain, action=action, account=item.account, items=(item,),
        meta={"accounts_queried": [item.account], "accounts_succeeded": [item.account]},
    )
    raw = response.to_json()
    assert len(raw.encode()) <= 15_500
    payload = json.loads(raw)
    assert payload["schema"] == "evi.workstation.v1" and not payload["truncated"]
    extra: dict[str, Any] = payload["items"][0]["extra"]
    return extra


@pytest.mark.parametrize(("provider", "base", "prefix", "context"), [
    ("confluence_cloud", "https://site.test", "/wiki/rest/api", "/wiki"),
    ("confluence_cloud", "https://site.test/wiki", "/rest/api", "/wiki"),
    ("confluence_dc", "https://site.test/docs", "/rest/api", "/docs"),
])
def test_confluence_rich_get_and_attachment_paging(provider: str, base: str, prefix: str, context: str) -> None:
    acc = AccountConfig("docs", "wiki", provider, base, "docs", max_snippet_chars=12)
    markup = (
        '<h1>Design &amp; notes</h1><table><tr><th>One</th><th>Two</th></tr>'
        '<tr><td><p>A</p></td><td>B</td></tr></table>'
        '<ac:structured-macro ac:name="plantuml"><ac:plain-text-body>'
        '<![CDATA[@startuml\n  A -> B: x < y && y > 0\n@enduml]]></ac:plain-text-body></ac:structured-macro>'
        '<p><a href="/pages/42">Source</a> <ri:attachment ri:filename="notes.txt"/></p>'
    )
    attachments = {
        "results": [{
            "id": "att2", "title": "a b.txt", "extensions": {"fileSize": 90, "mediaType": "text/plain"},
            "_links": {"download": f"{context}/download/attachments/42/a b.txt?signature=discard"},
        }],
        "_links": {"next": "https://untrusted.test/path"},
    }
    tx = ReadOnlyTransport(f"{prefix}/content/42", {
        "id": "42", "title": "Design", "version": {"number": 5}, "_links": {"webui": "/pages/42"},
        "body": {"storage": {"value": markup}}, "children": {"attachment": attachments},
    })
    item, = run_wiki(acc, Credential("none"), tx, "get", item_id="42")
    assert "children.attachment" in tx.params["expand"]
    assert len(item.snippet) <= 12
    extra = _wire(item, "get")
    assert extra["version"] == 5 and extra["next_offset"] is None
    assert "# Design & notes\n| One | Two |\n| A | B |" in extra["body"]
    assert "```plantuml\n@startuml\n  A -> B: x < y && y > 0\n@enduml\n```" in extra["body"]
    assert f"Source (https://site.test{context}/pages/42) [notes.txt]" in extra["body"]
    assert f"[notes.txt] (https://site.test{context}/download/attachments/42/notes.txt)" in extra["body"]
    assert extra["attachments"] == [{
        "id": "att2", "title": "a b.txt", "url": f"https://site.test{context}/download/attachments/42/a%20b.txt",
        "size_bytes": 90, "media_type": "text/plain",
    }]
    assert extra["attachments_next_offset"] == 1
    tx = ReadOnlyTransport(f"{prefix}/content/42/child/attachment", {
        "results": [{"title": "notes.txt", "_links": {"download": "https://untrusted.test/file"}}],
    })
    item, = run_wiki(acc, Credential("none"), tx, "attachments", item_id="42", offset=1, limit=7)
    assert tx.params == {"start": "1", "limit": "7"}
    page = _wire(item, "attachments")
    assert page["next_offset"] is None
    assert page["attachments"][0]["url"] == f"https://site.test{context}/download/attachments/42/notes.txt"


@pytest.mark.parametrize("action", ["body", "storage"])
def test_confluence_large_page_roundtrip(action: str) -> None:
    acc = AccountConfig("wiki", "wiki", "confluence_dc", "https://site.test", "wiki", max_snippet_chars=10_000)
    text = 'λ漢字\\"test' * 3000
    storage = f"<p>{text}</p>"
    tx = ReadOnlyTransport("/rest/api/content/12", {"id": "12", "body": {"storage": {"value": storage}}})
    parts = []
    offset = 0
    while True:
        item, = run_wiki(acc, Credential("none"), tx, action, item_id="12", offset=offset)
        page = _wire(item, action)
        assert page["offset"] == offset
        parts.append(page["body"])
        offset += len(page["body"])
        if page["next_offset"] is None:
            break
        assert page["body"] and page["next_offset"] == offset
    assert "".join(parts) == (storage if action == "storage" else text)
    with pytest.raises(ValueError, match="offset"):
        run_wiki(acc, Credential("none"), tx, action, item_id="12", offset=offset + 1)


@pytest.mark.parametrize(("provider", "version"), [("jira_cloud", 3), ("jira_dc", 2)])
def test_jira_issue_details_and_paging(provider: str, version: int) -> None:
    acc = AccountConfig("work", "tracker", provider, "https://site.test/jira", "work", max_snippet_chars=5)
    path = f"/rest/api/{version}/issue/ENG-7"
    adf = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "mention", "attrs": {"text": "@Team"}}, {"type": "hardBreak"}, {"type": "text", "text": "Review"},
    ]}]}
    comment = {
        "id": "35", "body": adf if version == 3 else "@Team\nReview", "author": {"displayName": "Owner"},
    }
    issue = {
        "key": "ENG-7", "names": {"customfield_10": "Points"},
        "fields": {
            "summary": "Read issue", "description": "Long description", "comment": {"comments": [comment], "total": 8},
            "issuelinks": [
                {"type": {"inward": "is blocked by"}, "inwardIssue": {"key": "A-1", "fields": {"summary": "First"}}},
                {"type": {"outward": "blocks"}, "outwardIssue": {"key": "A-3"}},
            ],
            "customfield_15": None, "customfield_12": adf, "customfield_10": 0, "customfield_11": False,
        },
    }
    tx = ReadOnlyTransport(path, issue)
    item, = run_tracker(acc, Credential("none"), tx, "get", item_id="ENG-7", limit=1)
    assert tx.params["expand"] == "names" and "*all" in tx.params["fields"]
    extra = _wire(item, "get")
    assert extra["comments"][0]["body"] == "@Team\nReview" and extra["comments_next_offset"] == 1
    assert extra["links"][0]["relation"] == "is blocked by" and extra["links_next_offset"] == 1
    assert extra["fields"] == [{"name": "Points", "id": "customfield_10", "value": 0}]
    assert extra["fields_next_offset"] == 1
    item, = run_tracker(acc, Credential("none"), tx, "links", item_id="ENG-7", offset=1)
    assert tx.params == {"fields": "issuelinks"}
    link, = _wire(item, "links")["links"]
    assert link["direction"] == "outward" and link["relation"] == "blocks"
    assert link["url"] == "https://site.test/jira/browse/A-3"
    item, = run_tracker(acc, Credential("none"), tx, "fields", item_id="ENG-7", offset=1)
    page = _wire(item, "fields")
    assert page["next_offset"] is None
    assert [field["value"] for field in page["fields"]] == [False, "@Team\nReview"]
    tx = ReadOnlyTransport(path + "/comment", {"comments": [comment], "total": 8})
    item, = run_tracker(acc, Credential("none"), tx, "comments", item_id="ENG-7", offset=3, limit=2)
    assert tx.params == {"startAt": "3", "maxResults": "2"}
    page = _wire(item, "comments")
    assert page["comments"][0]["author"] == "Owner" and page["next_offset"] == 4


@pytest.mark.parametrize("action", ["fields", "comments"])
def test_long_jira_records_can_be_read_by_id(action: str) -> None:
    acc = AccountConfig("work", "tracker", "jira_cloud", "https://site.test", "work")
    path = "/rest/api/3/issue/A-3"
    value = '漢"\n' * 5000
    if action == "fields":
        tx = ReadOnlyTransport(path, {"key": "A-3", "fields": {"customfield_1": value, "customfield_2": value}})
        single = tx
    else:
        comment = {"id": "2", "body": value}
        tx = ReadOnlyTransport(path + "/comment", {"comments": [comment, {"id": "3", "body": value}], "total": 2})
        single = ReadOnlyTransport(path + "/comment/2", comment)
    item, = run_tracker(acc, Credential("none"), tx, action, item_id="A-3")
    page = _wire(item, action)
    assert page["next_offset"] == 1 and page[action][0]["truncated"]
    offset = 0
    chunks = []
    while True:
        item, = run_tracker(
            acc, Credential("none"), single, action, item_id="A-3", query=page[action][0]["id"], offset=offset,
        )
        detail = _wire(item, action)
        chunks.append(detail["body"])
        if detail["next_offset"] is None:
            break
        assert detail["next_offset"] > offset
        offset = detail["next_offset"]
    assert "".join(chunks) == value
    with pytest.raises(ValueError, match="Jira"):
        run_tracker(acc, Credential("none"), single, action, item_id="A-3", query="../private")


@pytest.mark.parametrize("data", [
    None, {"errorMessages": ["private detail"]}, {"comments": [None]}, {"comments": [], "total": "7"},
    {"comments": [], "total": 9}, {"comments": [{"id": "1"}], "startAt": 0},
    {"comments": [{"id": "1", "author": ["bad"]}]},
])
def test_jira_rejects_broken_comment_pages(data: object) -> None:
    acc = AccountConfig("work", "tracker", "jira_dc", "https://site.test", "work")
    tx = ReadOnlyTransport("/rest/api/2/issue/A-3/comment", data)
    with pytest.raises(TransportError) as error:
        run_tracker(acc, Credential("none"), tx, "comments", item_id="A-3", offset=4)
    assert "private detail" not in str(error.value)


@pytest.mark.parametrize("data", [
    [], {"message": "denied"}, {"results": [None, {"title": "second"}]},
    {"results": [], "_links": {"next": "/more"}}, {"results": [], "totalSize": True},
    {"results": [{"title": "first"}], "start": 0}, {"results": [{"extensions": "bad"}]},
])
def test_confluence_rejects_broken_attachment_pages(data: object) -> None:
    acc = AccountConfig("docs", "wiki", "confluence_dc", "https://site.test", "docs")
    tx = ReadOnlyTransport("/rest/api/content/42/child/attachment", data)
    with pytest.raises(TransportError):
        run_wiki(acc, Credential("none"), tx, "attachments", item_id="42", offset=1)


def test_total_only_previews_offer_the_first_page() -> None:
    jira = AccountConfig("work", "tracker", "jira_dc", "https://site.test", "work")
    tx = ReadOnlyTransport("/rest/api/2/issue/A-3", {"key": "A-3", "fields": {"comment": {"total": 2}}})
    issue, = run_tracker(jira, Credential("none"), tx, "get", item_id="A-3")
    assert _wire(issue, "get")["comments_next_offset"] == 0

    wiki = AccountConfig("docs", "wiki", "confluence_dc", "https://site.test", "docs")
    tx = ReadOnlyTransport("/rest/api/content/42", {
        "id": "42", "body": {"storage": {"value": "Text"}}, "children": {"attachment": {"totalSize": 2}},
    })
    page, = run_wiki(wiki, Credential("none"), tx, "get", item_id="42")
    assert _wire(page, "get")["attachments_next_offset"] == 0


def test_partial_previews_allow_reading_from_the_beginning() -> None:
    jira = AccountConfig("work", "tracker", "jira_dc", "https://site.test", "work")
    tx = ReadOnlyTransport("/rest/api/2/issue/A-3", {
        "key": "A-3", "fields": {"comment": {"startAt": 5, "total": 6, "comments": [{"id": "6", "body": "last"}]}},
    })
    item, = run_tracker(jira, Credential("none"), tx, "get", item_id="A-3")
    extra = _wire(item, "get")
    assert extra["comments"][0]["body"] == "last" and extra["comments_next_offset"] == 0

    wiki = AccountConfig("docs", "wiki", "confluence_dc", "https://site.test", "docs")
    tx = ReadOnlyTransport("/rest/api/content/42", {
        "id": "42", "body": {"storage": {"value": "Text"}},
        "children": {"attachment": {"results": [], "totalSize": 3}},
    })
    item, = run_wiki(wiki, Credential("none"), tx, "get", item_id="42")
    assert _wire(item, "get")["attachments_next_offset"] == 0

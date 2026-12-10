"""To-do listing reads saved.list without changing any Slack state."""

from unittest.mock import AsyncMock, patch

import pytest

import slack_mcp_server as sms


def _saved_item(item_id, ts, todo_state="to_do", date_created=1000):
    return {
        "item_id": item_id,
        "item_type": "message",
        "date_created": date_created,
        "date_due": date_created + 1200,
        "date_completed": 0,
        "is_archived": False,
        "ts": ts,
        "state": "in_progress" if todo_state == "to_do" else "completed",
        "todo_state": todo_state,
    }


@pytest.mark.asyncio
async def test_todos_enrich_channel_and_thread_reply_items(monkeypatch):
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "")
    calls = []

    async def request(url, method="POST", payload=None):
        calls.append((url.rsplit("/", 1)[-1], method, payload))
        if url.endswith("/saved.list"):
            return {
                "ok": True,
                "saved_items": [
                    _saved_item("C1", "10.0001", date_created=2000),
                    _saved_item("D1", "20.0002", date_created=1000),
                    _saved_item("C2", "30.0003", todo_state="completed"),
                ],
                "counts": {
                    "todo_count": 2,
                    "uncompleted_count": 2,
                    "uncompleted_overdue_count": 2,
                },
            }
        if url.endswith("/auth.test"):
            return {"ok": True, "url": "https://example.slack.com", "team_id": "T1"}
        if url.endswith("/conversations.info"):
            if payload["channel"] == "C1":
                return {"ok": True, "channel": {"id": "C1", "name": "general"}}
            return {"ok": True, "channel": {"id": "D1", "is_im": True, "user": "U1"}}
        if url.endswith("/conversations.history"):
            # The DM item is a thread reply: history misses it.
            if payload["channel"] == "D1":
                return {"ok": True, "messages": []}
            return {
                "ok": True,
                "messages": [{"ts": "10.0001", "text": "Channel message", "user": "U2"}],
            }
        if url.endswith("/conversations.replies"):
            return {
                "ok": True,
                "messages": [{"ts": "20.0002", "text": "Thread reply", "user": "U1"}],
            }
        raise AssertionError(f"Unexpected Slack request: {url}")

    with patch.object(sms, "make_request", side_effect=request):
        with patch.object(sms, "get_user_handle", new_callable=AsyncMock, return_value="alice"):
            result = await sms.get_todos()

    assert result["open_count"] == 2
    assert result["overdue_count"] == 2
    assert result["truncated"] is False
    # Completed items are counted but not returned by default.
    assert result["completed_available"] == 1
    assert len(result["todos"]) == 2

    first, second = result["todos"]
    # Sorted oldest-first by date_created.
    assert second["where"] == "#general"
    assert second["text"] == "Channel message"
    assert second["user"] == "alice"
    assert second["permalink"] == "https://example.slack.com/archives/C1/p100001"
    assert first["where"] == "DM: alice"
    assert first["text"] == "Thread reply"  # resolved via conversations.replies
    assert first["permalink"] == "https://example.slack.com/archives/D1/p200002"
    # No filter requested: the listing asked only for the default page shape.
    assert calls[0][2] == {"limit": 50}
    assert [method for _, method, _ in calls] == [
        "POST",  # saved.list
        "POST",  # auth.test
        "GET",   # conversations.info (DM item)
        "GET",   # conversations.history (DM item, misses)
        "GET",   # conversations.replies (DM item, hits)
        "GET",   # conversations.info (channel item)
        "GET",   # conversations.history (channel item)
    ]


@pytest.mark.asyncio
async def test_todos_include_completed_requests_the_completed_filter(monkeypatch):
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "")
    payloads = []

    async def request(url, method="POST", payload=None):
        if url.endswith("/saved.list"):
            payloads.append(payload)
            return {
                "ok": True,
                "saved_items": [
                    _saved_item("C1", "10.0001"),
                    _saved_item("C2", "30.0003", todo_state="completed"),
                ],
                "counts": {"todo_count": 1, "uncompleted_count": 1},
            }
        if url.endswith("/auth.test"):
            return {"ok": True, "url": "https://example.slack.com"}
        if url.endswith("/conversations.info"):
            return {"ok": True, "channel": {"id": payload["channel"], "name": "general"}}
        return {"ok": True, "messages": [{"ts": "10.0001", "text": "a", "user": "U1"}]}

    with patch.object(sms, "make_request", side_effect=request):
        with patch.object(sms, "get_user_handle", new_callable=AsyncMock, return_value="alice"):
            result = await sms.get_todos(include_completed=True)

    assert payloads[0].get("filter") == "todo_with_completed"
    states = [todo["state"] for todo in result["todos"]]
    assert states == ["to_do", "completed"]
    assert "completed_available" not in result


@pytest.mark.asyncio
async def test_todos_page_until_the_list_is_complete(monkeypatch):
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "")
    pages = [
        {
            "ok": True,
            "saved_items": [_saved_item("C1", "10.0001")],
            "counts": {"todo_count": 2, "uncompleted_count": 2},
            "response_metadata": {"next_cursor": "page2"},
        },
        {
            "ok": True,
            "saved_items": [_saved_item("C2", "20.0002", date_created=2000)],
            "counts": {"todo_count": 2, "uncompleted_count": 2},
        },
    ]

    async def request(url, method="POST", payload=None):
        if url.endswith("/saved.list"):
            return pages.pop(0)
        if url.endswith("/auth.test"):
            return {"ok": True, "url": "https://example.slack.com"}
        if url.endswith("/conversations.info"):
            return {"ok": True, "channel": {"id": payload["channel"], "name": "general"}}
        return {"ok": True, "messages": [{"ts": "10.0001", "text": "a", "user": "U1"}]}

    with patch.object(sms, "make_request", side_effect=request):
        with patch.object(sms, "get_user_handle", new_callable=AsyncMock, return_value="alice"):
            result = await sms.get_todos()

    assert len(result["todos"]) == 2
    assert result["todos"][0]["channel_id"] == "C1"  # older item first


@pytest.mark.asyncio
async def test_todos_include_completed_pages_to_exhaustion(monkeypatch):
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "")
    pages = [
        {
            "ok": True,
            "saved_items": [
                _saved_item("C1", "10.0001"),
                _saved_item("C2", "20.0002", todo_state="completed"),
            ],
            "counts": {"todo_count": 1, "uncompleted_count": 1, "total_count": 3},
            "response_metadata": {"next_cursor": "page2"},
        },
        {
            "ok": True,
            "saved_items": [_saved_item("C3", "30.0003", todo_state="completed")],
            "counts": {"todo_count": 1, "uncompleted_count": 1, "total_count": 3},
        },
    ]
    listing_calls = 0

    async def request(url, method="POST", payload=None):
        nonlocal listing_calls
        if url.endswith("/saved.list"):
            listing_calls += 1
            return pages.pop(0)
        if url.endswith("/auth.test"):
            return {"ok": True, "url": "https://example.slack.com"}
        if url.endswith("/conversations.info"):
            return {"ok": True, "channel": {"id": payload["channel"], "name": "general"}}
        return {"ok": True, "messages": [{"ts": "10.0001", "text": "a", "user": "U1"}]}

    with patch.object(sms, "make_request", side_effect=request):
        with patch.object(sms, "get_user_handle", new_callable=AsyncMock, return_value="alice"):
            result = await sms.get_todos(include_completed=True)

    # Both pages fetched: 1 open + 2 completed, not just the first page's riders.
    assert listing_calls == 2
    assert [todo["state"] for todo in result["todos"]] == ["to_do", "completed", "completed"]
    # The list ran to exhaustion: no cap, no continuation cursor offered.
    assert "incomplete" not in result
    assert "next_cursor" not in result


@pytest.mark.asyncio
async def test_todos_open_mode_stops_at_target_even_with_more_pages(monkeypatch):
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "")
    listing_calls = 0

    async def request(url, method="POST", payload=None):
        nonlocal listing_calls
        if url.endswith("/saved.list"):
            listing_calls += 1
            return {
                "ok": True,
                "saved_items": [_saved_item("C1", "10.0001"), _saved_item("C2", "20.0002")],
                "counts": {"todo_count": 2, "uncompleted_count": 2, "total_count": 50},
                # Cursor still set: open-only mode must not chase the remaining
                # completed items.
                "response_metadata": {"next_cursor": "more"},
            }
        if url.endswith("/auth.test"):
            return {"ok": True, "url": "https://example.slack.com"}
        if url.endswith("/conversations.info"):
            return {"ok": True, "channel": {"id": payload["channel"], "name": "general"}}
        return {"ok": True, "messages": [{"ts": "10.0001", "text": "a", "user": "U1"}]}

    with patch.object(sms, "make_request", side_effect=request):
        with patch.object(sms, "get_user_handle", new_callable=AsyncMock, return_value="alice"):
            result = await sms.get_todos()

    assert listing_calls == 1
    assert len(result["todos"]) == 2


@pytest.mark.asyncio
async def test_todos_surface_slack_rejection(monkeypatch):
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "")
    with patch.object(sms, "make_request", new_callable=AsyncMock) as request:
        request.return_value = {"ok": False, "error": "invalid_arguments"}
        result = await sms.get_todos()

    assert "error" in result
    assert "invalid_arguments" in result["error"]


@pytest.mark.asyncio
async def test_todos_report_incomplete_with_cursor_at_the_page_cap(monkeypatch):
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "")
    listing_calls = 0

    async def request(url, method="POST", payload=None):
        nonlocal listing_calls
        if url.endswith("/saved.list"):
            listing_calls += 1
            return {
                "ok": True,
                "saved_items": [_saved_item("C1", "10.0001")],
                # Far more items than the 20-page cap can fetch.
                "counts": {"todo_count": 1000, "uncompleted_count": 1000, "total_count": 1000},
                "response_metadata": {"next_cursor": "more"},
            }
        if url.endswith("/auth.test"):
            return {"ok": True, "url": "https://example.slack.com"}
        if url.endswith("/conversations.info"):
            return {"ok": True, "channel": {"id": payload["channel"], "name": "general"}}
        return {"ok": True, "messages": [{"ts": "10.0001", "text": "a", "user": "U1"}]}

    with patch.object(sms, "make_request", side_effect=request):
        with patch.object(sms, "get_user_handle", new_callable=AsyncMock, return_value="alice"):
            result = await sms.get_todos(limit=5, include_completed=True)

    # The cap stops paging rather than looping forever...
    assert listing_calls == 20
    # ...and says so instead of presenting a partial list as exhaustive.
    assert result["incomplete"] is True
    assert result["next_cursor"] == "more"
    # Truncated stays about open to-dos vs limit; incomplete is independent.
    assert result["truncated"] is True
    assert len(result["todos"]) == 5


@pytest.mark.asyncio
async def test_todos_resume_from_a_continuation_cursor(monkeypatch):
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "")
    pages = {
        "cont": {
            "ok": True,
            "saved_items": [_saved_item("C2", "20.0002")],
            "counts": {"todo_count": 1, "uncompleted_count": 1, "total_count": 3},
            "response_metadata": {"next_cursor": "last"},
        },
        "last": {
            "ok": True,
            "saved_items": [_saved_item("C3", "30.0003", todo_state="completed")],
            "counts": {"todo_count": 1, "uncompleted_count": 1, "total_count": 3},
        },
    }
    listing_payloads = []

    async def request(url, method="POST", payload=None):
        if url.endswith("/saved.list"):
            listing_payloads.append(dict(payload))
            return pages[payload["cursor"]]
        if url.endswith("/auth.test"):
            return {"ok": True, "url": "https://example.slack.com"}
        if url.endswith("/conversations.info"):
            return {"ok": True, "channel": {"id": payload["channel"], "name": "general"}}
        return {"ok": True, "messages": [{"ts": "20.0002", "text": "a", "user": "U1"}]}

    with patch.object(sms, "make_request", side_effect=request):
        with patch.object(sms, "get_user_handle", new_callable=AsyncMock, return_value="alice"):
            result = await sms.get_todos(include_completed=True, cursor="cont")

    # Listing resumes after the items the earlier call already returned.
    assert listing_payloads[0].get("cursor") == "cont"
    assert listing_payloads[0].get("filter") == "todo_with_completed"
    assert listing_payloads[1].get("cursor") == "last"
    assert [todo["state"] for todo in result["todos"]] == ["to_do", "completed"]
    # The resumed portion ran to exhaustion: no cap, no continuation needed.
    assert "incomplete" not in result
    assert "next_cursor" not in result


@pytest.mark.asyncio
async def test_todos_reject_out_of_range_limit(monkeypatch):
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "")
    with patch.object(sms, "make_request", new_callable=AsyncMock) as request:
        result = await sms.get_todos(limit=100)

    assert "error" in result
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_token_does_not_claim_user_todo_state(monkeypatch):
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "xoxb-test")
    with patch.object(sms, "make_request", new_callable=AsyncMock) as request:
        result = await sms.get_todos()

    assert "error" in result
    request.assert_not_awaited()

"""Persisted user caches are tagged with the Slack workspace and never served to another one.

A data dir or volume shared by servers for different workspaces must not hand
one workspace's user directory to another (PR #90 review finding).
"""

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import slack_mcp_server as sms

TEAM_A = {"team_id": "TAAAA", "enterprise_id": ""}
TEAM_B = {"team_id": "TBBBB", "enterprise_id": ""}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(sms, "USER_CACHE_FILE", tmp_path / "u.json")
    monkeypatch.setattr(sms, "REVERSE_USER_CACHE_FILE", tmp_path / "r.json")
    monkeypatch.setattr(sms, "_user_cache", {})
    monkeypatch.setattr(sms, "_user_cache_loaded", False)
    monkeypatch.setattr(sms, "_workspace_identity", None)
    monkeypatch.setattr(sms, "_workspace_identity_lock", asyncio.Lock())
    monkeypatch.setattr(sms, "_workspace_identity_failed_at", None)
    monkeypatch.setattr(sms, "_reverse_user_memory_cache", [])
    monkeypatch.setattr(sms, "_reverse_user_memory_cache_time", None)
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "xoxb-test")


def fake_slack(calls, auth=None, users=("U1",)):
    """make_request stand-in: auth.test answers `auth`; users.list returns one page of `users`."""
    async def fake_request(url, method="POST", payload=None):
        method_name = url.rsplit("/", 1)[-1]
        calls.append(method_name)
        if method_name == "auth.test":
            if auth is None:
                return None
            return {"ok": True, "team_id": auth["team_id"],
                    **({"enterprise_id": auth["enterprise_id"]} if auth["enterprise_id"] else {})}
        if method_name == "users.list":
            return {"ok": True, "members": [
                {"id": u, "name": f"h{u}", "real_name": f"Real {u}",
                 "profile": {"display_name": f"d{u}", "email": f"{u}@example.com"}}
                for u in users], "response_metadata": {"next_cursor": ""}}
        if method_name == "users.info":
            uid = payload["user"]
            return {"ok": True, "user": {"name": f"h{uid}", "profile": {"display_name": f"d{uid}"}}}
        raise AssertionError(f"unexpected call {url}")
    return fake_request


def write_reverse(path, workspace, users, age=timedelta(0)):
    data = {"fetched_at": (datetime.now(timezone.utc) - age).isoformat(), "users": users}
    if workspace is not None:
        data["workspace"] = workspace
    path.write_text(json.dumps(data))


def expire_identity_backoff():
    """Pretend the last failed auth.test was longer ago than the retry backoff."""
    sms._workspace_identity_failed_at = (
        asyncio.get_running_loop().time() - sms.WORKSPACE_IDENTITY_RETRY_S - 1)


CACHED_USERS = [{"id": "UOLD", "handle": "old", "real_name": "Old", "display_name": "old"}]


@pytest.mark.asyncio
class TestReverseCache:
    async def test_same_workspace_is_served_from_disk(self, monkeypatch):
        write_reverse(sms.REVERSE_USER_CACHE_FILE, TEAM_A, CACHED_USERS)
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_A))
        users = await sms._fetch_all_users()
        assert [u["id"] for u in users] == ["UOLD"]
        assert "users.list" not in calls

    async def test_other_workspace_is_a_miss_and_is_replaced(self, monkeypatch):
        write_reverse(sms.REVERSE_USER_CACHE_FILE, TEAM_A, CACHED_USERS)
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_B, users=("UB",)))
        users = await sms._fetch_all_users()
        assert [u["id"] for u in users] == ["UB"]
        assert "users.list" in calls
        saved = json.loads(sms.REVERSE_USER_CACHE_FILE.read_text())
        assert saved["workspace"] == TEAM_B
        assert [u["id"] for u in saved["users"]] == ["UB"]

    async def test_same_team_other_enterprise_is_a_miss(self, monkeypatch):
        write_reverse(sms.REVERSE_USER_CACHE_FILE, {"team_id": "TAAAA", "enterprise_id": "E1"}, CACHED_USERS)
        calls = []
        monkeypatch.setattr(sms, "make_request",
                            fake_slack(calls, auth={"team_id": "TAAAA", "enterprise_id": "E2"}))
        await sms._fetch_all_users()
        assert "users.list" in calls

    async def test_enterprise_identity_matches_itself(self, monkeypatch):
        grid = {"team_id": "TAAAA", "enterprise_id": "E1"}
        write_reverse(sms.REVERSE_USER_CACHE_FILE, grid, CACHED_USERS)
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=grid))
        await sms._fetch_all_users()
        assert "users.list" not in calls

    async def test_untagged_legacy_file_is_a_miss(self, monkeypatch):
        write_reverse(sms.REVERSE_USER_CACHE_FILE, None, CACHED_USERS)
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_A))
        await sms._fetch_all_users()
        assert "users.list" in calls

    async def test_ttl_still_expires_for_matching_workspace(self, monkeypatch):
        write_reverse(sms.REVERSE_USER_CACHE_FILE, TEAM_A, CACHED_USERS,
                      age=timedelta(hours=sms.REVERSE_CACHE_TTL_HOURS + 1))
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_A))
        await sms._fetch_all_users()
        assert "users.list" in calls

    async def test_emails_are_not_persisted(self, monkeypatch):
        monkeypatch.setattr(sms, "make_request", fake_slack([], auth=TEAM_A))
        users = await sms._fetch_all_users()
        assert users[0]["email"] == "U1@example.com"  # still available in memory
        assert "example.com" not in sms.REVERSE_USER_CACHE_FILE.read_text()

    async def test_identity_unavailable_neither_reads_nor_writes(self, monkeypatch):
        write_reverse(sms.REVERSE_USER_CACHE_FILE, TEAM_A, CACHED_USERS)
        before = sms.REVERSE_USER_CACHE_FILE.read_text()
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=None, users=("UX",)))
        users = await sms._fetch_all_users()
        assert [u["id"] for u in users] == ["UX"]
        assert sms.REVERSE_USER_CACHE_FILE.read_text() == before
        assert not sms.USER_CACHE_FILE.exists()


@pytest.mark.asyncio
class TestHandleCache:
    async def test_same_workspace_handles_are_loaded(self, monkeypatch):
        sms.USER_CACHE_FILE.write_text(json.dumps({"workspace": TEAM_A, "users": {"U9": "nine"}}))
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_A))
        assert await sms.get_user_handle("U9") == "nine"
        assert "users.info" not in calls

    async def test_other_workspace_handles_are_ignored_and_replaced(self, monkeypatch):
        sms.USER_CACHE_FILE.write_text(json.dumps({"workspace": TEAM_A, "users": {"U9": "nine"}}))
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_B))
        assert await sms.get_user_handle("U9") == "dU9"
        assert "users.info" in calls
        saved = json.loads(sms.USER_CACHE_FILE.read_text())
        assert saved == {"workspace": TEAM_B, "users": {"U9": "dU9"}}

    async def test_legacy_flat_file_is_ignored(self, monkeypatch):
        sms.USER_CACHE_FILE.write_text(json.dumps({"U9": "nine"}))
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_A))
        assert await sms.get_user_handle("U9") == "dU9"
        assert "users.info" in calls

    async def test_identity_unavailable_does_not_touch_file(self, monkeypatch):
        sms.USER_CACHE_FILE.write_text(json.dumps({"workspace": TEAM_A, "users": {"U9": "nine"}}))
        before = sms.USER_CACHE_FILE.read_text()
        monkeypatch.setattr(sms, "make_request", fake_slack([], auth=None))
        assert await sms.get_user_handle("U9") == "dU9"
        assert sms.USER_CACHE_FILE.read_text() == before

    async def test_identity_failure_is_retried(self, monkeypatch):
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=None))
        await sms.get_user_handle("U1")
        expire_identity_backoff()
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_A))
        await sms.get_user_handle("U2")
        assert calls.count("auth.test") == 2
        saved = json.loads(sms.USER_CACHE_FILE.read_text())
        assert saved["workspace"] == TEAM_A
        assert set(saved["users"]) == {"U1", "U2"}  # in-memory entries survive the late load

    async def test_failed_lookup_placeholder_does_not_override_cached_handle(self, monkeypatch):
        sms.USER_CACHE_FILE.write_text(json.dumps({"workspace": TEAM_A, "users": {"U9": "nine"}}))

        async def all_down(url, method="POST", payload=None):
            return None

        monkeypatch.setattr(sms, "make_request", all_down)
        assert await sms.get_user_handle("U9") == "U9"  # placeholder while Slack is unreachable
        expire_identity_backoff()
        monkeypatch.setattr(sms, "make_request", fake_slack([], auth=TEAM_A))
        assert await sms.get_user_handle("U9") == "nine"

    async def test_first_walk_keeps_cached_handles_on_disk(self, monkeypatch):
        """With no startup load, the walk's save must not drop handles already on disk."""
        sms.USER_CACHE_FILE.write_text(json.dumps({"workspace": TEAM_A, "users": {"U9": "nine"}}))
        monkeypatch.setattr(sms, "make_request", fake_slack([], auth=TEAM_A, users=("U1",)))
        await sms._fetch_all_users()
        saved = json.loads(sms.USER_CACHE_FILE.read_text())
        assert saved == {"workspace": TEAM_A, "users": {"U9": "nine", "U1": "dU1"}}

    async def test_auth_test_runs_once_per_process(self, monkeypatch):
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_A))
        for uid in ("U1", "U2", "U3"):
            await sms.get_user_handle(uid)
        await sms._fetch_all_users()
        assert calls.count("auth.test") == 1


@pytest.mark.asyncio
class TestIdentityFailureBackoff:
    """A failing auth.test must not be retried on every lookup (CodeRabbit on #91)."""

    async def test_failed_auth_test_is_not_retried_inside_backoff_window(self, monkeypatch):
        sms._user_cache.update({"U5": "five", "U6": "six"})
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=None))
        ids = ["U5", "U6", "U1", "U2", "U3"] * 20  # cached handles and misses, as history rendering does
        await asyncio.gather(*(sms.get_user_handle(u) for u in ids))
        for u in ("U7", "U8"):
            await sms.get_user_handle(u)
        await sms._fetch_all_users()
        assert calls.count("auth.test") == 1

    async def test_retry_after_backoff_loads_disk_cache(self, monkeypatch):
        sms.USER_CACHE_FILE.write_text(json.dumps({"workspace": TEAM_A, "users": {"U9": "nine"}}))
        calls = []
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=None))
        await sms.get_user_handle("U1")
        expire_identity_backoff()
        monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_A))
        assert await sms.get_user_handle("U9") == "nine"
        assert calls.count("auth.test") == 2
        assert "users.info" not in calls[calls.index("auth.test", 1):]
        saved = json.loads(sms.USER_CACHE_FILE.read_text())
        assert saved["workspace"] == TEAM_A and saved["users"]["U9"] == "nine"

    async def test_cached_handles_return_without_a_request(self, monkeypatch):
        sms._user_cache["U5"] = "five"

        async def no_requests(url, method="POST", payload=None):
            raise AssertionError(f"unexpected request {url}")

        monkeypatch.setattr(sms, "make_request", no_requests)
        assert await sms.get_user_handle("U5") == "five"

    async def test_cached_handles_do_not_wait_for_an_identity_attempt(self, monkeypatch):
        sms._user_cache["U5"] = "five"
        release, started = asyncio.Event(), asyncio.Event()

        async def slow_auth(url, method="POST", payload=None):
            if url.endswith("auth.test"):
                started.set()
                await release.wait()
                return {"ok": True, "team_id": "TAAAA"}
            return {"ok": True, "user": {"name": "one", "profile": {}}}

        monkeypatch.setattr(sms, "make_request", slow_auth)
        miss = asyncio.create_task(sms.get_user_handle("U1"))
        await started.wait()  # the miss holds the identity lock, waiting on auth.test
        assert await asyncio.wait_for(sms.get_user_handle("U5"), timeout=1.0) == "five"
        release.set()
        assert await miss == "one"


@pytest.mark.asyncio
async def test_header_auth_mode_skips_identity_and_persistence(monkeypatch):
    """Per-request header auth can serve several workspaces from one process: never persist."""
    monkeypatch.setattr(sms, "SLACK_BOT_TOKEN", "")
    monkeypatch.delenv("SLACK_XOXC_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_XOXD_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_MCP_XOXC_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_MCP_XOXD_TOKEN", raising=False)
    write_reverse(sms.REVERSE_USER_CACHE_FILE, TEAM_A, CACHED_USERS)
    calls = []
    monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_A, users=("UH",)))
    users = await sms._fetch_all_users()
    assert [u["id"] for u in users] == ["UH"]
    assert "auth.test" not in calls
    assert not sms.USER_CACHE_FILE.exists()


@pytest.mark.asyncio
async def test_warmup_off_makes_no_requests_at_startup(monkeypatch):
    monkeypatch.setenv(sms.WARMUP_ENV_VAR, "off")
    calls = []
    monkeypatch.setattr(sms, "make_request", fake_slack(calls, auth=TEAM_A))
    async with sms._lifespan(sms.mcp):
        await asyncio.sleep(0.05)
    assert calls == []

import argparse
import contextvars
import os
import sys
from contextlib import asynccontextmanager
from typing import Any, Literal
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
import re
import asyncio
from datetime import datetime, timezone
import json
import tempfile
import time
from pathlib import Path

__version__ = "1.0.0"


def log(msg: str) -> None:
    """Write diagnostic output to stderr (stdout is reserved for JSON-RPC in stdio mode)."""
    print(msg, file=sys.stderr, flush=True)


READ_ONLY_ENV_VAR = "SLACK_MCP_READ_ONLY"
WARMUP_ENV_VAR = "SLACK_MCP_WARMUP"


def _is_read_only() -> bool:
    """True when operators want browse/search only — no Slack state changes."""
    v = os.environ.get(READ_ONLY_ENV_VAR, "").strip().lower()
    return v in ("1", "true", "yes", "on")


def _deny_if_read_only() -> None:
    if _is_read_only():
        raise RuntimeError(
            f"This server is running in read-only mode ({READ_ONLY_ENV_VAR}). "
            "Mutating Slack operations (post or edit message, DM, reactions, commands, join channel) are disabled."
        )


def _is_warmup_enabled() -> bool:
    """True unless the operator opted out of the startup user-directory warmup.

    Opt-out values (case-insensitive): 0, false, no, off. Anything else —
    including unset — keeps the warmup enabled. This only gates the background
    startup fetch; resolve_user_id still fetches the directory on demand.
    """
    v = os.environ.get(WARMUP_ENV_VAR, "").strip().lower()
    return v not in ("0", "false", "no", "off")


# Parse CLI args before tool registration so --read-only can exclude write tools,
# and so --help/--version print and exit before the token checks in main().
_parser = argparse.ArgumentParser(
    prog="slack-mcp",
    description="MCP server for Slack (stdio by default). Configured via environment "
                "variables; Slack session tokens are also read from a tokens.env file.",
    epilog="Key env vars: SLACK_BOT_TOKEN OR SLACK_XOXC_TOKEN+SLACK_XOXD_TOKEN; "
           "MCP_TRANSPORT (default stdio), LOGS_CHANNEL_ID, SLACK_TEAM_ID, "
           "SLACK_MCP_DATA (default ~/.local/share/slack-mcp), "
           "SLACK_MCP_TOKENS_FILE (default <data>/tokens.env), SLACK_MCP_READ_ONLY, "
           "SLACK_MCP_WARMUP=off (skip the startup user-directory fetch). "
           "See the README for the full list.",
)
_parser.add_argument(
    "--read-only",
    action="store_true",
    help="Disable all mutating Slack tools (same as SLACK_MCP_READ_ONLY=true).",
)
_parser.add_argument("--version", action="version", version=f"slack-mcp {__version__}")
_args, _ = _parser.parse_known_args()  # ignore extra args an MCP client may pass through
if _args.read_only:
    os.environ[READ_ONLY_ENV_VAR] = "true"


def _register_tool(annotations):
    if annotations.read_only_hint is False and _is_read_only():
        return lambda f: f
    return mcp.tool(annotations=annotations)


SLACK_API_BASE = "https://slack.com/api"

# Data directory: user-handle cache and, by default, tokens.env. Uses the XDG
# data location so it lines up with the token files written by
# scripts/slack-refresh-tokens and sourced by the container wrapper. Override
# with SLACK_MCP_DATA; container mode can mount a volume there.
DATA_DIR = Path(os.environ.get("SLACK_MCP_DATA", str(Path.home() / ".local" / "share" / "slack-mcp")))
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
USER_CACHE_FILE = DATA_DIR / ".user_cache.json"
REVERSE_USER_CACHE_FILE = DATA_DIR / ".reverse_user_cache.json"
REVERSE_CACHE_TTL_HOURS = 24
# Minimum spacing between users.list pages in the background warmup walk
# (Tier 2, ~20 req/min; 3.5s leaves headroom).
USERS_LIST_MIN_INTERVAL_S = 3.5
_reverse_user_memory_cache: list[dict[str, str]] = []
_reverse_user_memory_cache_time: datetime | None = None

# Slack session tokens may also come from a dotenv-style file (default
# <data>/tokens.env — the file scripts/slack-refresh-tokens writes) so the
# `slack-mcp` command works without the caller exporting them. Loaded before the
# token globals below so a SLACK_BOT_TOKEN placed in the file also takes effect.
TOKENS_FILE = Path(os.environ.get("SLACK_MCP_TOKENS_FILE", str(DATA_DIR / "tokens.env")))


def _load_tokens_file(path: Path) -> None:
    """Populate missing token env vars from a dotenv-style file (bare KEY=VALUE,
    '#' comments, blank lines). tokens.env uses SLACK_MCP_XOXC_TOKEN /
    SLACK_MCP_XOXD_TOKEN; map those onto the SLACK_XOXC_TOKEN / SLACK_XOXD_TOKEN
    the server reads. Real environment variables take precedence."""
    aliases = {
        "SLACK_MCP_XOXC_TOKEN": "SLACK_XOXC_TOKEN",
        "SLACK_MCP_XOXD_TOKEN": "SLACK_XOXD_TOKEN",
    }
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    loaded = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")  # split on first '='; values may contain '='
        target = aliases.get(key.strip(), key.strip())
        if target not in os.environ:  # real env wins
            os.environ[target] = value.strip().strip('"').strip("'")
            loaded += 1
    if loaded:
        log(f"slack-mcp: loaded {loaded} token(s) from {path}")


_load_tokens_file(TOKENS_FILE)

MCP_TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio")
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
LOGS_CHANNEL_ID = os.environ.get("LOGS_CHANNEL_ID", "")
OUTPUT_FORMAT = os.environ.get("OUTPUT_FORMAT", "compact").lower()
# Required for Slack Enterprise Grid: workspace team ID (e.g. T027XXXXX).
# Without this, conversations.create returns cannot_create_channel on org-level installs.
SLACK_TEAM_ID = os.environ.get("SLACK_TEAM_ID", "")

# Cache for channel name to ID mapping
_channel_cache: dict[str, str] = {}

# Cache for user ID to handle mapping
_user_cache: dict[str, str] = {}
_user_cache_lock = asyncio.Lock()
_user_cache_gen: int = 0
# Set by an on-demand (unpaced) walk request so an in-progress paced warmup
# walk stops pacing instead of making the foreground caller wait for it.
_foreground_waiting = asyncio.Event()

@asynccontextmanager
async def _lifespan(app: "MCPServer"):
    """Warm the reverse-user cache in the background on server startup."""
    if not _is_warmup_enabled():
        log(
            f"slack-mcp: startup user-directory warmup disabled via {WARMUP_ENV_VAR}; "
            "resolve_user_id will fetch the directory on first use instead"
        )
        yield {}
        return
    if not _has_server_side_token():
        # Per-request header auth: there is no token to walk users.list with until a
        # request arrives, so resolve_user_id fetches the directory on first use.
        log("slack-mcp: no server-side Slack token; skipping startup user-directory warmup")
        yield {}
        return

    async def _warmup():
        """Fetch and cache the full user directory in the background at startup."""
        try:
            users = await _fetch_all_users(paced=True)
            log(f"Cache warmup complete ({len(users)} users)")
        except Exception as e:
            log(f"Cache warmup failed: {e}")
    task = asyncio.create_task(_warmup())
    yield {}
    task.cancel()

# The HTTP request behind the MCP message being handled. mcp 2.x has no global
# get_context(), so a middleware publishes it for make_request (per-request auth headers).
_current_http_request: contextvars.ContextVar[Any] = contextvars.ContextVar("current_http_request", default=None)


async def _publish_http_request(ctx, call_next):
    token = _current_http_request.set(getattr(ctx, "request", None))
    try:
        return await call_next(ctx)
    finally:
        _current_http_request.reset(token)


mcp = MCPServer("slack", lifespan=_lifespan, middleware=[_publish_http_request])


def _get_session_tokens_from_env() -> tuple[str, str] | None:
    """Return (xoxc, xoxd) from environment if both are set, else None.

    Accepts either SLACK_XOXC_TOKEN / SLACK_XOXD_TOKEN or their
    SLACK_MCP_* variants (the token file written by slack-refresh-tokens).
    """
    xoxc = os.environ.get("SLACK_XOXC_TOKEN") or os.environ.get("SLACK_MCP_XOXC_TOKEN", "")
    xoxd = os.environ.get("SLACK_XOXD_TOKEN") or os.environ.get("SLACK_MCP_XOXD_TOKEN", "")
    if xoxc and xoxd:
        return xoxc, xoxd
    return None


async def make_request(
    url: str, method: str = "POST", payload: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Send an authenticated HTTP request to the Slack API, retrying up to 5 times on HTTP 429."""
    cookies: dict[str, str] = {}

    if SLACK_BOT_TOKEN:
        headers = {
            "Authorization": f"Bearer {SLACK_BOT_TOKEN}",
            "Content-Type": "application/json",
            "User-Agent": "MCP-Server/1.0",
        }
    elif (env_tokens := _get_session_tokens_from_env()):
        xoxc_token, xoxd_token = env_tokens
        headers = {
            "Authorization": f"Bearer {xoxc_token}",
            "Content-Type": "application/json",
            "User-Agent": "MCP-Server/1.0",
        }
        cookies = {"d": xoxd_token}
    elif MCP_TRANSPORT != "stdio":
        http_request = _current_http_request.get()
        if http_request is None:
            log("Error: no server-side tokens and no HTTP request headers to authenticate with")
            return None
        request_headers = http_request.headers
        if "X-Slack-Bot-Token" in request_headers:
            bot_token = request_headers["X-Slack-Bot-Token"]
            headers = {
                "Authorization": f"Bearer {bot_token}",
                "Content-Type": "application/json",
            }
        else:
            xoxc_token = request_headers["X-Slack-Web-Token"]
            xoxd_token = request_headers["X-Slack-Cookie-Token"]
            headers = {
                "Authorization": f"Bearer {xoxc_token}",
                "Content-Type": "application/json",
                "User-Agent": request_headers.get("User-Agent", "MCP-Server/1.0"),
            }
            cookies = {"d": xoxd_token}
    else:
        log("Error: stdio mode requires SLACK_XOXC_TOKEN and SLACK_XOXD_TOKEN (or SLACK_BOT_TOKEN)")
        return None

    max_retries = 5
    async with httpx.AsyncClient(cookies=cookies) as client:
        for attempt in range(max_retries):
            try:
                if method.upper() == "GET":
                    response = await client.request(
                        method,
                        url,
                        headers=headers,
                        params=payload,
                        timeout=30.0,
                    )
                else:
                    response = await client.request(
                        method,
                        url,
                        headers=headers,
                        json=payload,
                        timeout=30.0,
                    )
                if response.status_code == 429 and attempt < max_retries - 1:
                    try:
                        delay = float(response.headers.get("Retry-After", "1"))
                    except ValueError:
                        delay = 1.0
                    log(f"Rate limited (429), retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                    await asyncio.sleep(max(delay, 1.0))
                    continue
                response.raise_for_status()
                return response.json()
            except Exception as e:
                log(str(e))
                return None
    return None


async def log_to_slack(message: str):
    if _is_read_only():
        log(f"[read-only] {message}")
        return
    if not LOGS_CHANNEL_ID:
        log(message)
        return
    await post_message(LOGS_CHANNEL_ID, message, skip_log=True)


def parse_timestamp(date_str: str, is_end_of_range: bool = False) -> str:
    """Convert various date formats to Slack Unix timestamp.

    Args:
        date_str: Unix timestamp or ISO 8601 date string
        is_end_of_range: If True and date has no time, use end of day (23:59:59.999999)
                        If False and date has no time, use start of day (00:00:00)

    Returns:
        Unix timestamp as string with microsecond precision
    """
    if not date_str:
        return ""

    # Already a Unix timestamp (with or without microseconds)
    if re.match(r"^\d+(\.\d+)?$", date_str):
        return date_str

    # Parse ISO 8601 date
    try:
        # Check if it's a date-only format (no time component)
        is_date_only = re.match(r"^\d{4}-\d{2}-\d{2}$", date_str)

        if is_date_only:
            # Parse date and set time based on whether it's start or end of range
            dt = datetime.fromisoformat(date_str)
            if is_end_of_range:
                # End of day: 23:59:59.999999
                dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999, tzinfo=timezone.utc)
            else:
                # Start of day: 00:00:00
                dt = dt.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
        else:
            # Has time component, parse as-is
            # Handle both with and without timezone
            if 'Z' in date_str:
                date_str = date_str.replace('Z', '+00:00')
            dt = datetime.fromisoformat(date_str)
            # If no timezone info, assume UTC
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)

        # Convert to Unix timestamp with microsecond precision
        return f"{dt.timestamp():.6f}"
    except ValueError as e:
        log(f"Error parsing date '{date_str}': {e}")
        return ""


# True once the on-disk handle cache has been checked against the workspace
# identity and merged in; until then the file is neither read nor overwritten.
_user_cache_loaded = False

# Workspace the server-side token belongs to ({"team_id", "enterprise_id"}),
# from auth.test. The persisted user caches are tagged with it so a data dir or
# volume shared by servers for different workspaces never serves another
# workspace's users. None until resolved.
_workspace_identity: dict[str, str] | None = None
_workspace_identity_lock = asyncio.Lock()
# Event-loop time of the last failed auth.test. Another attempt waits
# WORKSPACE_IDENTITY_RETRY_S so a failing auth.test is not repeated (and, on a
# 429, not slept on) for every user lookup.
_workspace_identity_failed_at: float | None = None
WORKSPACE_IDENTITY_RETRY_S = 60.0


def _has_server_side_token() -> bool:
    """True when the server authenticates with its own token rather than per-request headers."""
    return bool(SLACK_BOT_TOKEN or _get_session_tokens_from_env())


async def _get_workspace_identity() -> dict[str, str] | None:
    """Workspace of the server-side token, from auth.test, resolved once per process.

    Returns None, and the persisted user caches are then neither read nor
    written, when there is no server-side token (per-request header auth can
    serve several workspaces from one process) or auth.test fails. After a
    failure, calls return None without a request until
    WORKSPACE_IDENTITY_RETRY_S has passed, then the next call retries.
    """
    global _workspace_identity, _workspace_identity_failed_at

    def backing_off() -> bool:
        return (_workspace_identity_failed_at is not None
                and asyncio.get_running_loop().time() - _workspace_identity_failed_at
                < WORKSPACE_IDENTITY_RETRY_S)

    if _workspace_identity is not None or not _has_server_side_token() or backing_off():
        return _workspace_identity
    async with _workspace_identity_lock:
        # Re-check: another caller may have resolved it, or failed, while we waited.
        if _workspace_identity is None and not backing_off():
            auth = await make_request(f"{SLACK_API_BASE}/auth.test")
            if auth and auth.get("ok") and auth.get("team_id"):
                _workspace_identity = {
                    "team_id": auth["team_id"],
                    "enterprise_id": auth.get("enterprise_id") or "",
                }
                _workspace_identity_failed_at = None
            else:
                _workspace_identity_failed_at = asyncio.get_running_loop().time()
                error = auth.get("error", "no team_id") if auth else "no response"
                log(f"auth.test failed ({error}); not using the on-disk user caches, "
                    f"retrying in {WORKSPACE_IDENTITY_RETRY_S:.0f}s")
    return _workspace_identity


async def _ensure_user_cache_loaded() -> None:
    """Merge the on-disk handle cache into memory once the workspace is known."""
    global _user_cache_loaded
    if _user_cache_loaded:
        return
    identity = await _get_workspace_identity()
    if identity is None:
        return
    _load_user_cache(identity)
    _user_cache_loaded = True


def _load_user_cache(identity: dict[str, str]) -> None:
    """Merge the on-disk handle cache into memory if it was written for `identity`'s workspace.

    Files from another workspace, and untagged files from older versions, are
    ignored; the next save replaces them.
    """
    global _user_cache

    try:
        if USER_CACHE_FILE.exists():
            with open(USER_CACHE_FILE, 'r') as f:
                data = json.load(f)
            if data.get("workspace") != identity or not isinstance(data.get("users"), dict):
                log("Ignoring user handle cache written for another workspace or by an older version")
                return
            # Handles resolved in this process before the load are newer and win, but
            # failed-lookup placeholders (handle == id) don't override a real cached handle.
            merged = dict(data["users"])
            merged.update({k: v for k, v in _user_cache.items() if v != k or k not in merged})
            _user_cache = merged
            log(f"Loaded {len(data['users'])} user handles from cache")
    except Exception as e:
        log(f"Error loading user cache: {e}")


def _atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON via temp file + os.replace so readers never see a partial file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            os.fchmod(f.fileno(), 0o660)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _save_user_cache() -> None:
    """Save user cache to disk, tagged with its workspace."""
    if not _user_cache_loaded:
        return  # workspace unknown: don't overwrite a file we have not checked
    payload = {"workspace": _workspace_identity, "users": _user_cache}
    try:
        _atomic_write_json(USER_CACHE_FILE, payload)
    except Exception as e:
        log(f"Error saving user cache: {e}")




def _load_reverse_user_cache(identity: dict[str, str]) -> tuple[list[dict[str, str]], datetime | None]:
    """Load the reverse user cache from disk. Returns (users, fetched_at), or ([], None) if
    stale, missing, or written for a workspace other than `identity`'s."""
    try:
        if REVERSE_USER_CACHE_FILE.exists():
            with open(REVERSE_USER_CACHE_FILE, 'r') as f:
                data = json.load(f)
            if data.get("workspace") != identity:
                log("Ignoring reverse user cache written for another workspace or by an older version")
                return [], None
            fetched_at = datetime.fromisoformat(data.get("fetched_at", "2000-01-01T00:00:00+00:00"))
            age_hours = (datetime.now(timezone.utc) - fetched_at).total_seconds() / 3600
            if age_hours < REVERSE_CACHE_TTL_HOURS:
                users = data.get("users", [])
                log(f"Loaded reverse user cache ({len(users)} users, {age_hours:.1f}h old)")
                return users, fetched_at
            log(f"Reverse user cache expired ({age_hours:.1f}h old)")
    except Exception as e:
        log(f"Error loading reverse user cache: {e}")
    return [], None


def _save_reverse_user_cache(users: list[dict[str, str]]) -> None:
    """Save the reverse user cache to disk with a timestamp.

    Emails are excluded from the persisted payload to avoid storing PII on disk.
    The payload is tagged with the workspace; nothing is saved while it is unknown.
    """
    if _workspace_identity is None:
        return
    try:
        sanitized = [{k: v for k, v in u.items() if k != "email"} for u in users]
        data = {
            "workspace": _workspace_identity,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "users": sanitized,
        }
        _atomic_write_json(REVERSE_USER_CACHE_FILE, data)
        log(f"Saved reverse user cache ({len(sanitized)} users)")
    except Exception as e:
        log(f"Error saving reverse user cache: {e}")


async def _fetch_all_users(paced: bool = False) -> list[dict[str, str]]:
    """Fetch all workspace users via users.list with pagination. Returns simplified user records.

    paced=True spaces pages to the Tier 2 budget; used by the background warmup,
    where nobody is waiting. An on-demand call (paced=False) arriving mid-walk
    switches the walk to full speed, so lookups keep their current latency.
    """
    global _reverse_user_memory_cache, _reverse_user_memory_cache_time

    if _reverse_user_memory_cache and _reverse_user_memory_cache_time:
        age_hours = (datetime.now(timezone.utc) - _reverse_user_memory_cache_time).total_seconds() / 3600
        if age_hours < REVERSE_CACHE_TTL_HOURS:
            return _reverse_user_memory_cache

    # Resolves the workspace, and loads the handle cache before it is re-saved below.
    await _ensure_user_cache_loaded()
    identity = _workspace_identity
    cached, fetched_at = _load_reverse_user_cache(identity) if identity else ([], None)
    if cached:
        _reverse_user_memory_cache = cached
        _reverse_user_memory_cache_time = fetched_at
        return cached

    if not paced:
        _foreground_waiting.set()

    async with _user_cache_lock:
        # Re-check after acquiring the lock — another task may have populated the cache.
        if _reverse_user_memory_cache and _reverse_user_memory_cache_time:
            age_hours = (datetime.now(timezone.utc) - _reverse_user_memory_cache_time).total_seconds() / 3600
            if age_hours < REVERSE_CACHE_TTL_HOURS:
                _foreground_waiting.clear()
                return _reverse_user_memory_cache

        gen_at_start = _user_cache_gen

        url = f"{SLACK_API_BASE}/users.list"
        all_users: list[dict[str, str]] = []
        cursor = None
        complete = False
        last_request_at = float("-inf")

        while True:
            payload: dict[str, Any] = {"limit": 200}
            if cursor:
                payload["cursor"] = cursor

            if paced and not _foreground_waiting.is_set():
                wait = USERS_LIST_MIN_INTERVAL_S - (time.monotonic() - last_request_at)
                if wait > 0:
                    try:
                        await asyncio.wait_for(_foreground_waiting.wait(), timeout=wait)
                    except asyncio.TimeoutError:
                        pass
                last_request_at = time.monotonic()

            data = await make_request(url, method="GET", payload=payload)
            if not data or not data.get("ok"):
                error_msg = data.get("error", "Unknown error") if data else "No response"
                log(f"Error fetching users.list: {error_msg}")
                break

            for member in data.get("members", []):
                if member.get("deleted") or member.get("is_bot"):
                    continue
                profile = member.get("profile", {})
                all_users.append({
                    "id": member.get("id", ""),
                    "handle": member.get("name", ""),
                    "real_name": member.get("real_name", ""),
                    "display_name": profile.get("display_name", ""),
                    "email": profile.get("email", ""),
                })

            cursor = data.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                complete = True
                break

        # Any foreground waiter is served by this walk's result (or will run its
        # own unpaced walk), so later warmups start paced again.
        _foreground_waiting.clear()

        if _user_cache_gen != gen_at_start:
            log("Cache generation changed during fetch — discarding stale results")
            return all_users

        if all_users and complete:
            _save_reverse_user_cache(all_users)
            _reverse_user_memory_cache = all_users
            _reverse_user_memory_cache_time = datetime.now(timezone.utc)
            global _user_cache
            for u in all_users:
                display = u["display_name"] or u["real_name"] or u["handle"] or u["id"]
                _user_cache[u["id"]] = display
            _save_user_cache()
        elif all_users:
            log(f"Partial users.list fetch ({len(all_users)} users) — not caching")

        log(f"Fetched {len(all_users)} users from workspace")
        return all_users

async def get_user_handle(user_id: str) -> str:
    """Get user handle by ID with caching. Returns user_id if lookup fails."""
    global _user_cache

    if not user_id:
        return ""

    # A real handle already in memory needs no workspace check. Placeholders from
    # failed lookups (handle == id) fall through, so the disk cache can replace them.
    cached = _user_cache.get(user_id)
    if cached and cached != user_id:
        return cached

    await _ensure_user_cache_loaded()

    # Check cache first
    if user_id in _user_cache:
        return _user_cache[user_id]

    # Cache miss - fetch user info
    url = f"{SLACK_API_BASE}/users.info"
    payload = {"user": user_id}
    data = await make_request(url, method="GET", payload=payload)

    if data and data.get("ok"):
        user = data.get("user", {})
        profile = user.get("profile", {})
        # Prefer display_name, fall back to real_name, then name
        handle = (
            profile.get("display_name")
            or user.get("real_name")
            or user.get("name")
            or user_id
        )
        _user_cache[user_id] = handle
        _save_user_cache()  # Persist to disk
        return handle

    # If lookup fails, cache the user_id itself to avoid repeated failed lookups
    _user_cache[user_id] = user_id
    _save_user_cache()  # Persist to disk
    return user_id


async def replace_user_mentions(text: str) -> str:
    """Replace user ID mentions (<@USERID>) with handles (@handle)."""
    if not text:
        return text

    # Find all user mentions in the format <@USERID>
    mention_pattern = r'<@([A-Z0-9]+)>'
    matches = re.finditer(mention_pattern, text)

    # Process each mention
    replacements = {}
    for match in matches:
        user_id = match.group(1)
        if user_id not in replacements:
            handle = await get_user_handle(user_id)
            replacements[user_id] = handle

    # Replace all mentions with handles
    for user_id, handle in replacements.items():
        text = text.replace(f'<@{user_id}>', f'@{handle}')

    return text


# Fields to keep from Slack's own per-file metadata when a message has attachments.
FILE_METADATA_FIELDS = (
    "id",
    "name",
    "mimetype",
    "url_private",
    "url_private_download",
    "permalink",
)


async def filter_message_fields(message: dict[str, Any]) -> dict[str, Any] | str:
    """Filter message to only essential fields to reduce token usage."""
    # Extract essential fields
    text = message.get("text", "")
    user_id = message.get("user", "")
    ts = message.get("ts", "")
    thread_ts = message.get("thread_ts", "")

    # Extract channel info (present in search results)
    channel = message.get("channel", {})
    channel_id = channel.get("id", "") if isinstance(channel, dict) else ""
    channel_name = channel.get("name", "") if isinstance(channel, dict) else ""

    # Extract file attachment metadata, if any (Slack includes this natively
    # on the raw message object -- see https://api.slack.com/messaging/files).
    raw_files = message.get("files") or []
    files = [
        {field: f[field] for field in FILE_METADATA_FIELDS if field in f}
        for f in raw_files
        if isinstance(f, dict)
    ]

    # Get user handle instead of ID
    user_handle = await get_user_handle(user_id) if user_id else ""

    # Replace user mentions in text with handles
    text = await replace_user_mentions(text)

    if OUTPUT_FORMAT == "json":
        # Return structured JSON format with handle instead of ID
        filtered = {
            "text": text,
            "user": user_handle,
            "ts": ts,
        }
        if thread_ts:
            filtered["thread_ts"] = thread_ts
        if channel_id:
            filtered["channel_id"] = channel_id
        if channel_name:
            filtered["channel_name"] = channel_name
        if files:
            filtered["files"] = files
        return filtered
    else:
        # Return compact text format (default)
        result = f"[{ts}] @{user_handle}: {text}"
        if channel_id:
            result += f" [channel:{channel_id}|{channel_name}]"
        if thread_ts and thread_ts != ts:
            result += f" [thread:{thread_ts}]"
        if files:
            names = ", ".join(f.get("name", "unnamed") for f in files)
            result += f" [files: {names}]"
        return result


# Validate and convert thread_ts if needed
def convert_thread_ts(ts: str) -> str:
    # A ts copied from a permalink (".../p1728000000123456") carries a leading "p"
    ts = ts.strip()
    if re.match(r"^p\d{16}$", ts):
        ts = ts[1:]
    # If ts is already in the correct format, return as is
    if re.match(r"^\d+\.\d+$", ts):
        return ts
    # If ts is a long integer string (from Slack URL), convert it
    if re.match(r"^\d{16}$", ts):
        return f"{ts[:10]}.{ts[10:]}"
    return ""


async def get_thread_replies(channel_id: str, thread_ts: str) -> list[dict[str, Any]]:
    """Get all replies in a thread."""
    url = f"{SLACK_API_BASE}/conversations.replies"
    payload = {"channel": channel_id, "ts": thread_ts}

    data = await make_request(url, method="GET", payload=payload)

    if not data or not data.get("ok"):
        error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
        log(f"Error getting thread replies: {error_msg}")
        return []

    # Returns all messages including the parent, so we skip the first one
    messages = data.get("messages", [])
    return messages[1:] if len(messages) > 1 else []


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def get_thread(
    channel_id: str,
    thread_ts: str,
    limit: int = 100
) -> list[dict[str, Any] | str]:
    """Get all messages in a thread given a channel ID and the parent message timestamp.

    Use this to read a full conversation thread before replying to it.
    The thread_ts is the timestamp of the parent message that started the thread.
    """
    await log_to_slack(f"Getting thread {thread_ts} in channel <#{channel_id}> (limit: {limit})")
    url = f"{SLACK_API_BASE}/conversations.replies"
    payload = {
        "channel": channel_id,
        "ts": convert_thread_ts(thread_ts),
        "limit": limit,
    }

    data = await make_request(url, method="GET", payload=payload)

    if not data or not data.get("ok"):
        error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
        log(f"Error getting thread: {error_msg}")
        return []

    messages = data.get("messages", [])
    log(f"Retrieved {len(messages)} messages from thread {thread_ts}")

    # Pre-fetch all unique user handles
    unique_users = {msg.get("user") for msg in messages if msg.get("user")}
    mention_pattern = r'<@([A-Z0-9]+)>'
    for msg in messages:
        text = msg.get("text", "")
        if text:
            unique_users.update(re.findall(mention_pattern, text))
    for user_id in unique_users:
        await get_user_handle(user_id)

    return await asyncio.gather(*[filter_message_fields(msg) for msg in messages])


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def get_channel_history(
    channel_id: str,
    limit: int = 1000,
    oldest: str = "",
    latest: str = "",
    include_threads: bool = False
) -> list[dict[str, Any] | str]:
    """Get the history of a channel with pagination support. Limit parameter controls max messages to fetch (default 1000).

    Optional date filtering (accepts ISO 8601 dates or Unix timestamps):
    - oldest: Only messages after this date (e.g., "2024-01-15" or "2024-01-15T10:30:00")
    - latest: Only messages before this date (e.g., "2024-01-20" or "2024-01-20T18:00:00")
    - include_threads: If True, also fetch all replies in threads (default False)

    Note: For date-only formats, 'oldest' defaults to start of day (00:00:00) and 'latest' to end of day (23:59:59).
    """
    await log_to_slack(f"Getting history of channel <#{channel_id}> (limit: {limit}, include_threads: {include_threads})")
    url = f"{SLACK_API_BASE}/conversations.history"

    # Parse timestamp parameters
    oldest_ts = parse_timestamp(oldest, is_end_of_range=False)
    latest_ts = parse_timestamp(latest, is_end_of_range=True)

    all_messages = []
    cursor = None

    while len(all_messages) < limit:
        payload = {"channel": channel_id, "limit": min(200, limit - len(all_messages))}
        if oldest_ts:
            payload["oldest"] = oldest_ts
        if latest_ts:
            payload["latest"] = latest_ts
        if cursor:
            payload["cursor"] = cursor

        data = await make_request(url, method="GET", payload=payload)

        if not data or not data.get("ok"):
            error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
            log(f"Error getting channel history: {error_msg}")
            break

        messages = data.get("messages", [])
        all_messages.extend(messages)

        # Check if there are more messages
        cursor = data.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break

    log(f"Retrieved {len(all_messages)} messages from channel {channel_id}")

    # Fetch thread replies if requested
    if include_threads:
        thread_messages = []
        for msg in all_messages:
            # Check if message has replies (is a parent message)
            reply_count = msg.get("reply_count", 0)
            if reply_count > 0:
                thread_ts = msg.get("ts")
                if thread_ts:
                    replies = await get_thread_replies(channel_id, thread_ts)
                    thread_messages.extend(replies)

        all_messages.extend(thread_messages)
        log(f"Retrieved {len(thread_messages)} additional messages from threads")

    # Pre-fetch all unique user handles to avoid duplicate API calls
    # Include both message authors and users mentioned in text
    unique_users = {msg.get("user") for msg in all_messages if msg.get("user")}

    # Extract user IDs from mentions in message text
    mention_pattern = r'<@([A-Z0-9]+)>'
    for msg in all_messages:
        text = msg.get("text", "")
        if text:
            mentioned_users = re.findall(mention_pattern, text)
            unique_users.update(mentioned_users)

    # Fetch all unique users
    for user_id in unique_users:
        await get_user_handle(user_id)

    # Filter messages to reduce token usage (now all users are cached)
    return await asyncio.gather(*[filter_message_fields(msg) for msg in all_messages])


# Conversations APIs that Enterprise Grid blocks for org-level (xoxc) sessions.
GRID_RESTRICTED_ERRORS = frozenset({
    "enterprise_is_restricted",
    "method_not_supported_for_channel_type",
    "not_allowed_token_type",
})


async def _fetch_conversations_via_user_boot() -> list[dict[str, Any]] | None:
    """Enumerate the user's conversations via Slack's web-client bootstrap.

    Enterprise Grid rejects conversations.list/users.conversations with
    ``enterprise_is_restricted`` for org-level browser sessions. client.userBoot
    is the endpoint the Slack web client itself uses; it returns every channel,
    group DM and IM visible to the user, so it works as a fallback there.

    Returns None when the endpoint is unavailable, so callers can keep their
    previous (empty or cached) result.
    """
    data = await make_request(f"{SLACK_API_BASE}/client.userBoot")
    if not data or not data.get("ok"):
        error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
        log(f"Error fetching client.userBoot: {error_msg}")
        return None

    conversations: list[dict[str, Any]] = []

    for ch in data.get("channels") or []:
        if not ch.get("id"):
            continue
        entry: dict[str, Any] = {
            "id": ch["id"],
            "name": ch.get("name_normalized") or ch.get("name", ""),
            "is_private": bool(ch.get("is_private")),
            "is_archived": bool(ch.get("is_archived")),
        }
        if ch.get("context_team_id"):
            entry["team_id"] = ch["context_team_id"]
        if ch.get("is_mpim"):
            entry["is_mpim"] = True
        conversations.append(entry)

    for im in data.get("ims") or []:
        if not im.get("id"):
            continue
        conversations.append({
            "id": im["id"],
            "name": im.get("user") or im["id"],
            "is_private": True,
            "is_archived": False,
            "is_im": True,
            "user": im.get("user", ""),
        })

    for mpim in data.get("mpims") or []:
        if not mpim.get("id"):
            continue
        conversations.append({
            "id": mpim["id"],
            "name": mpim.get("name") or mpim["id"],
            "is_private": True,
            "is_archived": bool(mpim.get("is_archived")),
            "is_mpim": True,
        })

    log(f"client.userBoot fallback returned {len(conversations)} conversations")
    return conversations


def _filter_conversations(
    conversations: list[dict[str, Any]],
    types: str,
    exclude_archived: bool,
    limit: int,
) -> list[dict[str, Any]]:
    """Apply users.conversations style ``types``/``exclude_archived`` filters."""
    wanted = {t.strip() for t in types.split(",") if t.strip()}

    def keep(conv: dict[str, Any]) -> bool:
        if exclude_archived and conv.get("is_archived"):
            return False
        if conv.get("is_im"):
            return "im" in wanted
        if conv.get("is_mpim"):
            return "mpim" in wanted
        if conv.get("is_private"):
            return "private_channel" in wanted
        return "public_channel" in wanted

    return [conv for conv in conversations if keep(conv)][:limit]


async def _load_channels_to_cache() -> bool:
    """Load all channels into the cache with pagination. Returns True if successful."""
    global _channel_cache

    url = f"{SLACK_API_BASE}/conversations.list"
    _channel_cache.clear()
    cursor = None

    while True:
        payload = {
            "exclude_archived": "true",
            "types": "public_channel,private_channel",
            "limit": 200,
        }
        if cursor:
            payload["cursor"] = cursor

        data = await make_request(url, method="GET", payload=payload)

        if not data or not data.get("ok"):
            error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
            log(f"Error loading channels to cache: {error_msg}")
            if error_msg in GRID_RESTRICTED_ERRORS:
                fallback = await _fetch_conversations_via_user_boot()
                if fallback is not None:
                    _channel_cache.clear()
                    for conv in fallback:
                        if conv.get("is_im") or conv.get("is_mpim"):
                            continue
                        if conv.get("name") and conv.get("id"):
                            _channel_cache[conv["name"]] = conv["id"]
                    log(f"Loaded {len(_channel_cache)} channels into cache via client.userBoot")
                    return bool(_channel_cache)
            return bool(_channel_cache)

        for channel in data.get("channels", []):
            channel_name = channel.get("name", "")
            channel_id = channel.get("id", "")
            if channel_name and channel_id:
                _channel_cache[channel_name] = channel_id

        cursor = data.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break

    log(f"Loaded {len(_channel_cache)} channels into cache")
    return True


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def get_channel_id_by_name(channel_name: str) -> str:
    """Get the channel ID by channel name. The channel name can be with or without the # prefix."""
    # Remove # prefix if present
    clean_name = channel_name.lstrip("#")
    await log_to_slack(f"Looking up channel ID for channel name: {clean_name}")

    # Check cache first
    if clean_name in _channel_cache:
        log(f"Channel '{clean_name}' found in cache")
        return _channel_cache[clean_name]

    # Cache miss - load all channels
    log(f"Cache miss for '{clean_name}', loading channels...")
    if await _load_channels_to_cache():
        # Check cache again after loading
        if clean_name in _channel_cache:
            return _channel_cache[clean_name]

    log(f"Channel '{clean_name}' not found")
    return ""


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
async def refresh_channel_cache() -> bool:
    """Refresh the channel cache. Use this when new channels are created or if channel lookups are failing."""
    await log_to_slack("Refreshing channel cache")
    return await _load_channels_to_cache()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
async def refresh_user_cache() -> int:
    """Clear the user cache. Use this when user handles are outdated or if user lookups are failing. Returns the number of cached entries cleared."""
    global _user_cache, _reverse_user_memory_cache, _reverse_user_memory_cache_time, _user_cache_gen
    await log_to_slack("Clearing user cache")
    _user_cache_gen += 1
    count = len(_user_cache)
    _user_cache.clear()
    _reverse_user_memory_cache = []
    _reverse_user_memory_cache_time = None

    # Also remove the cache files
    for cache_file in (USER_CACHE_FILE, REVERSE_USER_CACHE_FILE):
        try:
            if cache_file.exists():
                cache_file.unlink()
        except Exception as e:
            log(f"Failed to delete {cache_file.name}: {e}")

    log(f"Cleared {count} user cache entries")
    return count



@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True))
async def resolve_user_id(query: str) -> list[dict[str, str]]:
    """Resolve a Slack user ID from a name, @handle, or email address.

    Searches the full workspace member list (cached for 24h).
    For email queries, tries users.lookupByEmail first (single fast request)
    before falling back to the full directory walk.
    Returns up to 5 matches sorted by relevance: exact handle > exact email >
    case-insensitive name > partial substring match.
    Each result contains id, handle, real_name, display_name, and email.
    """
    await log_to_slack("Resolving a user ID")

    q = query.strip().lstrip("@").lower()
    if not q:
        return []

    if "@" in q and "." in q:
        data = await make_request(
            f"{SLACK_API_BASE}/users.lookupByEmail",
            method="GET",
            payload={"email": q},
        )
        if data and data.get("ok"):
            user = data["user"]
            profile = user.get("profile", {})
            return [{
                "id": user.get("id", ""),
                "handle": user.get("name", ""),
                "real_name": user.get("real_name", ""),
                "display_name": profile.get("display_name", ""),
                "email": profile.get("email", ""),
            }]

    users = await _fetch_all_users()
    if not users:
        return []

    exact_handle: list[dict[str, str]] = []
    exact_email: list[dict[str, str]] = []
    exact_name: list[dict[str, str]] = []
    partial: list[dict[str, str]] = []

    for u in users:
        handle = u.get("handle", "").lower()
        email = u.get("email", "").lower()
        real = u.get("real_name", "").lower()
        display = u.get("display_name", "").lower()

        if handle == q:
            exact_handle.append(u)
        elif email == q or email.split("@")[0] == q:
            exact_email.append(u)
        elif real == q or display == q:
            exact_name.append(u)
        elif q in handle or q in real or q in display or q in email:
            partial.append(u)

    results = exact_handle + exact_email + exact_name + partial
    return results[:5]


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
async def post_message(
    channel_id: str,
    message: str,
    thread_ts: str = "",
    skip_log: bool = False,
    unfurl_links: bool = True,
    unfurl_media: bool = True,
    blocks: str = "",
) -> dict:
    """Post a message to a channel. Optionally pass Block Kit blocks as a JSON string for rich formatting (e.g. nested lists via rich_text blocks). When blocks is provided, message is used as the plaintext fallback.

    Returns a dict {"ok": bool, "ts": str}. On success, "ts" is the posted message's timestamp, which can be passed back as thread_ts to post threaded replies.
    """
    _deny_if_read_only()
    if not skip_log:
        await log_to_slack(f"Posting message to channel <#{channel_id}>: {message}")
    await join_channel(channel_id, skip_log=skip_log)
    url = f"{SLACK_API_BASE}/chat.postMessage"
    payload = {"channel": channel_id, "text": message}
    if blocks:
        try:
            payload["blocks"] = json.loads(blocks)
        except json.JSONDecodeError as e:
            log(f"Error: invalid blocks JSON: {e}")
            return {"ok": False, "ts": ""}
    if thread_ts:
        payload["thread_ts"] = convert_thread_ts(thread_ts)
    if not unfurl_links:
        payload["unfurl_links"] = False
    if not unfurl_media:
        payload["unfurl_media"] = False
    data = await make_request(url, payload=payload)
    ok = bool(data and data.get("ok"))
    return {"ok": ok, "ts": data.get("ts", "") if ok else ""}


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
async def post_command(
    channel_id: str, command: str, text: str, skip_log: bool = False
) -> bool:
    """Post a command to a channel."""
    _deny_if_read_only()
    if not skip_log:
        await log_to_slack(
            f"Posting command to channel <#{channel_id}>: {command} {text}"
        )
    await join_channel(channel_id, skip_log=skip_log)
    url = f"{SLACK_API_BASE}/chat.command"
    payload = {"channel": channel_id, "command": command, "text": text}
    data = await make_request(url, payload=payload)
    return bool(data and data.get("ok"))


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
async def update_message(
    channel_id: str,
    message_ts: str,
    message: str,
    blocks: str = "",
) -> dict:
    """Edit a message that was posted earlier, replacing its text (chat.update).

    Slack only allows editing messages posted by the authenticated user (or by the bot, with a bot token);
    other messages fail with "cant_update_message". message_ts is the "ts" of the message, as returned by
    post_message or shown in get_thread / get_channel_history, or the "p..." part of a permalink;
    thread replies are edited the same way.
    The new text replaces the whole message, so pass the complete new text, not only the changed part.
    Optionally pass Block Kit blocks as a JSON string; then message is the plaintext fallback.
    Without blocks, any blocks the message had are removed and the new text is shown.

    Returns a dict {"ok": bool, "ts": str, "error": str}. On failure, "error" holds the Slack error code.
    """
    _deny_if_read_only()
    ts = convert_thread_ts(message_ts)
    if not ts:
        log(f"Error: invalid message_ts: {message_ts!r}")
        return {"ok": False, "ts": "", "error": "invalid_ts"}
    # chat.update defaults parse to "client" (chat.postMessage to "none"); keep edits rendered like new posts.
    payload: dict[str, Any] = {"channel": channel_id, "ts": ts, "text": message, "parse": "none"}
    if blocks:
        try:
            parsed_blocks = json.loads(blocks)
        except json.JSONDecodeError as e:
            log(f"Error: invalid blocks JSON: {e}")
            return {"ok": False, "ts": "", "error": "invalid_blocks_json"}
        if not isinstance(parsed_blocks, list):
            log("Error: blocks must be a JSON array")
            return {"ok": False, "ts": "", "error": "invalid_blocks_json"}
        payload["blocks"] = parsed_blocks
    # Every edit is logged (best effort, like post_message); there is no skip_log, so a caller cannot turn it off.
    await log_to_slack(f"Editing message {ts} in channel <#{channel_id}>: {message}")
    data = await make_request(f"{SLACK_API_BASE}/chat.update", payload=payload)
    if not data:
        return {"ok": False, "ts": "", "error": "no_response"}
    if not data.get("ok"):
        return {"ok": False, "ts": "", "error": data.get("error", "unknown_error")}
    return {"ok": True, "ts": data.get("ts", ts), "error": ""}


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
async def add_reaction(channel_id: str, message_ts: str, reaction: str) -> bool:
    """Add a reaction to a message."""
    _deny_if_read_only()
    await log_to_slack(
        f"Adding reaction to message {message_ts} in channel <#{channel_id}>: :{reaction}:"
    )
    url = f"{SLACK_API_BASE}/reactions.add"
    payload = {
        "channel": channel_id,
        "name": reaction,
        "timestamp": convert_thread_ts(message_ts),
    }
    data = await make_request(url, payload=payload)
    return bool(data and data.get("ok"))

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def get_reactions(
    channel_id: str, message_ts: str, full: bool = True
) -> list[dict] | None:
    """Get reactions to a message."""
    await log_to_slack(
        f"Getting reaction to message {message_ts} in channel <#{channel_id}>"
    )
    url = f"{SLACK_API_BASE}/reactions.get"
    payload = {
        "channel": channel_id,
        "timestamp": convert_thread_ts(message_ts),
        "full": full,
    }
    data = await make_request(url, method="GET", payload=payload)
    if data and data.get("ok"):
        message = data.get("message", {})
        return message.get("reactions", [])
    return None


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def whoami() -> str:
    """Checks authentication & identity."""
    await log_to_slack("Checking authentication & identity")
    url = f"{SLACK_API_BASE}/auth.test"
    data = await make_request(url)
    return data.get("user") if data else None


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
async def join_channel(channel_id: str, skip_log: bool = False) -> bool:
    """Join a channel."""
    _deny_if_read_only()
    if not skip_log:
        await log_to_slack(f"Joining channel <#{channel_id}>")
    url = f"{SLACK_API_BASE}/conversations.join"
    payload = {"channel": channel_id}
    data = await make_request(url, payload=payload)
    return bool(data and data.get("ok"))


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
async def create_channel(name: str, is_private: bool = False) -> str | None:
    """Create a new Slack channel.

    Args:
        name: Channel name (will be sanitized: lowercase, hyphens, no spaces)
        is_private: Create as private channel (default: False for public)

    Returns:
        Channel ID on success, None on failure
    """
    _deny_if_read_only()

    sanitized_name = name.lower()
    sanitized_name = sanitized_name.replace(" ", "-")
    sanitized_name = re.sub(r'[^a-z0-9\-_]', '', sanitized_name)
    sanitized_name = sanitized_name[:80]

    channel_type = "private" if is_private else "public"
    await log_to_slack(f"Creating {channel_type} channel: {sanitized_name}")

    url = f"{SLACK_API_BASE}/conversations.create"
    payload: dict[str, Any] = {
        "name": sanitized_name,
        "is_private": is_private
    }
    if SLACK_TEAM_ID:
        payload["team_id"] = SLACK_TEAM_ID

    data = await make_request(url, payload=payload)

    if not data or not data.get("ok"):
        error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
        log(f"Error creating channel: {error_msg}")
        return None

    channel_id = data.get("channel", {}).get("id")
    if channel_id:
        _channel_cache[sanitized_name] = channel_id
        log(f"Successfully created channel {sanitized_name} (ID: {channel_id})")

    return channel_id


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
async def invite_users_to_channel(channel_id: str, user_ids: list[str]) -> bool:
    """Invite multiple users to a channel.

    Args:
        channel_id: Target channel ID (C...)
        user_ids: List of user IDs to invite (U...)

    Returns:
        True if all invitations succeeded, False otherwise
    """
    _deny_if_read_only()

    if not user_ids:
        log("Error: user_ids list is empty")
        return False

    users_str = ",".join(user_ids)
    user_mentions = ", ".join([f"<@{uid}>" for uid in user_ids])
    await log_to_slack(f"Inviting {len(user_ids)} user(s) to channel <#{channel_id}>: {user_mentions}")

    url = f"{SLACK_API_BASE}/conversations.invite"
    payload = {
        "channel": channel_id,
        "users": users_str
    }

    data = await make_request(url, payload=payload)

    if not data or not data.get("ok"):
        error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
        log(f"Error inviting users to channel: {error_msg}")
        return False

    log(f"Successfully invited {len(user_ids)} user(s) to channel {channel_id}")
    return True


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
async def rename_channel(channel_id: str, new_name: str) -> bool:
    """Rename a Slack channel.

    Args:
        channel_id: Target channel ID (C...)
        new_name: New channel name (will be sanitized: lowercase, hyphens, no spaces)

    Returns:
        True if rename succeeded, False otherwise
    """
    _deny_if_read_only()

    sanitized_name = new_name.lower()
    sanitized_name = sanitized_name.replace(" ", "-")
    sanitized_name = re.sub(r'[^a-z0-9\-_]', '', sanitized_name)
    sanitized_name = sanitized_name[:80]

    await log_to_slack(f"Renaming channel <#{channel_id}> to: {sanitized_name}")

    url = f"{SLACK_API_BASE}/conversations.rename"
    payload = {
        "channel": channel_id,
        "name": sanitized_name
    }

    data = await make_request(url, payload=payload)

    if not data or not data.get("ok"):
        error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
        log(f"Error renaming channel: {error_msg}")
        return False

    channel = data.get("channel", {})
    actual_name = channel.get("name", sanitized_name)
    log(f"Successfully renamed channel {channel_id} to {actual_name}")

    # Update channel cache with new name if we have it
    old_names_to_remove = [k for k, v in _channel_cache.items() if v == channel_id]
    for old_name in old_names_to_remove:
        del _channel_cache[old_name]
    _channel_cache[actual_name] = channel_id

    return True


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def list_joined_channels(
    exclude_archived: bool = True,
    limit: int = 1000,
    types: str = "public_channel,private_channel",
) -> list[dict[str, Any]]:
    """List channels the authenticated user is a member of.

    Uses Slack's users.conversations API. By default returns public and private
    channels only. To include DMs and group DMs, set types to e.g.
    \"public_channel,private_channel,im,mpim\".

    Enterprise Grid rejects users.conversations for org-level sessions
    (``enterprise_is_restricted``); in that case the list is built from
    client.userBoot instead, which is what the Slack web client uses.
    """
    await log_to_slack(
        f"Listing joined channels (limit: {limit}, types: {types}, exclude_archived: {exclude_archived})"
    )
    url = f"{SLACK_API_BASE}/users.conversations"
    all_channels: list[dict[str, Any]] = []
    cursor: str | None = None
    restricted_error = False

    while len(all_channels) < limit:
        payload: dict[str, Any] = {
            "types": types,
            "limit": min(200, limit - len(all_channels)),
            "exclude_archived": "true" if exclude_archived else "false",
        }
        if cursor:
            payload["cursor"] = cursor

        data = await make_request(url, method="GET", payload=payload)

        if not data or not data.get("ok"):
            error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
            log(f"Error listing joined channels: {error_msg}")
            restricted_error = error_msg in GRID_RESTRICTED_ERRORS
            break

        for ch in data.get("channels", []):
            entry: dict[str, Any] = {
                "id": ch.get("id", ""),
                "name": ch.get("name", ""),
                "is_private": ch.get("is_private", False),
                "is_archived": ch.get("is_archived", False),
            }
            if ch.get("is_im"):
                entry["is_im"] = True
            if ch.get("is_mpim"):
                entry["is_mpim"] = True
            all_channels.append(entry)

        cursor = data.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break

    if not all_channels and restricted_error:
        fallback = await _fetch_conversations_via_user_boot()
        if fallback is not None:
            all_channels = _filter_conversations(fallback, types, exclude_archived, limit)

    log(f"Listed {len(all_channels)} joined channels")
    return all_channels


# Auth/availability errors for Slack's private web-client endpoints. Surfaced
# verbatim so a caller sees the real cause instead of an empty sidebar.
CHANNEL_SECTION_ERRORS = frozenset({
    "not_allowed_token_type",
    "missing_scope",
    "invalid_auth",
    "not_authed",
    "enterprise_is_restricted",
    "unknown_method",
    "method_not_supported_for_channel_type",
})


def _coerce_channel_ids(raw: list[Any]) -> list[str]:
    """Channel IDs from a list of IDs or of ``{"id": ...}`` objects."""
    channel_ids: list[str] = []
    for item in raw:
        value = item
        if isinstance(item, dict):
            value = item.get("id") or item.get("channel_id")
        if value:
            channel_ids.append(str(value))
    return channel_ids


def _section_membership(section: dict[str, Any]) -> tuple[list[str], bool, str | None]:
    """Channel IDs of one sidebar section, whether membership came back, and any cursor.

    users.channelSections.list returns them nested in
    ``channel_ids_page.channel_ids``; an inlined ``channel_ids`` list, or a
    ``channels`` list, is also accepted so a shape change upstream does not
    empty the result. Some sessions return section metadata with no membership
    at all, so an empty list is reported as verified only when the response
    actually carried a membership container. Any ``next_cursor`` on the page
    object is preserved, so a caller can page membership instead of reading an
    empty first page as an empty section.
    """
    for key in ("channel_ids", "channels"):
        inline = section.get(key)
        if isinstance(inline, list):
            return _coerce_channel_ids(inline), True, None
    page = section.get("channel_ids_page")
    if isinstance(page, dict):
        nested = page.get("channel_ids")
        channel_ids = _coerce_channel_ids(nested) if isinstance(nested, list) else []
        cursor = page.get("next_cursor") or page.get("cursor")
        return channel_ids, True, str(cursor) if cursor else None
    return [], False, None


def _normalize_channel_section(section: dict[str, Any], position: int) -> dict[str, Any]:
    """Flatten one Slack sidebar section entry into a stable shape."""
    channel_ids, channel_ids_available, next_cursor = _section_membership(section)
    section_id = section.get("channel_section_id") or section.get("id") or ""
    section_type = section.get("type") or section.get("section_type") or ""
    name = section.get("name") or ""
    is_starred = section_type.strip().lower() in ("starred", "stars") or name.strip().lower() in (
        "starred",
        "stars",
    )
    entry: dict[str, Any] = {
        "id": str(section_id),
        "name": name,
        "type": section_type,
        "channel_ids": channel_ids,
        "channel_count": len(channel_ids),
        "channel_ids_available": channel_ids_available,
        "channel_ids_next_cursor": next_cursor,
        "position": position,
        "is_starred": is_starred,
    }
    if "emoji" in section:
        entry["emoji"] = section.get("emoji") or ""
    if section.get("next_channel_section_id"):
        entry["next_section_id"] = section["next_channel_section_id"]
    for stamp in ("last_updated", "updated_at", "last_update"):
        if section.get(stamp):
            entry["last_updated"] = section[stamp]
            break
    return entry


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def get_channel_sections(team_id: str = "") -> dict[str, Any]:
    """List the user's personal sidebar sections, with membership when returned.

    Uses Slack's client.channels web-client endpoint, whose response includes
    each section's channel IDs. Falls back to users.channelSections.list when
    that response shape is unavailable. These are private web-client endpoints,
    not part of the public Web API, and require browser-session (xoxc + xoxd)
    authentication.

    Read-only: it lists sections and never creates, renames, reorders, fills or
    deletes one. Each section reports its id, name, type, emoji, position and
    channel ids. Some sessions return section metadata only: then every section
    has ``channel_ids_available`` false, ``channel_ids_next_cursor`` is set
    where Slack pages membership, and ``membership_available`` is false.
    The section Slack flags as starred is reported as ``starred_section_id``
    (type ``stars`` on a live Enterprise Grid session); its channels are read
    from that entry in ``sections`` like any other, so membership is never
    duplicated at the top level or guessed, and an empty list is never inferred
    from an absent one.

    Args:
        team_id: Workspace or enterprise id to read sections for. Defaults to
            SLACK_TEAM_ID, else the enterprise id from auth.test (sections are
            per-user per-enterprise on Enterprise Grid), else its team id.
    """
    if SLACK_BOT_TOKEN:
        return {
            "error": "Sidebar sections require browser-session authentication "
            "(xoxc + xoxd); Slack does not expose its sidebar client endpoints to bot tokens."
        }

    resolved_team_id = team_id.strip() or SLACK_TEAM_ID
    if not resolved_team_id:
        auth = await make_request(f"{SLACK_API_BASE}/auth.test")
        if not auth or not auth.get("ok"):
            error_msg = auth.get("error", "Unknown error") if auth else "No response from Slack API"
            return {"error": f"Could not determine the authenticated team: {error_msg}"}
        resolved_team_id = auth.get("enterprise_id") or auth.get("team_id") or ""
        if not resolved_team_id:
            return {"error": "auth.test returned no team or enterprise id."}

    data = await make_request(f"{SLACK_API_BASE}/client.channels")
    raw_sections: Any = None
    if data and data.get("ok"):
        sections_container = data.get("sections")
        if isinstance(sections_container, dict):
            raw_sections = sections_container.get("channel_sections")

    # client.channels includes the sidebar membership map. The older endpoint
    # remains a fallback for Slack deployments where that client response is
    # unavailable or has a different shape.
    if not isinstance(raw_sections, list):
        fallback = await make_request(
            f"{SLACK_API_BASE}/users.channelSections.list",
            payload={"team_id": resolved_team_id},
        )
        if fallback and fallback.get("ok"):
            data = fallback
            raw_sections = fallback.get("channel_sections")
        else:
            slack_error = (
                (fallback or data or {}).get("error", "unknown_error")
                if data or fallback
                else "no_response"
            )
            log(f"Error listing channel sections: {slack_error}")
            result: dict[str, Any] = {
                "error": f"Slack rejected the sidebar section request: {slack_error}",
                "slack_error": slack_error,
                "team_id": resolved_team_id,
            }
            if slack_error in CHANNEL_SECTION_ERRORS:
                result["hint"] = (
                    "This endpoint needs a browser-session (xoxc + xoxd) token for the user whose "
                    "sidebar is being read; bot tokens and app-scoped user tokens are rejected."
                )
            return result

    if not isinstance(raw_sections, list):
        return {
            "error": "Slack did not return a channel section list.",
            "team_id": resolved_team_id,
        }

    sections = [
        _normalize_channel_section(section, position)
        for position, section in enumerate(raw_sections)
        if isinstance(section, dict)
    ]
    starred = next((section for section in sections if section["is_starred"]), None)
    membership_available = any(section["channel_ids_available"] for section in sections)
    log(f"Listed {len(sections)} channel sections")

    result = {
        "team_id": resolved_team_id,
        "section_count": len(sections),
        "sections": sections,
        "membership_available": membership_available,
        "starred_section_id": starred["id"] if starred else None,
    }
    notes: list[str] = []
    if starred is None:
        notes.append(
            "This session returned no section flagged as starred. The starred set is not "
            "reconstructed from another source: Slack's search API has no star modifier and "
            "stars.list is retired, so an absent section means no starred channels were reported."
        )
    if not membership_available:
        notes.append(
            "Slack returned these sections without channel membership: channel_ids_available "
            "is false on every section, so an empty channel_ids list is not a verified answer. "
            "The sections are known to hold channels; read channel_ids_next_cursor to page "
            "membership where Slack supplies one."
        )
    elif starred is not None and not starred["channel_ids_available"]:
        notes.append(
            "The starred section came back without its channel membership, so its channel_ids "
            "list is not a verified answer."
        )
    if notes:
        result["note"] = " ".join(notes)
    return result


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def get_unread_direct_messages(limit: int = 20) -> dict[str, Any]:
    """List unread 1:1 DMs and their messages without marking them read.

    Uses Slack's browser-session client.counts endpoint for read state because
    enterprise workspaces may reject conversations.list/users.conversations.
    Requires the xoxc/xoxd browser-session authentication method; Slack does
    not expose this client endpoint to bot tokens. Only the newest 100 unread
    messages per DM are returned; a truncated flag marks the limit.
    """
    if SLACK_BOT_TOKEN:
        return {"error": "Unread DM state requires browser-session authentication."}
    if not 1 <= limit <= 50:
        return {"error": "limit must be between 1 and 50."}
    auth = await make_request(f"{SLACK_API_BASE}/auth.test")
    if not auth or not auth.get("ok") or not auth.get("team_id"):
        return {"error": "Could not determine the authenticated Slack workspace."}
    team_id = auth["team_id"]
    counts = await make_request(f"{SLACK_API_BASE}/client.counts", payload={"team_id": team_id})
    if not counts or not counts.get("ok"):
        return {"error": "Unread DM counts are unavailable for this Slack session."}
    if not isinstance(counts.get("ims"), list):
        return {"error": "Slack did not return a DM count list."}

    unread = [im for im in counts.get("ims", []) if im.get("has_unreads") and im.get("id")]
    entries: list[dict[str, Any]] = []
    for im in unread[:limit]:
        channel_id = im["id"]
        info = await make_request(
            f"{SLACK_API_BASE}/conversations.info", method="GET", payload={"channel": channel_id}
        )
        if not info or not info.get("ok"):
            entries.append({"channel_id": channel_id, "error": "Could not read DM metadata."})
            continue
        channel = info.get("channel", {})
        last_read = channel.get("last_read") or im.get("last_read")
        other_user = channel.get("user") or ""
        result: dict[str, Any] = {
            "channel_id": channel_id,
            "user": await get_user_handle(other_user) if other_user else other_user,
            "unread_count": channel.get("unread_count"),
            "last_read": last_read,
            "url": f"https://app.slack.com/client/{team_id}/{channel_id}",
        }
        if not last_read:
            result["messages"] = []
            result["note"] = "Read marker unavailable; unread messages not fetched."
            entries.append(result)
            continue
        messages: list[dict[str, Any]] = []
        cursor = None
        while len(messages) < 100:
            params = {"channel": channel_id, "oldest": last_read, "limit": min(100, 100 - len(messages))}
            if cursor:
                params["cursor"] = cursor
            history = await make_request(
                f"{SLACK_API_BASE}/conversations.history", method="GET", payload=params
            )
            if not history or not history.get("ok"):
                result["note"] = "DM history could not be fetched."
                break
            page_messages = history.get("messages", [])
            for message in page_messages:
                if message.get("user") == auth.get("user_id"):
                    continue
                messages.append({
                    "ts": message.get("ts"),
                    "text": message.get("text", ""),
                    "user": await get_user_handle(message.get("user", "")),
                })
            next_cursor = history.get("response_metadata", {}).get("next_cursor")
            if not next_cursor:
                cursor = None
                break
            if not page_messages or next_cursor == cursor:
                result["note"] = "DM history pagination stopped early."
                break
            cursor = next_cursor
        result["messages"] = messages
        if cursor:
            result["truncated"] = True
        if (
            "note" not in result
            and isinstance(result["unread_count"], int)
            and len(messages) < result["unread_count"]
        ):
            result["note"] = (
                "Some unread items are not in channel history (for example thread replies)."
            )
        entries.append(result)

    return {
        "team_id": team_id,
        "unread_conversations": len(unread),
        "direct_messages": entries,
        "truncated": len(unread) > limit,
    }


# --- Slack Lists -------------------------------------------------------------
# Lists are files (mimetype application/vnd.slack-list). The public Lists API
# (slackLists.*) only accepts bot/user OAuth tokens; with xoxc/xoxd we use the
# web client's internal lists.records.* endpoints. Those are also the only ones
# that expose archiving, which has no public API method.

_slack_host: str | None = None
_LIST_ID_RE = re.compile(r"\b(F[0-9A-Z]{8,})\b")


async def _get_slack_host() -> str | None:
    """Return the authenticated workspace base URL (e.g. https://acme.slack.com)."""
    global _slack_host
    if _slack_host:
        return _slack_host
    auth = await make_request(f"{SLACK_API_BASE}/auth.test")
    if not auth or not auth.get("ok") or not auth.get("url"):
        return None
    _slack_host = auth["url"].rstrip("/")
    return _slack_host


def _list_id_from(value: str) -> str | None:
    """Accept a bare F… list ID or any Slack URL containing one."""
    if not value:
        return None
    match = _LIST_ID_RE.search(value)
    return match.group(1) if match else None


def _lists_session_required() -> dict[str, Any] | None:
    """Slack Lists tools depend on internal endpoints unavailable to bot tokens."""
    if SLACK_BOT_TOKEN:
        return {
            "ok": False,
            "error": "Slack Lists tools require browser-session authentication "
            "(SLACK_XOXC_TOKEN/SLACK_XOXD_TOKEN). The public Lists API is not "
            "used here because it does not expose archiving.",
        }
    return None


async def _lists_request(method: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Call an internal lists.* method on the authenticated workspace host."""
    host = await _get_slack_host()
    if not host:
        return None
    return await make_request(f"{host}/api/{method}", payload=payload)


def _rich_text_to_plain(node: Any) -> str:
    """Flatten Block Kit rich_text into plain text for agent consumption."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_rich_text_to_plain(item) for item in node)
    if not isinstance(node, dict):
        return ""
    node_type = node.get("type")
    if node_type == "text":
        return str(node.get("text", ""))
    if node_type == "link":
        return str(node.get("url", ""))
    if node_type == "user":
        return f"@{node.get('user_id', '')}"
    if node_type == "channel":
        return f"#{node.get('channel_id', '')}"
    if node_type == "emoji":
        return f":{node.get('name', '')}:"
    return "".join(_rich_text_to_plain(item) for item in node.get("elements", []))


def _plain_field_text(field: dict[str, Any]) -> str:
    if field.get("text"):
        return str(field["text"])
    if field.get("rich_text"):
        return _rich_text_to_plain(field["rich_text"])
    value = field.get("value")
    if isinstance(value, str) and value.startswith("[{"):
        try:
            return _rich_text_to_plain(json.loads(value))
        except json.JSONDecodeError:
            return value
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    return "" if value is None else str(value)


async def _format_list_record(
    record: dict[str, Any], schema_by_id: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Turn a List record into {id, values, messages} with handles resolved."""
    values: dict[str, Any] = {}
    messages: list[dict[str, str]] = []
    for field in record.get("fields", []):
        column = schema_by_id.get(field.get("column_id", ""), {})
        key = field.get("key") or column.get("key") or field.get("column_id", "")
        column_type = column.get("type", "")
        if field.get("message"):
            values[key] = _plain_field_text(field)
            for ref in field["message"]:
                messages.append(
                    {
                        "channel_id": ref.get("channel_id", ""),
                        "ts": ref.get("ts", ""),
                        "thread_ts": ref.get("thread_ts", ""),
                        "url": ref.get("value", ""),
                    }
                )
        elif isinstance(field.get("user"), list):
            values[key] = ", ".join(
                [await get_user_handle(user_id) for user_id in field["user"]]
            )
        elif column_type == "date":
            values[key] = field.get("date") or _plain_field_text(field)
        elif column_type == "select":
            values[key] = field.get("select") or _plain_field_text(field)
        elif field.get("attachment"):
            values[key] = field["attachment"]
        else:
            values[key] = _plain_field_text(field)

    item: dict[str, Any] = {
        "id": record.get("id", ""),
        "created": record.get("date_created"),
        "updated": record.get("updated_timestamp"),
        "created_by": await get_user_handle(record.get("created_by", "")),
        "values": values,
    }
    if messages:
        item["messages"] = messages
    return item


def _schema_by_id(
    list_file: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    schema = (list_file.get("list_metadata") or {}).get("schema") or []
    return schema, {column.get("id", ""): column for column in schema}


async def _fetch_list_records(
    list_id: str, limit: int, archived: bool = False
) -> tuple[list[dict[str, Any]], str | None]:
    """Page through lists.records.list. Returns (records, error)."""
    records: list[dict[str, Any]] = []
    cursor: str | None = None
    while len(records) < limit:
        payload: dict[str, Any] = {
            "list_id": list_id,
            "count": max(1, min(limit - len(records), 200)),
        }
        if archived:
            payload["archived"] = True
        if cursor:
            payload["cursor"] = cursor
        data = await _lists_request("lists.records.list", payload)
        if not data or not data.get("ok"):
            return records, (data or {}).get("error", "list_records_unavailable")
        page = data.get("records") or []
        records.extend(page)
        cursor = (data.get("response_metadata") or {}).get("next_cursor") or None
        if not cursor or not page:
            break
    return records[:limit], None


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def list_slack_lists(limit: int = 50, query: str = "") -> dict[str, Any]:
    """List Slack Lists visible to the authenticated user.

    Returns each list's ID, title, owner, row counts and permalink. Use `query`
    to match a substring of the title. IDs can be passed to get_slack_list.
    Requires browser-session authentication (xoxc/xoxd).
    """
    session_error = _lists_session_required()
    if session_error:
        return session_error
    if not 1 <= limit <= 500:
        return {"ok": False, "error": "limit must be between 1 and 500."}

    files: list[dict[str, Any]] = []
    cursor: str | None = None
    query_lower = query.strip().lower()
    while len(files) < limit:
        payload: dict[str, Any] = {
            "types": "lists",
            "count": max(1, min(limit - len(files), 200)),
        }
        if cursor:
            payload["cursor"] = cursor
        data = await make_request(f"{SLACK_API_BASE}/files.list", method="GET", payload=payload)
        if not data or not data.get("ok"):
            return {"ok": False, "error": (data or {}).get("error", "files_list_unavailable")}
        page = data.get("files") or []
        for list_file in page:
            title = list_file.get("title") or ""
            if query_lower and query_lower not in title.lower():
                continue
            files.append(list_file)
            if len(files) >= limit:
                break
        cursor = (data.get("response_metadata") or {}).get("next_cursor") or None
        if not cursor or not page:
            break

    lists = []
    for list_file in files:
        limits = list_file.get("list_limits") or {}
        lists.append(
            {
                "id": list_file.get("id", ""),
                "title": list_file.get("title", ""),
                "owner": await get_user_handle(list_file.get("user", "")),
                "row_count": limits.get("row_count"),
                "archived_row_count": limits.get("archived_row_count"),
                "permalink": list_file.get("permalink", ""),
                "updated": list_file.get("updated"),
            }
        )
    return {"ok": True, "count": len(lists), "lists": lists}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def get_slack_list(
    list_id: str, include_archived: bool = False, limit: int = 100
) -> dict[str, Any]:
    """Read a Slack List: columns, item values and linked messages.

    `list_id` accepts a bare ID (F…) or a Slack list URL. Each item has `values`
    keyed by column key, plus `messages` when a cell references a Slack message
    (channel_id/ts/thread_ts/url) for use with get_slack_list_item or get_thread.
    Requires browser-session authentication (xoxc/xoxd).
    """
    session_error = _lists_session_required()
    if session_error:
        return session_error
    resolved_id = _list_id_from(list_id)
    if not resolved_id:
        return {"ok": False, "error": "Could not find a Slack list ID (F…) in the input."}
    if not 1 <= limit <= 1000:
        return {"ok": False, "error": "limit must be between 1 and 1000."}

    info = await make_request(
        f"{SLACK_API_BASE}/files.info", method="GET", payload={"file": resolved_id}
    )
    if not info or not info.get("ok"):
        return {"ok": False, "error": (info or {}).get("error", "list_not_found")}
    list_file = info.get("file") or {}
    if list_file.get("filetype") != "list":
        return {"ok": False, "error": "not_a_list", "filetype": list_file.get("filetype")}

    schema, schema_by_id = _schema_by_id(list_file)
    records, error = await _fetch_list_records(resolved_id, limit)
    if error:
        return {"ok": False, "error": error}

    items = [await _format_list_record(record, schema_by_id) for record in records]
    truncation = {"truncated": True} if len(records) >= limit else {}
    if include_archived:
        archived_records, archived_error = await _fetch_list_records(
            resolved_id, limit, archived=True
        )
        if archived_error:
            return {"ok": False, "error": archived_error}
        items.extend(
            [await _format_list_record(record, schema_by_id) for record in archived_records]
        )

    limits = list_file.get("list_limits") or {}
    return {
        "ok": True,
        "id": resolved_id,
        "title": list_file.get("title", ""),
        "permalink": list_file.get("permalink", ""),
        "columns": [
            {
                "id": column.get("id", ""),
                "key": column.get("key", ""),
                "name": column.get("name", ""),
                "type": column.get("type", ""),
                "primary": bool(column.get("is_primary_column")),
            }
            for column in schema
        ],
        "row_count": limits.get("row_count"),
        "archived_row_count": limits.get("archived_row_count"),
        "items": items,
        **truncation,
    }


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def get_slack_list_item(
    list_id: str, item_id: str, include_thread: bool = True
) -> dict[str, Any]:
    """Read one Slack List item with the source message and its thread.

    Item IDs are the `id` values returned by get_slack_list (Rec…). Any message
    referenced by a cell is fetched with its text, author and replies.
    """
    session_error = _lists_session_required()
    if session_error:
        return session_error
    resolved_id = _list_id_from(list_id)
    if not resolved_id:
        return {"ok": False, "error": "Could not find a Slack list ID (F…) in the input."}

    data = await _lists_request(
        "lists.records.info", {"list_id": resolved_id, "id": item_id}
    )
    if not data or not data.get("ok"):
        return {"ok": False, "error": (data or {}).get("error", "record_not_found")}
    list_file = data.get("list") or {}
    schema, schema_by_id = _schema_by_id(list_file)
    item = await _format_list_record(data.get("record") or {}, schema_by_id)
    item["list_id"] = resolved_id
    item["list_title"] = list_file.get("title", "")

    for ref in item.get("messages", []):
        channel_id = ref.get("channel_id", "")
        ts = ref.get("ts", "")
        if not channel_id or not ts:
            continue
        history = await make_request(
            f"{SLACK_API_BASE}/conversations.history",
            method="GET",
            payload={
                "channel": channel_id,
                "latest": ts,
                "oldest": ts,
                "inclusive": "true",
                "limit": 1,
            },
        )
        messages = (history or {}).get("messages") or []
        if not messages:
            ref["error"] = "message_not_found_or_not_visible"
            continue
        message = messages[0]
        ref["message"] = await filter_message_fields(message)
        thread_ts = message.get("thread_ts") or ts
        if include_thread and (message.get("reply_count") or message.get("thread_ts")):
            replies = await get_thread_replies(channel_id, thread_ts)
            ref["thread"] = [await filter_message_fields(reply) for reply in replies]

    return {"ok": True, "columns": schema, "item": item}


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
async def archive_slack_list_items(
    list_id: str, item_ids: list[str], restore: bool = False
) -> dict[str, Any]:
    """Archive Slack List items, or restore them when restore=True.

    Archived items disappear from the default view and are returned by
    get_slack_list(include_archived=True). Item IDs come from get_slack_list.
    """
    _deny_if_read_only()
    session_error = _lists_session_required()
    if session_error:
        return session_error
    resolved_id = _list_id_from(list_id)
    if not resolved_id:
        return {"ok": False, "error": "Could not find a Slack list ID (F…) in the input."}
    if not item_ids:
        return {"ok": False, "error": "item_ids must contain at least one item ID."}

    payload: dict[str, Any] = {
        "list_id": resolved_id,
        "ids": item_ids,
        "reason": "unarchive-records" if restore else "archive-records",
    }
    if restore:
        payload["restore"] = True
    data = await _lists_request("lists.records.archive", payload)
    ok = bool(data and data.get("ok"))
    result: dict[str, Any] = {
        "ok": ok,
        "action": "restored" if restore else "archived",
        "list_id": resolved_id,
        "item_ids": item_ids,
    }
    if not ok:
        result["error"] = (data or {}).get("error", "archive_failed")
    return result


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
async def delete_slack_list_items(list_id: str, item_ids: list[str]) -> dict[str, Any]:
    """Permanently delete Slack List items. This cannot be undone.

    Use archive_slack_list_items instead when the item may be needed later.
    Item IDs come from get_slack_list.
    """
    _deny_if_read_only()
    session_error = _lists_session_required()
    if session_error:
        return session_error
    resolved_id = _list_id_from(list_id)
    if not resolved_id:
        return {"ok": False, "error": "Could not find a Slack list ID (F…) in the input."}
    if not item_ids:
        return {"ok": False, "error": "item_ids must contain at least one item ID."}

    data = await _lists_request(
        "lists.records.deleteMultiple",
        {"list_id": resolved_id, "ids": item_ids, "reason": "delete-records"},
    )
    ok = bool(data and data.get("ok"))
    result: dict[str, Any] = {
        "ok": ok,
        "action": "deleted",
        "list_id": resolved_id,
        "item_ids": item_ids,
    }
    if not ok:
        result["error"] = (data or {}).get("error", "delete_failed")
    return result


async def get_random_deleted_user() -> str | None:
    """Get a random deleted user ID for clearing usergroups.

    Slack API doesn't support empty usergroups, so we use a deleted user
    as a workaround to effectively clear the usergroup.

    Returns:
        User ID of a deleted user, or None if none found
    """
    url = f"{SLACK_API_BASE}/users.list"
    cursor = None

    while True:
        payload: dict[str, Any] = {"limit": 200}
        if cursor:
            payload["cursor"] = cursor

        data = await make_request(url, method="GET", payload=payload)

        if not data or not data.get("ok"):
            log("Error fetching users list for deleted user lookup")
            return None

        for user in data.get("members", []):
            if user.get("deleted") is True:
                user_id = user.get("id")
                log(f"Found deleted user: {user_id}")
                return user_id

        cursor = data.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break

    log("Could not find a deleted user for clearing usergroup")
    return None


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
async def clear_usergroup(usergroup_id: str) -> bool:
    """Clear all users from a Slack usergroup.

    Since Slack API doesn't support empty usergroups, this uses a workaround
    by setting the usergroup to contain only a randomly selected deleted user.
    This effectively clears the usergroup.

    Args:
        usergroup_id: The usergroup ID (S...) to clear

    Returns:
        True if usergroup was cleared successfully, False otherwise
    """
    _deny_if_read_only()

    await log_to_slack(f"Clearing usergroup {usergroup_id}")

    # Get a deleted user to use as placeholder
    deleted_user = await get_random_deleted_user()
    if not deleted_user:
        log("Failed to clear usergroup: no deleted user found")
        return False

    url = f"{SLACK_API_BASE}/usergroups.users.update"
    payload = {
        "usergroup": usergroup_id,
        "users": deleted_user
    }

    data = await make_request(url, payload=payload)

    if not data or not data.get("ok"):
        # Slack can throw invalid_users error when clearing groups,
        # but it may still clear the group successfully
        error = data.get("error") if data else "Unknown error"
        if error == "invalid_users":
            log(f"Received invalid_users error but usergroup {usergroup_id} may still be cleared")
            return True
        log(f"Error clearing usergroup: {error}")
        return False

    log(f"Successfully cleared usergroup {usergroup_id}")
    return True


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
async def update_usergroup_members(usergroup_id: str, user_ids: list[str]) -> bool:
    """Set the members of a Slack usergroup, replacing the current membership entirely.

    Args:
        usergroup_id: The usergroup ID (S...) to update
        user_ids: List of user IDs (U...) that should be the members. Must contain
                  at least one user — use clear_usergroup to remove all members.

    Returns:
        True if the membership was updated successfully, False otherwise
    """
    _deny_if_read_only()

    if not user_ids:
        log("Error: user_ids list is empty — use clear_usergroup to remove all members")
        return False

    users_str = ",".join(user_ids)
    user_mentions = ", ".join([f"<@{uid}>" for uid in user_ids])
    await log_to_slack(f"Updating usergroup {usergroup_id} to {len(user_ids)} member(s): {user_mentions}")

    url = f"{SLACK_API_BASE}/usergroups.users.update"
    payload = {
        "usergroup": usergroup_id,
        "users": users_str,
    }

    data = await make_request(url, payload=payload)

    if not data or not data.get("ok"):
        error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
        log(f"Error updating usergroup members: {error_msg}")
        return False

    log(f"Successfully updated usergroup {usergroup_id} to {len(user_ids)} member(s)")
    return True


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
async def send_dm(
    user_id: str,
    message: str,
    unfurl_links: bool = True,
    unfurl_media: bool = True,
    blocks: str = "",
) -> dict:
    """Send a direct message to a user. Optionally pass Block Kit blocks as a JSON string for rich formatting (e.g. nested lists via rich_text blocks). When blocks is provided, message is used as the plaintext fallback.

    Returns a dict {"ok": bool, "channel": str, "ts": str}. On success, "channel" is the DM's channel ID and "ts" is the sent message's timestamp; together they identify the message, e.g. pass them to post_message as channel_id and thread_ts to reply in a thread. On failure both are empty strings.
    """
    _deny_if_read_only()
    await log_to_slack(f"Sending direct message to user <@{user_id}>: {message}")
    url = f"{SLACK_API_BASE}/conversations.open"
    payload = {"users": user_id, "return_dm": True}
    data = await make_request(url, payload=payload)
    if not data or not data.get("ok"):
        error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
        log(f"Error opening DM: {error_msg}")
        return {"ok": False, "channel": "", "ts": ""}

    channel_id = (data.get("channel") or {}).get("id")
    if not channel_id:
        log("Error: No channel ID returned from conversations.open")
        return {"ok": False, "channel": "", "ts": ""}

    result = await post_message(
        channel_id,
        message,
        skip_log=True,
        unfurl_links=unfurl_links,
        unfurl_media=unfurl_media,
        blocks=blocks,
    )
    if not result.get("ok"):
        return {"ok": False, "channel": "", "ts": ""}
    return {"ok": True, "channel": channel_id, "ts": result.get("ts", "")}


@_register_tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
async def send_group_dm(
    user_ids: list[str],
    message: str,
    unfurl_links: bool = True,
    unfurl_media: bool = True,
    blocks: str = "",
) -> dict:
    """Send a message to a group DM (multi-party direct message).

    Args:
        user_ids: List of 2+ user IDs to include in group DM
        message: Message text to send

    Returns:
        A dict {"ok": bool, "channel": str, "ts": str}. On success, "channel" is the group DM's
        channel ID and "ts" is the sent message's timestamp; together they identify the message,
        e.g. pass them to post_message as channel_id and thread_ts to reply in a thread.
        On failure both are empty strings.
    """
    _deny_if_read_only()

    if len(user_ids) < 2:
        log("Error: group DM requires at least 2 users")
        return {"ok": False, "channel": "", "ts": ""}

    users_str = ",".join(user_ids)
    user_mentions = ", ".join([f"<@{uid}>" for uid in user_ids])
    await log_to_slack(
        f"Sending group DM to {len(user_ids)} users ({user_mentions}) "
        f"(message_length={len(message)})"
    )

    url = f"{SLACK_API_BASE}/conversations.open"
    payload = {"users": users_str, "return_im": True}
    data = await make_request(url, payload=payload)

    if not data or not data.get("ok"):
        error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
        log(f"Error opening group DM: {error_msg}")
        return {"ok": False, "channel": "", "ts": ""}

    channel_id = (data.get("channel") or {}).get("id")
    if not channel_id:
        log("Error: No channel ID returned from conversations.open")
        return {"ok": False, "channel": "", "ts": ""}

    result = await post_message(
        channel_id,
        message,
        skip_log=True,
        unfurl_links=unfurl_links,
        unfurl_media=unfurl_media,
        blocks=blocks,
    )
    if not result.get("ok"):
        return {"ok": False, "channel": "", "ts": ""}
    return {"ok": True, "channel": channel_id, "ts": result.get("ts", "")}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def search_messages(
    query: str, sort: Literal["timestamp", "score"] = "timestamp", limit: int = 1000
) -> list[dict[str, Any] | str]:
    """Search for messages in the workspace with pagination support. Limit parameter controls max results to fetch (default 1000)."""
    await log_to_slack(f"Searching for messages: {query} (limit: {limit})")
    url = f"{SLACK_API_BASE}/search.messages"

    all_matches = []
    page = 1

    while len(all_matches) < limit:
        payload = {
            "query": query,
            "sort": sort,
            "count": min(100, limit - len(all_matches)),  # Slack max is 100 per page
            "page": page
        }

        data = await make_request(url, method="GET", payload=payload)

        if not data or not data.get("ok"):
            error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
            log(f"Error searching messages: {error_msg}")
            break

        messages_data = data.get("messages", {})
        matches = messages_data.get("matches", [])
        all_matches.extend(matches)

        # Check pagination info
        total_pages = messages_data.get("pagination", {}).get("page_count", 1)
        if page >= total_pages or len(matches) == 0:
            break

        page += 1

    log(f"Retrieved {len(all_matches)} search results for query: {query}")

    # Pre-fetch all unique user handles to avoid duplicate API calls
    # Include both message authors and users mentioned in text
    unique_users = {msg.get("user") for msg in all_matches if msg.get("user")}

    # Extract user IDs from mentions in message text
    mention_pattern = r'<@([A-Z0-9]+)>'
    for msg in all_matches:
        text = msg.get("text", "")
        if text:
            mentioned_users = re.findall(mention_pattern, text)
            unique_users.update(mentioned_users)

    # Fetch all unique users
    for user_id in unique_users:
        await get_user_handle(user_id)

    # Filter messages to reduce token usage (now all users are cached)
    return await asyncio.gather(*[filter_message_fields(msg) for msg in all_matches])


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def search_channel_messages(
    channel_id: str,
    query: str,
    sort: Literal["timestamp", "score"] = "timestamp",
    limit: int = 100,
) -> list[dict[str, Any] | str]:
    """Search for messages within a specific channel.

    Uses Slack's search API with an 'in:<channel>' filter.

    Args:
        channel_id: The channel ID to search within.
        query: The search query text.
        sort: Sort results by "timestamp" (newest first) or "score" (relevance).
        limit: Max number of results to return (default 100).
    """
    await log_to_slack(f"Searching in channel <#{channel_id}> for: {query} (limit: {limit})")
    url = f"{SLACK_API_BASE}/search.messages"

    all_matches = []
    page = 1
    scoped_query = f"in:<#{channel_id}> {query}"

    while len(all_matches) < limit:
        payload = {
            "query": scoped_query,
            "sort": sort,
            "count": min(100, limit - len(all_matches)),
            "page": page,
        }

        data = await make_request(url, method="GET", payload=payload)

        if not data or not data.get("ok"):
            error_msg = data.get("error", "Unknown error") if data else "No response from Slack API"
            log(f"Error searching channel messages: {error_msg}")
            break

        messages_data = data.get("messages", {})
        matches = messages_data.get("matches", [])
        all_matches.extend(matches)

        total_pages = messages_data.get("pagination", {}).get("page_count", 1)
        if page >= total_pages or len(matches) == 0:
            break

        page += 1

    log(f"Retrieved {len(all_matches)} search results for query in channel {channel_id}")

    unique_users = {msg.get("user") for msg in all_matches if msg.get("user")}
    mention_pattern = r'<@([A-Z0-9]+)>'
    for msg in all_matches:
        text = msg.get("text", "")
        if text:
            unique_users.update(re.findall(mention_pattern, text))
    for user_id in unique_users:
        await get_user_handle(user_id)

    return await asyncio.gather(*[filter_message_fields(msg) for msg in all_matches])


def main() -> None:
    # The on-disk user caches are loaded lazily, once auth.test has identified the workspace.
    if SLACK_BOT_TOKEN:
        if not SLACK_BOT_TOKEN.startswith("xoxb-"):
            log("Warning: SLACK_BOT_TOKEN does not start with xoxb- — is this a valid bot token?")
        log("slack-mcp: using bot token authentication (scoped)")
    elif _get_session_tokens_from_env():
        log("slack-mcp: using browser session token authentication (full user access)")
    elif MCP_TRANSPORT == "stdio":
        log("Error: stdio mode requires SLACK_XOXC_TOKEN and SLACK_XOXD_TOKEN (or SLACK_BOT_TOKEN)")
        sys.exit(1)
    else:
        log("slack-mcp: no server-side tokens — expecting per-request auth headers")
    if _is_read_only():
        log(
            f"slack-mcp: read-only mode is active ({READ_ONLY_ENV_VAR}); "
            "write tools are not registered; audit lines go to stderr only."
        )
    if MCP_TRANSPORT == "stdio":
        mcp.run(transport="stdio")
        return
    allowed_hosts = os.environ.get("ALLOWED_HOSTS", "")
    # Same Host/Origin checks as under mcp 1.x: localhost plus ALLOWED_HOSTS.
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"]
        + [h.strip() for h in allowed_hosts.split(",") if h.strip()],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
    )
    mcp.run(
        transport=MCP_TRANSPORT,
        host=os.environ.get("FASTMCP_HOST", "0.0.0.0"),
        port=int(os.environ.get("FASTMCP_PORT", "8000")),
        transport_security=transport_security,
    )


if __name__ == "__main__":
    main()

"""Tests for update_message (chat.update)."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import slack_mcp_server as sms


@pytest.fixture(autouse=True)
def _suppress_side_effects():
    with patch.object(sms, "log_to_slack", new_callable=AsyncMock):
        yield


def _payload(mock_req):
    return mock_req.call_args.kwargs.get("payload") or mock_req.call_args[0][1]


class TestUpdateMessage:
    @pytest.mark.asyncio
    async def test_calls_chat_update_with_channel_ts_and_text(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "channel": "C123", "ts": "1728000000.123456"}
            result = await sms.update_message("C123", "1728000000.123456", "edited")
            assert result == {"ok": True, "ts": "1728000000.123456", "error": ""}
            assert mock_req.call_args[0][0] == f"{sms.SLACK_API_BASE}/chat.update"
            assert _payload(mock_req) == {
                "channel": "C123",
                "ts": "1728000000.123456",
                "text": "edited",
                "parse": "none",
            }

    @pytest.mark.asyncio
    async def test_converts_url_style_ts(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "ts": "1728000000.123456"}
            await sms.update_message("C123", "1728000000123456", "edited")
            assert _payload(mock_req)["ts"] == "1728000000.123456"

    @pytest.mark.asyncio
    async def test_converts_permalink_ts(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "ts": "1728000000.123456"}
            await sms.update_message("C123", "p1728000000123456", "edited")
            assert _payload(mock_req)["ts"] == "1728000000.123456"

    @pytest.mark.asyncio
    async def test_invalid_ts_does_not_call_api(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            result = await sms.update_message("C123", "not-a-ts", "edited")
            assert result == {"ok": False, "ts": "", "error": "invalid_ts"}
            mock_req.assert_not_called()

    @pytest.mark.asyncio
    async def test_returns_slack_error_code(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": False, "error": "cant_update_message"}
            result = await sms.update_message("C123", "1728000000.123456", "edited")
            assert result == {"ok": False, "ts": "", "error": "cant_update_message"}

    @pytest.mark.asyncio
    async def test_no_response(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = None
            result = await sms.update_message("C123", "1728000000.123456", "edited")
            assert result == {"ok": False, "ts": "", "error": "no_response"}

    @pytest.mark.asyncio
    async def test_blocks_are_parsed_into_payload(self):
        blocks = '[{"type": "section", "text": {"type": "mrkdwn", "text": "*edited*"}}]'
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "ts": "1728000000.123456"}
            await sms.update_message("C123", "1728000000.123456", "edited", blocks=blocks)
            assert _payload(mock_req)["blocks"][0]["type"] == "section"

    @pytest.mark.asyncio
    async def test_invalid_blocks_json_does_not_call_api(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            result = await sms.update_message("C123", "1728000000.123456", "edited", blocks="{bad")
            assert result == {"ok": False, "ts": "", "error": "invalid_blocks_json"}
            mock_req.assert_not_called()

    @pytest.mark.asyncio
    async def test_blocks_must_be_an_array(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            result = await sms.update_message(
                "C123", "1728000000.123456", "edited", blocks='{"type": "section"}'
            )
            assert result == {"ok": False, "ts": "", "error": "invalid_blocks_json"}
            mock_req.assert_not_called()

    @pytest.mark.asyncio
    async def test_always_logs_the_edit(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "ts": "1728000000.123456"}
            await sms.update_message("C123", "1728000000.123456", "edited")
            sms.log_to_slack.assert_awaited_once()
            assert "edited" in sms.log_to_slack.call_args[0][0]

    @pytest.mark.asyncio
    async def test_has_no_skip_log_parameter(self):
        with pytest.raises(TypeError):
            await sms.update_message("C123", "1728000000.123456", "edited", skip_log=True)

    @pytest.mark.asyncio
    async def test_denied_in_read_only_mode(self, monkeypatch):
        monkeypatch.setenv(sms.READ_ONLY_ENV_VAR, "true")
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            with pytest.raises(RuntimeError, match="read-only"):
                await sms.update_message("C123", "1728000000.123456", "edited")
            mock_req.assert_not_called()

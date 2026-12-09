"""Tests for post_message returning {"ok", "ts"} and send_dm / send_group_dm returning {"ok", "channel", "ts"}."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import slack_mcp_server as sms


@pytest.fixture(autouse=True)
def _suppress_side_effects():
    with patch.object(sms, "log_to_slack", new_callable=AsyncMock), patch.object(
        sms, "join_channel", new_callable=AsyncMock
    ):
        yield


class TestPostMessage:
    @pytest.mark.asyncio
    async def test_returns_ts_on_success(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "ts": "1728000000.123456"}
            result = await sms.post_message("C123", "hello")
            assert result == {"ok": True, "ts": "1728000000.123456"}

    @pytest.mark.asyncio
    async def test_returns_empty_ts_on_api_error(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": False, "error": "channel_not_found"}
            result = await sms.post_message("C123", "hello")
            assert result == {"ok": False, "ts": ""}

    @pytest.mark.asyncio
    async def test_returns_empty_ts_on_no_response(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = None
            result = await sms.post_message("C123", "hello")
            assert result == {"ok": False, "ts": ""}

    @pytest.mark.asyncio
    async def test_thread_ts_is_forwarded_in_payload(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "ts": "1728000000.222222"}
            await sms.post_message("C123", "reply", thread_ts="1728000000.111111")
            payload = mock_req.call_args.kwargs.get("payload") or mock_req.call_args[0][1]
            assert payload["thread_ts"] == sms.convert_thread_ts("1728000000.111111")

    @pytest.mark.asyncio
    async def test_invalid_blocks_json_returns_not_ok(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            result = await sms.post_message("C123", "hello", blocks="{not valid json")
            assert result == {"ok": False, "ts": ""}
            mock_req.assert_not_called()


FAILED = {"ok": False, "channel": "", "ts": ""}


def _payload(call):
    return call.kwargs.get("payload") or call.args[1]


class TestSendDm:
    @pytest.mark.asyncio
    async def test_returns_channel_and_ts_on_success(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.side_effect = [
                {"ok": True, "channel": {"id": "D123"}},
                {"ok": True, "ts": "1728000000.123456"},
            ]
            result = await sms.send_dm("U123", "hi")
            assert result == {"ok": True, "channel": "D123", "ts": "1728000000.123456"}
            assert _payload(mock_req.call_args_list[1])["channel"] == result["channel"]

    @pytest.mark.asyncio
    async def test_returns_failure_when_post_message_fails(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.side_effect = [
                {"ok": True, "channel": {"id": "D123"}},
                {"ok": False, "error": "channel_not_found"},
            ]
            result = await sms.send_dm("U123", "hi")
            assert result == FAILED

    @pytest.mark.asyncio
    async def test_returns_failure_when_conversations_open_fails(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": False, "error": "user_not_found"}
            result = await sms.send_dm("U123", "hi")
            assert result == FAILED
            assert mock_req.call_count == 1

    @pytest.mark.asyncio
    async def test_returns_failure_on_no_response(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = None
            result = await sms.send_dm("U123", "hi")
            assert result == FAILED

    @pytest.mark.asyncio
    async def test_returns_failure_when_no_channel_id(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "channel": None}
            result = await sms.send_dm("U123", "hi")
            assert result == FAILED
            assert mock_req.call_count == 1

    @pytest.mark.asyncio
    async def test_returns_failure_on_invalid_blocks_json(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "channel": {"id": "D123"}}
            result = await sms.send_dm("U123", "hi", blocks="{not valid json")
            assert result == FAILED
            assert mock_req.call_count == 1


class TestSendGroupDm:
    @pytest.mark.asyncio
    async def test_returns_channel_and_ts_on_success(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.side_effect = [
                {"ok": True, "channel": {"id": "C456"}},
                {"ok": True, "ts": "1728000000.654321"},
            ]
            result = await sms.send_group_dm(["U1", "U2"], "hi team")
            assert result == {"ok": True, "channel": "C456", "ts": "1728000000.654321"}
            assert _payload(mock_req.call_args_list[1])["channel"] == result["channel"]

    @pytest.mark.asyncio
    async def test_returns_failure_when_post_message_fails(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.side_effect = [
                {"ok": True, "channel": {"id": "C456"}},
                {"ok": False, "error": "channel_not_found"},
            ]
            result = await sms.send_group_dm(["U1", "U2"], "hi team")
            assert result == FAILED

    @pytest.mark.asyncio
    async def test_returns_failure_with_fewer_than_two_users(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            result = await sms.send_group_dm(["U1"], "hi team")
            assert result == FAILED
            mock_req.assert_not_called()

    @pytest.mark.asyncio
    async def test_returns_failure_when_conversations_open_fails(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": False, "error": "user_not_found"}
            result = await sms.send_group_dm(["U1", "U2"], "hi team")
            assert result == FAILED
            assert mock_req.call_count == 1

    @pytest.mark.asyncio
    async def test_returns_failure_on_no_response(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = None
            result = await sms.send_group_dm(["U1", "U2"], "hi team")
            assert result == FAILED

    @pytest.mark.asyncio
    async def test_returns_failure_when_no_channel_id(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "channel": {}}
            result = await sms.send_group_dm(["U1", "U2"], "hi team")
            assert result == FAILED
            assert mock_req.call_count == 1

    @pytest.mark.asyncio
    async def test_returns_failure_on_invalid_blocks_json(self):
        with patch.object(sms, "make_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "channel": {"id": "C456"}}
            result = await sms.send_group_dm(["U1", "U2"], "hi team", blocks="{not valid json")
            assert result == FAILED
            assert mock_req.call_count == 1

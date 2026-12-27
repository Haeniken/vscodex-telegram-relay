"""Network interruptions with an isolated account, editor and Telegram transport."""
import asyncio
import ssl
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import bot
from relay import i18n
from relay.storage import Store
from relay.telegram_api import ApiError, Telegram


class Connection(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tg = Telegram("example", 42)
        self.enterContext(patch("relay.telegram_api.asyncio.sleep", AsyncMock()))
        self.factory = self.enterContext(patch("relay.telegram_api.http.client.HTTPSConnection"))

    async def test_only_retry_connection_before_http_request(self):
        failed, timeout, ok = MagicMock(), MagicMock(), MagicMock()
        failed.connect.side_effect = ssl.SSLEOFError("lost handshake")
        timeout.connect.side_effect = TimeoutError()
        ok.getresponse.return_value.read.return_value = b'{"ok":true,"result":{"message_id":77}}'
        self.factory.side_effect = [failed, timeout, ok]
        with self.assertLogs(level="WARNING") as logs:
            result = await self.tg.call("sendMessage", text="private input")
        self.assertEqual(result, {"message_id":77})
        failed.request.assert_not_called()
        timeout.request.assert_not_called()
        ok.request.assert_called_once()
        ok.sock.settimeout.assert_called_once_with(15)
        for connection in (failed, timeout, ok):
            connection.close.assert_called_once()
        self.assertNotIn("private input", str(logs.output))

    async def test_no_blind_retry_after_write_or_bad_certificate(self):
        conn = self.factory.return_value
        conn.getresponse.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError), self.assertLogs(level="WARNING"):
            await self.tg.call("sendMessage", text="private input")
        conn.request.assert_called_once()
        conn.connect.side_effect = ssl.SSLCertVerificationError()
        with self.assertRaises(ssl.SSLCertVerificationError), self.assertLogs(level="WARNING"):
            await self.tg.call("sendMessage", text="private input")
        self.assertEqual(conn.connect.call_count, 2)
        conn.request.assert_called_once()


class DraftRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.put("language", "en")
        self.store.put("confirm_send", True)
        self.store.remember("A", "test", 0)
        self.store.db.execute("UPDATE dialogs SET topic=9")
        self.store.remember("B", "other", 0)
        self.store.db.execute("UPDATE dialogs SET topic=10 WHERE tid='B'")
        self.tg, self.editor = AsyncMock(), AsyncMock()
        self.tg.owner, self.tg.bot_id = 123, 42
        self.tg.send.return_value = 40
        self.client = bot.Bot(self.tg, self.editor, self.store)
        self.enterContext(patch("bot.active_sessions", return_value={}))
        self.enterContext(patch("bot.ensure_loaded", return_value="idle"))
        self.sleep = self.enterContext(patch("bot.asyncio.sleep", AsyncMock()))

    def event(self, text="private input", topic=9, user=123, **extra):
        return {"message":dict(text=text, date=bot.now(), message_id=3, message_thread_id=topic,
                               chat={"type":"private", "id":123}, **{"from":{"id":user}}, **extra)}

    async def test_timeout_retry_reply_and_manual_recovery_share_one_use_key(self):
        self.tg.send.side_effect = [TimeoutError(), 41, 42]
        reply = {"message_id":7,"from":{"id":42}}
        with self.assertLogs(level="WARNING") as logs:
            await self.client.handle(self.event(reply_to_message=reply))
        self.assertNotIn("private input", str(logs.output))
        self.assertEqual(self.tg.send.await_count, 2)
        await self.client.handle(self.event("/draft"))
        a, b, c = self.tg.send.await_args_list
        self.assertEqual(a.args[2], b.args[2])
        self.assertEqual(b.args[2], c.args[2])
        self.assertEqual(a.kwargs["reply_to"], 3)
        self.assertEqual(len(self.client.drafts), 1)
        self.tg.send.side_effect = None
        for card in (a, b, c):
            await self.client.buttons(9, self.store.dialog("A"), card.args[2][0][0][1])
        self.editor.enqueue.assert_awaited_once_with("A", "private input")
        await self.client.handle(self.event("/draft"))
        self.assertIn("No active draft", self.tg.send.await_args.args[1])

    async def test_recovery_is_scoped_to_topic_and_owner_and_expires(self):
        await self.client.handle(self.event())
        self.tg.reset_mock()
        await self.client.handle(self.event("/draft", user=456))
        self.tg.send.assert_not_awaited()
        await self.client.handle(self.event("/draft", topic=10))
        self.assertIn("No active draft", self.tg.send.await_args.args[1])
        with patch("bot.now", return_value=bot.now()+601):
            await self.client.handle(self.event("/draft"))
        self.assertNotIn("private input", str(self.tg.mock_calls))
        self.editor.enqueue.assert_not_awaited()

    async def test_unavailable_preview_does_not_repeat_input_or_skip_next_update(self):
        self.tg.send.side_effect = [ssl.SSLEOFError(), TimeoutError(), 99]
        self.tg.call.side_effect = [[dict(self.event(),update_id=10),
                                     dict(self.event("/draft"),update_id=11)], asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError), self.assertLogs(level="INFO") as logs:
            await self.client.poll()
        self.assertEqual(self.store.get("offset"), 12)
        self.assertEqual(self.tg.send.await_count, 3)
        self.assertEqual(len(self.client.drafts), 1)
        self.assertIn("Handling message failed", str(logs.output))
        self.assertNotIn("private input", str(logs.output))
        self.editor.enqueue.assert_not_awaited()

    async def test_non_transient_rejection_never_repeats(self):
        self.tg.send.side_effect = ApiError({"error_code":403})
        with self.assertRaises(ApiError):
            await self.client.handle(self.event())
        self.tg.send.assert_awaited_once()

    async def test_rich_text_gets_an_explanation(self):
        await self.client.handle(self.event(None, rich_message={"blocks":[{"type":"table"}]}))
        self.assertIn("plain text", self.tg.send.await_args.args[1])
        self.assertFalse(self.client.drafts)

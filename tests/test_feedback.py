"""Feedback when the editor or network is slow or unavailable."""
import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import bot
from relay import i18n
from relay.storage import Store


class Feedback(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.put("language", "en")
        self.store.put("control", 7)
        self.store.remember("A", "Chat", 1)
        self.store.db.execute("UPDATE dialogs SET topic=9")
        self.tg, self.editor = AsyncMock(), AsyncMock()
        self.tg.owner, self.tg.bot_id = 123, 42
        self.tg.send.return_value = 15
        self.tg.panel.return_value = 16
        self.client = bot.Bot(self.tg, self.editor, self.store)
        self.client.home = 7
        self.row = self.store.dialog("A")
        self.bridge = self.enterContext(patch("relay.codex_link.STATE"))
        (self.bridge / "bridge").glob.return_value = []

    async def test_confirmation_during_slow_resume_then_edit_once(self):
        self.editor.enqueue.return_value = "submitted"
        started = asyncio.Event()
        release = asyncio.Event()
        async def resume(tid):
            started.set()
            await release.wait()
            return "resumed"
        key = self.client.draft(9, "A", "write", None, "test")
        with patch("bot.ensure_loaded", side_effect=resume):
            call = asyncio.create_task(self.client.buttons(9, self.row, "enqueue:" + key))
            try:
                await asyncio.wait_for(started.wait(), 1)
                self.assertIn("Added to queue", self.tg.send.await_args.args[1])
                self.tg.panel.assert_not_awaited()
            finally:
                release.set()
                await call
        self.editor.enqueue.assert_awaited_once()
        self.tg.send.assert_awaited_once()
        self.tg.panel.assert_awaited_once()
        self.assertIn("Chat loaded", self.tg.panel.await_args.args[1])
        self.assertEqual(self.tg.panel.await_args.args[3], 15)
        self.editor.queued.return_value = [{"id": "submitted"}]
        await self.client.refresh_tickets()
        self.tg.call.assert_not_awaited()
        self.editor.queued.return_value = []
        await self.client.refresh_tickets()
        self.tg.call.assert_awaited_once_with("deleteMessage", message_id=16)

    async def test_confirmation_with_load_error_stays_visible(self):
        self.editor.enqueue.return_value = "submitted"
        self.editor.queued.return_value = []
        key = self.client.draft(9, "A", "write", None, "test")
        with patch("bot.ensure_loaded", return_value="offline"):
            await self.client.buttons(9, self.row, "enqueue:" + key)
        await self.client.refresh_tickets()
        self.tg.call.assert_not_awaited()
        self.assertIn("offline", self.tg.panel.await_args.args[1])

    async def test_unconfirmed_queue_action_never_claims_success(self):
        self.editor.enqueue.side_effect = TimeoutError()
        key = self.client.draft(9, "A", "write", None, "test")
        with patch("bot.ensure_loaded") as load:
            await self.client.buttons(9, self.row, "enqueue:" + key)
            load.assert_not_awaited()
        self.tg.send.assert_awaited_once()
        self.assertIn("Delivery unconfirmed", self.tg.send.await_args.args[1])
        self.tg.panel.assert_not_awaited()

    async def test_editor_visibility_and_read_errors(self):
        await self.client.buttons(7, None, "active")
        self.assertIn("offline", self.tg.panel.await_args.args[1])
        (self.bridge / "bridge").glob.return_value = [Path("one.sock")]
        with patch("relay.codex_link.request", return_value={"active": {}}):
            await self.client.buttons(7, None, "active")
            self.assertIn("No active tasks", self.tg.panel.await_args.args[1])
        (self.bridge / "bridge").glob.return_value = [Path("one.sock"), Path("two.sock")]
        with patch("relay.codex_link.request", side_effect=[{"active": {"A": "turn"}}, TimeoutError()]):
            await self.client.buttons(7, None, "active")
            self.assertIn("Some VS Code windows", self.tg.panel.await_args.args[1])
        self.editor.turns.side_effect = self.editor.queued.side_effect = TimeoutError()
        for action in ("history", "queue"):
            await self.client.buttons(9, self.row, action)
            self.assertIn("Could not", self.tg.send.await_args.args[1])
            self.assertIn(action, self.tg.send.await_args.args[1])

    async def test_unsupported_messages_and_unbound_topics(self):
        for topic, body, expected in ((9, {"voice": {}}, "Attachment not sent"),
                                      (111, {"text":"test"}, "No chat is linked"),
                                      (7, {"text":"test"}, "Message not sent")):
            msg = {"date":bot.now(), "message_id":21, "message_thread_id":topic, "from":{"id":123},
                   "chat":{"id":123, "type":"private"}, **body}
            await self.client.handle({"message":msg})
            reply = self.tg.panel if topic in (7, 111) else self.tg.send
            self.assertIn(expected, reply.await_args.args[1])
        self.assertFalse(self.client.drafts)
        self.editor.enqueue.assert_not_awaited()

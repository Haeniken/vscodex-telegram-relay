"""Manual control topic creation with disposable storage and no network calls."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

import bot
from relay import i18n
from relay.storage import Store
from relay.telegram_api import ApiError, Telegram


class ControlTopic(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.enterContext(patch("bot.active_sessions", return_value={}))
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.put("language", "en")
        self.store.put("panel_language", "en")
        self.store.put("control_title", "Codex · Controls and limits")
        self.store.put("control", 7)
        self.store.put("panel:7", 70)
        self.tg = Telegram(None, 42)
        self.tg.username, self.tg.bot_id = "RelayBot", 2
        self.tg.call = AsyncMock()
        self.tg.output = AsyncMock(side_effect=self.output)
        self.editor = AsyncMock()
        self.editor.threads.return_value = {"data": []}
        self.client = bot.Bot(self.tg, self.editor, self.store)
        self.deleted = self.panel_deleted = False
        self.created = 0

    async def output(self, method, **params):
        await asyncio.sleep(0)
        if method == "createForumTopic":
            self.created += 1
            return {"message_thread_id": 20 + self.created}
        if params.get("message_id") == 70 and (self.deleted or self.panel_deleted):
            raise ApiError({"error_code": 400, "description": "message to edit not found"})
        if params.get("message_thread_id") == 7 and self.deleted:
            raise ApiError({"error_code": 400, "description": "message thread not found"})
        return {"message_id": 100 + self.tg.output.await_count}

    def home(self, topic=1, sender=42):
        return self.client.handle({"message": {
            "date": bot.now(), "message_thread_id": topic, "message_id": 80,
            "chat": {"type": "private", "id": 42}, "from": {"id": sender}, "text": "/home"}})

    def assert_link(self, origin, target):
        links = [button.get("url") for call in self.tg.output.await_args_list
                 if call.kwargs.get("message_thread_id") == origin
                 for row in call.kwargs.get("reply_markup", {}).get("inline_keyboard", [])
                 for button in row]
        self.assertIn(f"https://t.me/RelayBot/{target}", links)

    async def test_reuse_topic_even_if_only_panel_deleted(self):
        await self.client.setup()
        await self.home()
        self.assert_link(1, 7)
        self.assertIn(70, [c.kwargs.get("message_id") for c in self.tg.output.await_args_list])
        self.panel_deleted = True
        await self.home(99)
        self.assert_link(99, 7)
        self.assertEqual(self.created, 0)
        self.assertEqual(self.store.get("control"), 7)

    async def test_home_detects_deletion_before_next_quota_change(self):
        await self.client.setup()
        self.deleted = True
        await self.home()
        self.assert_link(1, 21)
        self.assertEqual(self.created, 1)
        self.assertEqual(self.store.get("control"), 21)

    async def test_only_home_replaces_deleted_topic_once_across_restart(self):
        self.deleted = True
        self.store.put("panel_language", "ru")
        await self.client.setup()
        self.assertEqual(self.created, 0)
        await asyncio.gather(self.home(), self.home(99))
        self.assert_link(1, 21)
        self.assert_link(99, 21)
        self.assertEqual(self.store.get("control"), 21)
        self.client = bot.Bot(self.tg, self.editor, self.store)
        await self.client.setup()
        await self.home()
        self.assertEqual(self.client.home, 21)
        self.assertEqual(self.created, 1)

    async def test_quota_remains_available_without_recreating_topic(self):
        await self.client.setup()
        self.deleted = True
        self.editor.quota.side_effect = [
            {"rateLimits": {"primary": {"usedPercent": used}}} for used in (10, 11, 12)]
        await self.client.quota()
        self.assertIn("89%", await self.client.quota())
        self.client = bot.Bot(self.tg, self.editor, self.store)
        await self.client.setup()
        self.assertIn("88%", await self.client.quota())
        self.assertEqual(self.created, 0)
        await self.home()
        self.assert_link(1, 21)
        self.assertEqual(self.created, 1)

    async def test_timeout_does_not_prove_deletion(self):
        await self.client.setup()
        self.tg.output.reset_mock()
        self.tg.output.side_effect = [TimeoutError(), {"message_id": 81}]
        await self.home()
        self.assertIn("/home", self.tg.output.await_args.kwargs["text"])
        self.assertEqual(self.store.get("control"), 7)
        self.assertNotIn("createForumTopic", [c.args[0] for c in self.tg.output.await_args_list])

    async def test_locked_restart_moves_only_the_prompt_to_general(self):
        self.deleted = True
        self.client.session = Mock()
        self.client.session.remaining.return_value = 0
        self.client.session.attempts.return_value = (5, 0)
        await self.client.setup()
        self.assertEqual(self.created, 0)
        self.assertNotIn("message_thread_id", self.tg.output.await_args.kwargs)
        self.assertIn("/unlock", self.tg.output.await_args.kwargs["text"])
        self.editor.threads.assert_not_awaited()

    async def test_owner_and_unlock_required(self):
        await self.client.setup()
        self.deleted = True
        self.tg.output.reset_mock()
        await self.home(sender=43)
        self.tg.output.assert_not_awaited()
        self.client.session = Mock()
        self.client.session.remaining.return_value = 0
        self.client.session.attempts.return_value = (5, 0)
        await self.home()
        self.assertIn("/unlock", self.tg.output.await_args.kwargs["text"])
        self.assertEqual(self.created, 0)

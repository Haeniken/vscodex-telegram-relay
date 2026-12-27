"""Language preference, owner checks and delivery behavior across restarts."""
import unittest
from unittest.mock import AsyncMock, patch

import bot
from relay import i18n
from relay.storage import Store


class LanguageFlow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.tg = AsyncMock()
        self.tg.owner, self.tg.bot_id = 1, 2
        self.tg.topic.return_value = 7
        self.tg.panel.return_value = 30
        self.tg.send.return_value = 31
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.ob = AsyncMock()
        self.ob.threads.return_value = {"data": []}
        self.enterContext(patch("bot.active_sessions", AsyncMock(return_value={})))
        self.b = bot.Bot(self.tg, self.ob, self.store)

    def message(self, sender):
        return {"message_id":30, "date":bot.now(), "message_thread_id":7,
                "chat":{"type":"private", "id":1}, "from":{"id":sender}}

    async def tap(self, data, sender=1):
        await self.b.handle({"callback_query":{"id":"a","from":{"id":sender},
                                              "message":self.message(2),"data":data}})

    async def test_start_settings_and_restart(self):
        await self.b.setup()
        self.assertIn("language:en", str(self.tg.panel.await_args))
        await self.tap("language:en", sender=8)
        await self.tap("language:invalid")
        self.assertIsNone(self.store.get("language"))
        await self.tap("language:en")
        self.assertEqual(self.store.get("language"),"en")
        self.assertIn("Settings", str(self.tg.panel.await_args))
        self.tg.rename.assert_awaited_with(7, "Codex · Controls and limits")
        bot.Bot.select_language("ru")
        self.b = bot.Bot(self.tg, self.ob, self.store)
        await self.b.setup()
        self.assertEqual(i18n.language(),"en")
        await self.tap("settings")
        self.assertIn("Language", str(self.tg.panel.await_args))
        await self.b.handle({"message":dict(self.message(1),text="/start")})
        self.assertIn("Settings", str(self.tg.panel.await_args))
        await self.b.handle({"message":dict(self.message(1),text="/language")})
        self.assertIn("language:ru", str(self.tg.panel.await_args))
        await self.tap("language:ru")
        self.assertEqual(self.store.get("language"),"ru")
        self.assertIn("Настройки", str(self.tg.panel.await_args))
        self.ob.enqueue.assert_not_awaited()

    async def test_old_control_topic_migrates_language_without_another_prompt(self):
        for language, title in (("ru", "Codex · Управление и лимиты"), ("en", "Codex · Controls and limits")):
            self.store.db.execute("DELETE FROM kv")
            self.store.put("control", 7)
            self.store.put("control_title", title)
            self.tg.reset_mock()
            for _ in range(2):
                client = bot.Bot(self.tg, self.ob, self.store)
                await client.setup()
                self.assertEqual(self.store.get("language"), language)
                self.assertEqual(i18n.language(), language)
            self.tg.panel.assert_awaited_once()
            self.assertNotIn("language:", str(self.tg.panel.await_args))

    async def test_switch_never_posts_old_answers_or_translates_content(self):
        self.store.put("language","en")
        self.b = bot.Bot(self.tg, self.ob, self.store)
        await self.b.setup()
        self.tg.topic.assert_awaited_once_with("Codex · Controls and limits")
        self.store.remember("A", "Example", bot.now())
        self.store.db.execute("UPDATE dialogs SET topic=12")
        row = self.store.dialog("A")
        turn = {"id":"current","startedAt":bot.now(),"items":[
            {"type":"agentMessage","phase":"final_answer","text":"Исходный ответ"}]}
        self.ob.turns.return_value = {"data":[turn]}
        await self.b.observe(row, False, bot.now())
        self.assertIn("Answer", self.tg.send.await_args.args[1])
        self.assertIn("Исходный ответ", self.tg.send.await_args.args[1])
        await self.tap("language:ru")
        await self.b.observe(row, False, bot.now())
        self.tg.send.assert_awaited_once()

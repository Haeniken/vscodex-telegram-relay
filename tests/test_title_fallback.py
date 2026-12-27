"""Short titles for linked topics, without exporting private or earlier inputs."""
import unittest
from unittest.mock import AsyncMock

import bot
from relay import i18n, new_dialog
from relay.storage import Store, preview_title


class TopicTitles(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.put("my_messages", 100000)
        self.tg = AsyncMock()
        self.bot = bot.Bot(self.tg, AsyncMock(), self.store)
        self.bot.home = 7
        self.row = {"id": "chat123456", "cwd": "/work/demo", "source": "vscode", "name": None,
                        "preview": "Привет,  проверка связи\nПозже", "createdAt": 100, "updatedAt": 150}
        self.bot.index([self.row])
        self.store.db.execute("UPDATE dialogs SET topic=9")

    def title(self):
        return self.store.dialog(self.row["id"])["title"]

    async def test_preview_on_linked_recent_topic_then_real_name(self):
        self.assertEqual(self.title(), "demo · Диалог 123456")
        self.bot.index([self.row])
        await self.bot.refresh_names()
        self.tg.rename.assert_awaited_once_with(9, "demo · Привет, проверка связи")
        self.bot.index([dict(self.row, name="Editor title")])
        self.assertEqual(self.title(), "demo · Editor title")
        await self.bot.refresh_names()
        self.tg.rename.assert_awaited_with(9, "demo · Editor title")

    def test_preview_requires_opt_in_and_matching_topic(self):
        for since, relay, muted, topic in ((0, True, 0, 9), (100001, True, 0, 9),
                                            (1, False, 0, 9), (1, True, 1, 9),
                                            (1, True, 0, 1), (1, True, 0, 7), (1, True, 0, None)):
            self.store.put("my_messages", since)
            self.store.put("relay", relay)
            self.store.db.execute("UPDATE dialogs SET topic=?,muted=?", (topic, muted))
            self.bot.index([self.row])
            self.assertNotIn("Привет", self.title())

    def test_secrets_and_protocol_data_never_become_titles(self):
        for text in (None, "\0", " /unlock 123456", "Код 123456", "otpauth://totp/test",
                     "password=secret", "токен: secret", "# AGENTS.md instructions",
                     "text\n<environment_context>", "# Context from my IDE",
                     "<send_user_message_question_reply>", "a" * 100 + " token=secret"):
            self.assertEqual(preview_title(text), "")
        self.assertEqual(preview_title("a" * 100), "a" * 55 + "…")

    async def test_fast_scan_before_binding_then_restart_without_own_text(self):
        self.store.put("my_messages", 0)
        self.store.db.execute("UPDATE dialogs SET topic=NULL")
        form = new_dialog.Picker("old", None, [], cwd=self.row["cwd"], text="Новая тема\nВторая строка")
        form.created_tid = self.row["id"]
        form.launch = AsyncMock(return_value="started")
        await new_dialog.launch_in_topic(self.bot, 12, form)
        self.tg.rename.assert_awaited_once_with(12, "demo · Новая тема")
        restarted = bot.Bot(self.tg, AsyncMock(), self.store)
        restarted.index([self.row])
        self.assertEqual(self.title(), "demo · Новая тема")
        restarted.index([dict(self.row, name="Editor title")])
        self.assertEqual(self.title(), "demo · Editor title")
        self.assertNotIn("Вторая строка", str(self.store.get("telegram_title:" + self.row["id"])))

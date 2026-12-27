"""Verify the documented control names against the actual buttons in both languages."""
import re
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import bot
import i18n
import ui
from new_dialog import Picker
from questions import Card
from storage import Store


class ButtonGuide(unittest.IsolatedAsyncioTestCase):
    def test_registered_commands_in_both_guides(self):
        commands = {entry["command"] for entry in ui.bot_commands(totp_enabled=True)}
        for file in ("README.md", "README.ru.md"):
            with self.subTest(file=file):
                guide = Path(__file__).with_name(file).read_text()
                documented = set(re.findall(r"`/([a-z]+)(?=[ `])", guide))
                self.assertLessEqual(commands, documented)

    async def test_control_labels_in_both_guides(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        store = Store(":memory:")
        store.put("confirm_send", True)
        self.addCleanup(store.db.close)
        store.remember("A", "Example", bot.now())
        store.db.execute("UPDATE dialogs SET topic=2")
        row = store.dialog("A")
        tg = AsyncMock()
        client = bot.Bot(tg, AsyncMock(), store)
        self.enterContext(patch("bot.active_sessions", return_value={"A": ("sock","task")}))
        for language, file in (("ru", "README.ru.md"), ("en", "README.md")):
            client.select_language(language)
            guide = Path(__file__).with_name(file).read_text()
            if language == "en":
                self.assertNotRegex(guide.replace("[Русский](README.ru.md)", ""), "[а-яА-ЯёЁ]")
            menus = [ui.HOME, ui.CONTROLS, ui.settings(store)[1], ui.controls(row, True)[1],
                     ui.controls(dict(row,muted=True), False)[1]]
            store.put("quota_card_mode", True)
            menus.append(ui.settings(store)[1])
            store.put("quota_card_mode", False)
            await client.compose(row, {"text":"example","date":bot.now()})
            menus.append(tg.send.await_args.args[2])
            await client.buttons(2, row, "stop")
            menus.append(tg.send.await_args.args[2])
            form = Picker("A", Path("test.sock"), [], model={"displayName":"Example"}, effort="high", text="test")
            await form.render(tg,2)
            menus.append(tg.panel.await_args.args[2])
            card = Card("A", "task", [{"title": "?", "options": []}], ("sock","task"))
            menus.append(card.format()[1])
            card.answers.append("ok")
            menus.append(card.format()[1][:1])
            card.binding = None
            menus.append(card.format()[1][:1])
            turn = {"id": language, "startedAt": bot.now(), "items": [
                {"type": "agentMessage", "phase": "final_answer", "text": "Continue?"}]}
            client.codex.turns.return_value = {"data": [turn]}
            tg.send.return_value = 42
            await client.observe(row, False, bot.now())
            menus.append(tg.send.await_args.args[2])
            for menu in menus:
                for buttons in menu:
                    for label, action in buttons:
                        text = re.sub(r"^[^\w]+", "", label)
                        self.assertIn(f"**{text}**", guide, (file, action, text))

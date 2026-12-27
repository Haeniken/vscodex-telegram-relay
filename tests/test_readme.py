"""Check documentation paths and localized Telegram controls."""
import re
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import bot
from relay import i18n, ui
from relay.new_dialog import Picker
from relay.questions import Card
from relay.storage import Store
from tests import ROOT


class DocumentationPaths(unittest.TestCase):
    def test_local_links(self):
        for file in ("README.md", "README.ru.md", "CHANGELOG.md"):
            document = ROOT / file
            for link in re.findall(r"\]\(([^)]+)\)", document.read_text()):
                url = urlsplit(link)
                if url.scheme or url.netloc:
                    continue
                with self.subTest(file=file, link=link):
                    target = ROOT / url.path if url.path else document
                    self.assertTrue(target.exists(), link)
                    if url.fragment:
                        headings = re.findall(r"^#+ +(.+)$", target.read_text(), re.MULTILINE)
                        anchors = {re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in headings}
                        self.assertIn(url.fragment, anchors)

    def test_matching_commands(self):
        def examples(file):
            return re.findall(r"^```bash\n(.*?)^```", (ROOT / file).read_text(), re.MULTILINE | re.DOTALL)

        commands = examples("README.md")
        self.assertTrue(commands)
        self.assertEqual(commands, examples("README.ru.md"))


class ButtonGuide(unittest.IsolatedAsyncioTestCase):
    def test_registered_commands_in_both_guides(self):
        commands = {entry["command"] for entry in ui.bot_commands(totp_enabled=True)}
        for file in ("README.md", "README.ru.md"):
            with self.subTest(file=file):
                guide = (ROOT / file).read_text()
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
            guide = (ROOT / file).read_text()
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

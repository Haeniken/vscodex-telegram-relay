"""Language switches affect views and never alter content or routing."""
import unittest
from unittest.mock import Mock

from relay import i18n, limits, ui
from relay.storage import visible


def switch(lang):
    i18n.set_language(lang)
    ui.refresh_buttons()


class ViewsLanguage(unittest.TestCase):
    def setUp(self):
        self.addCleanup(switch, i18n.language())
        switch("en")
        self.row = {"title": "proj · Пример", "muted": False, "tid": "t"}

    def test_existing_references_and_actions_survive_switches(self):
        store = Mock(max_topics=7)
        store.get.side_effect = {}.get
        store.recent.return_value = [self.row]
        refs = ui.HOME, ui.PANEL, ui.CONTROLS
        for lang, words, expected in (
                ("ru", ("Диалоги", "⌂ Главная", "История", "🌐 Язык"), "1 из 7"),
                ("en", ("Chats", "⌂ Home", "History", "🌐 Language"), "1 of 7")):
            switch(lang)
            for before, current in zip(refs, (ui.HOME, ui.PANEL, ui.CONTROLS)):
                self.assertIs(before, current)
            menus = [ui.settings(store)[1], *refs]
            actions = {action: label for menu in menus for row in menu for label, action in row}
            self.assertEqual(tuple(actions[k] for k in ("dialogs:0", "menu", "history", "language")), words)
            self.assertIn(expected, ui.dashboard(store, {"t": True}))
            self.assertIn("Пример", ui.dashboard(store, {}))
        self.assertIn("Send now", ui.controls(self.row, True)[0])
        self.assertIn("Steer now", ui.controls(self.row, True, True)[0])
        self.assertIn("Add to queue", ui.controls(self.row, False, True)[0])
        self.assertIn("10 minutes", ui.load_status("offline", True))
        self.assertIn("No answers", ui.history(self.row, []))

    def test_translate_exact_heading_once_without_touching_user_content(self):
        text = "**✅ Ответ**\n\n**📋 План**\n\n🟠 **Вопрос от Codex**"
        for source, target in (
                ("**💬 Ход работы**", "**💬 Progress**"),
                ("**✅ Ответ**", "**✅ Answer**"),
                ("**✍️ Промежуточный ответ**", "**✍️ Partial answer**"),
                ("🟠 **Вопрос от Codex**", "🟠 **Question from Codex**"),
                ("**📋 План**", "**📋 Plan**"),
                ("**💡 Сводка**", "**💡 Summary**"),
                ("**❓ Вопрос Codex**", "**❓ Question from Codex**")):
            body = source + "\n\n" + text
            for result in (ui.dialog_message(self.row, body), ui.history(self.row, [body])):
                self.assertEqual(result.splitlines()[0], target)
                self.assertEqual(result.partition("\n\n")[2], text)
            for other in (source, "Note " + body, "Other\n\n" + body):
                self.assertEqual(ui.dialog_message(self.row, other), other)
        turn = {"id": "t", "items": [{"type": "agentMessage", "phase": "final_answer", "text": text}]}
        event = next(visible(turn))
        switch("ru")
        self.assertEqual(event, next(visible(turn)))
        self.assertIn("**✅ Ответ**\n> Пример", ui.dialog_message(self.row, event[1]))

    def test_limit_views_reuse_snapshots_across_languages(self):
        def event(used, reset):
            return {"rateLimits": {"primary": {"usedPercent": used, "windowDurationMins": 300,
                                                "resetsAt": reset},
                                   "secondary": {"usedPercent": 1}}}
        state, _ = limits.update({}, event(15, 1000), 900)
        self.assertIn("Five hours", limits.bars(state))
        self.assertIn("Secondary window · 99% · reset time unknown", limits.render(state))
        self.assertIn("Remaining · 85% → 84% → 83%", limits.update(state, event(17, 1000), 950)[1][0])
        self.assertIn("Quota restored", limits.update(state, event(0, 2000), 1000)[1][0])
        self.assertIn("New window", limits.update(state, event(17, 2000), 1000)[1][0])
        switch("ru")
        self.assertIn("Пять часов", limits.bars(state))
        self.assertIn("Дополнительное окно", limits.render(state))

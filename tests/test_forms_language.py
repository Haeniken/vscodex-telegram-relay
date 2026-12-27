"""Language switches affect the forms but never the model payload."""
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from relay import i18n, new_dialog, questions, ui


def switch(language):
    i18n.set_language(language)
    ui.refresh_buttons()


class FormLanguage(IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(switch, i18n.language())
        switch("en")

    async def test_picker_switches_language_without_changing_request(self):
        model = {"displayName": "Модель А", "model": "demo", "efforts": ["high"], "defaultEffort": "high"}
        form = new_dialog.Picker("chat", Path("mock.sock"), [model])
        tg = AsyncMock()
        tg.panel.return_value = 1

        async def render():
            await form.render(tg, 9)
            text, rows = tg.panel.await_args.args[1:3]
            return text, [label for row in rows for label, _ in row]

        text, choices = await render()
        self.assertIn("New chat", text)
        self.assertEqual(choices, ["Модель А", "Cancel"])
        form.model = model
        text, choices = await render()
        self.assertIn("High  ★", choices)
        self.assertIn("Codex default", text)
        form.effort = "high"
        text, _ = await render()
        self.assertIn("Read-only", text)
        form.text = "Исходная задача"
        text, choices = await render()
        self.assertIn(form.text, text)
        self.assertIn("Create and start", choices)
        with patch("relay.new_dialog.project_window", return_value=form.window), \
                patch("relay.new_dialog.request", return_value={"ok": True, "threadId": "new"}) as rpc:
            self.assertIn("Chat started", await form.launch())
            switch("ru")
            self.assertIn("Диалог запущен", await form.launch())
            self.assertEqual(rpc.await_args_list[0], rpc.await_args_list[1])
            self.assertEqual(rpc.await_args.args[1]["text"], form.text)
        self.assertIn("Создать и запустить", (await render())[1])

    async def test_card_keeps_question_choices_and_answer(self):
        field = {"id": "color", "title": "Цвет?", "options": ["Синий"], "descriptions": {"Синий": "Пример"}}
        card = questions.Card("chat", "turn", [field], (Path("mock.sock"), "turn"), "mock", True)
        text, rows = card.format()
        self.assertIn("waiting for your reply", text)
        self.assertIn("Цвет?", text)
        self.assertIn("Пример", text)
        self.assertIn("Синий", rows[0][0][0])
        self.assertIn("Write a reply", rows[-1][0][0])
        card.answers.append("Синий")
        self.assertEqual(card.format()[1][0][0][0], "Send reply")
        with patch("relay.questions.request", return_value={"ok": True}) as rpc:
            bot = AsyncMock()
            self.assertIn("Reply sent", await card.deliver(bot))
            switch("ru")
            self.assertIn("Ответ передан", await card.deliver(bot))
            self.assertEqual(rpc.await_args_list[0], rpc.await_args_list[1])
            self.assertEqual(rpc.await_args.args[1]["answers"], {"color": "Синий"})

    async def test_queue_labels_and_stale_status(self):
        fields = [{"title": "Что проверить?", "options": None}]
        card = questions.Card("chat", "turn", fields, answers=["Пример"])
        self.assertEqual(card.format()[1][0][0][0], "Add to queue")
        bot = AsyncMock()
        bot.codex.turns.return_value = {"data": []}
        self.assertIn("wasn’t sent", await card.deliver(bot))
        switch("ru")
        self.assertEqual(await card.deliver(bot), questions.STALE)
        bot.codex.enqueue.assert_not_awaited()

    def test_numbered_choices_share_the_same_callback_in_both_languages(self):
        field = {"title": "Pick one", "options": ["No", "Keep both files and create a backup"]}
        card = questions.Card("chat", "turn", [field])
        english = card.format()[1][0]
        self.assertEqual([label for label, key in english], ["Option 1", "Option 2"])
        switch("ru")
        russian = card.format()[1][0]
        self.assertEqual([key for label, key in english], [key for label, key in russian])

"""Disposable queue snapshots and owner messages, with no editor or network access."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from relay import i18n
from relay.queue_editor import QueueEditor
from relay.storage import Store


def entry(key, text="example"):
    return {"id": key, "input": [{"type": "text", "text": text}]}


class QueueEditorTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, i18n.language())
        i18n.set_language("ru")
        self.clock = self.enterContext(patch("relay.queue_editor.time.time", return_value=1000))
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        self.tg = AsyncMock(bot_id=42)
        self.tg.send.return_value = 81
        self.tg.panel.return_value = 80
        self.items = [entry(str(i), f"example {i}") for i in range(7)]
        self.backend = SimpleNamespace(items=AsyncMock(return_value=self.items), paused=Mock(return_value=False),
                                       change=AsyncMock(return_value=True))
        self.bot = SimpleNamespace(tg=self.tg, queue=self.backend, s=store, resume_key=Mock(return_value="resume:key"))
        self.editor = QueueEditor(self.bot)
        self.row = {"tid": "chat", "topic": 9}

    def buttons(self):
        return {label: key for row in self.tg.panel.await_args.args[2] for label, key in row}

    def body(self):
        return self.tg.panel.await_args.args[1]

    async def press(self, label):
        await self.editor.tap(self.row, self.buttons()[label], 80)

    async def reply(self, text="replacement", mid=81, author=42):
        return await self.editor.text(self.row, {
            "text": text, "date": 1000, "reply_to_message": {"message_id": mid, "from": {"id": author}}})

    async def test_paged_panel_separate_from_source_and_paused_marker(self):
        self.backend.paused.return_value = True
        self.items[0] = entry("secret-id", "token=example_secret")
        await self.editor.show(self.row, 70)
        self.assertIsNone(self.tg.panel.await_args.args[3])
        self.assertIn("Пауза", self.body())
        self.assertNotIn("example_secret", self.body())
        self.assertEqual(self.buttons()["▶ Продолжить"], "resume:key")
        self.assertNotIn("6", self.buttons())
        await self.press("Ещё ›")
        self.assertIn("6", self.buttons())
        self.assertNotIn("1", self.buttons())
        await self.press("7")
        self.assertNotIn("↓ Вниз", self.buttons())
        await self.press("↑ Вверх")
        self.backend.change.assert_awaited_once_with("chat", self.items, "up", submission="6", text=None)
        self.assertEqual(self.tg.panel.await_args.args[3], 80)

    async def test_empty_paused_queue_has_instructions_and_no_resume_button(self):
        self.backend.paused.return_value = True
        self.items.clear()
        await self.editor.show(self.row)
        self.assertIn("Пауза", self.body())
        self.assertIn("Продолжить", self.body())
        self.assertNotIn("▶ Продолжить", self.buttons())
        self.assertNotIn("Очистить очередь", self.buttons())
        self.items.append(entry("one"))
        await self.press("Обновить")
        self.assertIn("▶ Продолжить", self.buttons())
        await self.press("1")
        await self.press("Изменить")
        self.assertNotIn("продолжает работать", self.tg.send.await_args.args[1])

    async def test_forged_stale_and_repeated_taps_do_not_change_queue(self):
        await self.editor.show(self.row)
        await self.press("1")
        self.assertNotIn("↑ Вверх", self.buttons())
        key = self.buttons()["↓ Вниз"]
        await self.editor.tap(dict(self.row, topic=10), key, 80)
        await self.editor.tap(dict(self.row, tid="other"), key, 80)
        await self.editor.tap(self.row, key, 22)
        await self.editor.tap(self.row, key + "x", 80)
        self.backend.change.assert_not_awaited()
        self.backend.change.return_value = False
        self.items[0] = entry("another")
        await self.editor.tap(self.row, key, 80)
        self.assertIn("успела измениться", self.body())
        await self.editor.tap(self.row, key, 80)
        self.backend.change.assert_awaited_once()
        self.assertEqual(self.backend.change.await_args.args[1][0]["id"], "0")
        self.assertEqual(self.backend.change.await_args.kwargs["submission"], "0")
        self.clock.return_value += 601
        await self.press("Очистить очередь")
        self.assertNotIn("Да, очистить", self.buttons())

    async def test_explicit_reply_review_and_single_application(self):
        await self.editor.show(self.row)
        await self.press("1")
        await self.press("Изменить")
        self.assertIn("продолжает работать", self.tg.send.await_args.args[1])
        self.assertFalse(await self.editor.text(self.row, {"text": "ordinary"}))
        self.assertFalse(await self.reply(mid=999))
        self.assertFalse(await self.reply(author=333))
        self.assertTrue(await self.reply("new\ntext"))
        self.assertIn("new text", self.body())
        self.backend.change.assert_not_awaited()
        await self.press("Применить")
        self.assertTrue(await self.reply("again"))
        self.backend.change.assert_awaited_once_with("chat", self.items, "edit", submission="0", text="new\ntext")

    async def test_lost_prompt_cannot_turn_into_an_ordinary_message(self):
        await self.editor.show(self.row)
        await self.press("2")
        await self.press("Изменить")
        cross_topic = {"text": "replacement", "date": 1000,
                       "reply_to_message": {"message_id": 81, "from": {"id": 42}, "message_thread_id": 9}}
        self.assertTrue(await self.editor.text(dict(self.row, topic=10), cross_topic))
        self.assertNotIn("Применить", self.buttons())
        self.editor.forget(9)
        self.assertTrue(await self.reply())
        self.editor = QueueEditor(self.bot)
        self.assertTrue(await self.reply())
        self.backend.change.assert_not_awaited()

    async def test_unsupported_content_and_destructive_actions_require_confirmation(self):
        self.items[0]["input"].append({"type": "image", "url": "private"})
        await self.editor.show(self.row)
        await self.press("1")
        self.assertNotIn("Изменить", self.buttons())
        self.assertNotIn("private", self.body())
        await self.press("Удалить")
        await self.press("Отмена")
        await self.press("Удалить")
        self.backend.change.assert_not_awaited()
        await self.press("Да, удалить")
        self.backend.change.assert_awaited_once_with("chat", self.items, "remove", submission="0", text=None)
        self.backend.change.reset_mock()
        await self.press("Очистить очередь")
        self.backend.change.assert_not_awaited()
        await self.press("Да, очистить")
        self.backend.change.assert_awaited_once_with("chat", self.items, "clear", submission=None, text=None)

    async def test_failures_show_english_feedback_without_repeating_an_action(self):
        i18n.set_language("en")
        self.backend.items.side_effect = TimeoutError()
        await self.editor.show(self.row)
        self.assertIn("Could not read the queue", self.tg.send.await_args.args[1])
        self.backend.items.side_effect = None
        await self.editor.show(self.row)
        self.assertNotIn("▶ Resume", self.buttons())
        self.backend.change.side_effect = TimeoutError()
        await self.press("Clear queue")
        key = self.buttons()["Yes, clear"]
        await self.editor.tap(self.row, key, 80)
        self.assertIn("unconfirmed", self.tg.send.await_args.args[1])
        await self.editor.tap(self.row, key, 80)
        self.backend.change.assert_awaited_once()

"""Drive the private Telegram flow without real users, credentials or model traffic."""
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import bot
from relay.storage import Store
from relay.telegram_api import keyboard

WINDOW = Path("/test/123.sock")
MODELS = [
    {"model": "a", "displayName": "Model A", "efforts": ["low", "high"], "defaultEffort": "low"},
    {"model": "b", "displayName": "Model B", "efforts": ["medium"], "defaultEffort": "medium"}
]


def message(topic, mid, author):
    return {"message_id": mid, "message_thread_id": topic, "date": bot.now(), "from": {"id": author},
            "chat": {"type": "private", "id": 123}}


class NewDialog(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for module in ("relay.codex_link", "relay.questions"):
            state = self.enterContext(patch(module + ".STATE"))
            (state / "bridge").glob.return_value = []
        self.enterContext(patch("asyncio.open_unix_connection", side_effect=AssertionError("unexpected IPC")))
        self.db = Store(":memory:")
        self.addCleanup(self.db.db.close)
        self.tg = AsyncMock()
        self.tg.owner, self.tg.bot_id = 123, 42
        self.tg.panel.side_effect = lambda topic, body, rows, mid: mid or 100 + self.tg.panel.await_count
        self.b = bot.Bot(self.tg, AsyncMock(), self.db)
        for tid, topic in [("X", 10), ("Y", 20)]:
            self.db.remember(tid, "Project", bot.now())
            self.db.db.execute("UPDATE dialogs SET topic=? WHERE tid=?", (topic, tid))
        self.window = self.enterContext(patch("relay.new_dialog.project_window", AsyncMock(return_value=WINDOW)))
        self.rpc = self.enterContext(patch("relay.new_dialog.request", AsyncMock()))
        self.rpc.return_value = {"ok": True, "models": MODELS}

    async def tap(self, data, topic=10, mid=None, author=123):
        if not mid:
            mid = 1 if data == "new" else self.b.new_prompts[topic].mid
        await self.b.handle({"callback_query": {"id": "test", "message": message(topic, mid, 42),
                                               "from": {"id": author}, "data": data}})

    async def reply(self, topic=10):
        ref = message(topic, self.b.new_prompts[topic].mid, 42)
        await self.b.handle({"message": {**message(topic, 20, 123), "reply_to_message": ref, "text": "Задача"}})

    def options(self):
        buttons = keyboard(self.tg.panel.await_args.args[2])["inline_keyboard"]
        self.assertTrue(all(len(item["callback_data"].encode()) <= 64 for row in buttons for item in row))
        return {item["text"]: item["callback_data"] for row in buttons for item in row}

    def choose(self, prefix):
        return next(v for k, v in self.options().items() if k.startswith(prefix))

    async def prepare(self):
        await self.tap("new")
        await self.tap(self.choose("Model A"))
        await self.tap(self.choose("Высокий"))
        await self.reply()
        return self.choose("Создать и запустить")

    async def test_unaddressed_input_and_expired_invitation_cannot_start_work(self):
        await self.tap("new")
        await self.tap(self.choose("Model A"))
        await self.tap(self.choose("Высокий"))
        ref = message(10, self.b.new_prompts[10].mid, 42)
        body = dict(message(10, 20, 123), text="Тест")
        await self.b.handle({"message": body})
        self.assertIn("не отправлен", self.tg.send.await_args.args[1])
        self.b.clear_pending()
        await self.b.handle({"message": dict(body, reply_to_message=ref)})
        self.assertIn("не отправлен", self.tg.send.await_args.args[1])
        self.b.codex.enqueue.assert_not_awaited()

    async def test_confirmation_and_idempotency(self):
        run = await self.prepare()
        self.rpc.assert_awaited_once_with(WINDOW, {"op":"models","threadId":"X"})
        preview = self.tg.panel.await_args.args[1]
        for part in ("Model A", "high", "Задача"):
            self.assertIn(part, preview)
        mid = self.b.new_prompts[10].mid
        await self.tap(run, mid=mid, topic=20)
        await self.tap(run, mid=mid + 1)
        await self.tap(run, mid=mid, author=999)
        self.rpc.assert_awaited_once()
        self.rpc.return_value = {"ok":True,"threadId":"other"}
        await self.tap(run)
        await self.tap(run, mid=mid)
        self.assertEqual(self.rpc.await_count, 2)
        self.rpc.assert_awaited_with(WINDOW, {"op":"new", "threadId":"X", "text":"Задача",
                                             "model":"a", "effort":"high"})
        self.b.codex.enqueue.assert_not_awaited()

    async def test_edit_resets_effort_and_keeps_text(self):
        old = await self.prepare()
        await self.tap(self.choose("Модель"))
        await self.tap(self.choose("Model B"))
        self.assertFalse(any("high" in label for label in self.options()))
        await self.tap(self.choose("Средний"))
        await self.tap(old)
        self.rpc.assert_awaited_once()
        self.rpc.return_value = {"ok": False, "error":"unavailable"}
        await self.tap(self.choose("Создать"))
        self.assertEqual(self.rpc.await_args.args[1]["model"],"b")
        self.assertEqual(self.rpc.await_args.args[1]["effort"],"medium")
        self.assertEqual(self.rpc.await_args.args[1]["text"],"Задача")
        self.assertIn("не отправлена", self.tg.panel.await_args.args[1])

    async def test_expiry_cancel_and_mandatory_choice(self):
        await self.tap("new")
        await self.reply()
        self.assertFalse(self.b.new_prompts[10].text)
        await self.tap(self.choose("Model A"))
        await self.reply()
        self.assertFalse(self.b.new_prompts[10].text)
        await self.tap(self.choose("Отмена"))
        self.assertNotIn(10,self.b.new_prompts)
        run = await self.prepare()
        self.b.new_prompts[10].expires = 0
        await self.tap(run)
        self.assertEqual(self.rpc.await_count,2)
        self.assertTrue(all(c.args[1]["op"] == "models" for c in self.rpc.await_args_list))

    async def test_change_window_and_no_catalog(self):
        run = await self.prepare()
        self.window.return_value = Path("/test/changed.sock")
        await self.tap(run)
        self.rpc.assert_awaited_once()
        self.rpc.return_value = {"ok":True,"models":[]}
        await self.tap("new")
        self.assertNotIn(10,self.b.new_prompts)
        self.assertIn("модели", self.tg.send.await_args.args[1])

    async def test_ultra_only_where_supported(self):
        self.rpc.return_value = {"ok": True, "models": [
            dict(MODELS[0], efforts=["high", "ultra", "persistent"]), MODELS[1]]}
        await self.tap("new")
        await self.tap(self.choose("Model A"))
        key = self.choose("Ultra")
        await self.tap(key)
        await self.tap(self.choose("Модель"))
        await self.tap(self.choose("Model B"))
        self.assertFalse(any("Ultra" in label for label in self.options()))
        await self.tap(key)
        self.assertIsNone(self.b.new_prompts[10].effort)
        self.rpc.assert_awaited_once()

    async def test_existing_model_change_is_confirmed_and_not_a_new_chat(self):
        self.b.codex.model_settings.return_value = ("b", "medium")
        self.rpc.side_effect = [{"canSetModel": True}, {"ok": True, "models": MODELS}, {"ok": True}]
        await self.b.handle({"message": dict(message(10, 5, 123), text="/model")})
        self.assertIn("Model B", self.tg.panel.await_args.args[1])
        await self.tap(self.choose("Model A"))
        await self.tap(self.choose("Высокий"))
        self.assertEqual(self.rpc.await_count, 2)
        key, mid = self.choose("Применить"), self.b.new_prompts[10].mid
        await self.tap(key, topic=20, mid=mid)
        await self.tap(key, mid=mid)
        await self.tap(key, mid=mid)
        self.assertEqual(self.rpc.await_count, 3)
        self.rpc.assert_awaited_with(WINDOW, {"op":"set_model", "threadId":"X", "model":"a", "effort":"high"})
        self.b.codex.enqueue.assert_not_awaited()

    async def test_old_bridge_explains_how_to_enable_model_switching(self):
        self.rpc.return_value = {"known": ["X"]}
        await self.b.handle({"message": dict(message(10, 5, 123), text="/model")})
        self.assertIn("Developer: Reload Window", self.tg.send.await_args.args[1])
        self.b.codex.enqueue.assert_not_awaited()
        self.rpc.assert_awaited_once_with(WINDOW, {"op": "list"})

    async def test_two_topics_and_paging(self):
        self.rpc.return_value = {"ok": True, "models": MODELS + [
            dict(MODELS[0],model=str(i),displayName="More "+str(i)) for i in range(10)]}
        await self.tap("new")
        await self.tap(self.choose("Ещё"))
        await self.tap(self.choose("More 9"))
        await self.tap("new",topic=20)
        await self.tap(self.choose("Model B"),topic=20)
        self.assertEqual(self.b.new_prompts[10].model["model"],"9")
        self.assertEqual(self.b.new_prompts[20].model["model"],"b")
        self.b.forget("X",10)
        self.assertEqual(list(self.b.new_prompts),[20])

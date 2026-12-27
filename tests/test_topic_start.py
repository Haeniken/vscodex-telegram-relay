"""First messages in new Telegram topics, with an in-memory store and a mock editor."""
import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import bot
from relay import i18n
from relay.storage import Store

WINDOW = Path("/mock/editor")
PROJECT = "/srv/demo"
MODEL = {"model": "demo", "displayName": "Demo", "efforts": ["high"], "defaultEffort": "high"}


class TopicStart(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.put("initialized", True)
        self.store.put("control", 7)
        self.store.put("topic_preset", {"cwd": PROJECT, "model": "demo", "effort": "high"})
        self.store.remember("base", "Existing conversation", bot.now())
        self.store.db.execute("UPDATE dialogs SET topic=9 WHERE tid='base'")
        self.tg = AsyncMock(owner=42, bot_id=2, username="RelayBot")
        self.tg.send.return_value = self.tg.panel.return_value = 101
        self.tg.topic.return_value = 900
        self.editor = AsyncMock()
        self.editor.threads.return_value = self.editor.turns.return_value = {"data": []}
        self.client = bot.Bot(self.tg, self.editor, self.store)
        self.client.home = 7
        self.client.ready = True
        self.enterContext(patch("bot.active_sessions", return_value={}))
        self.enterContext(patch("bot.ensure_loaded", return_value="idle"))
        self.enterContext(patch("asyncio.open_unix_connection", side_effect=AssertionError("unexpected IPC")))
        self.sources = self.enterContext(patch("relay.new_dialog.project_sources",
                                               return_value={PROJECT: ("base", WINDOW)}))
        self.enterContext(patch("relay.new_dialog.project_window", return_value=WINDOW))
        self.rpc = self.enterContext(patch("relay.new_dialog.request", side_effect=self.request))
        self.models = [MODEL]

    async def request(self, window, packet):
        self.assertEqual(window, WINDOW)
        self.assertEqual(packet["threadId"], "base")
        if packet["op"] == "models":
            return {"ok": True, "models": self.models}
        self.assertEqual(packet["op"], "new")
        return {"ok": True, "threadId": "fresh"}

    def launches(self):
        return [c.args[1] for c in self.rpc.await_args_list if c.args[1]["op"] == "new"]

    async def send(self, text="First message", *, topic=88, sender=42, mid=90, **extra):
        message = {"message_id": mid, "date": bot.now(), "chat": {"type": "private", "id": 42},
                   "from": {"id": sender}, "text": text, **extra}
        if topic is not None:
            message.update(message_thread_id=topic, is_topic_message=True)
        await self.client.handle({"message": message})

    def buttons(self, op):
        return [key for row in self.tg.panel.await_args.args[2] for _, key in row
                if key.startswith("preset:") and f":{op}:" in key]

    async def preview(self):
        await self.send()
        self.assertFalse(self.launches())
        self.editor.enqueue.assert_not_awaited()
        self.assertIsNone(self.store.find(topic=88))
        topic, text = self.tg.panel.await_args.args[:2]
        self.assertEqual(topic, 88)
        for field in (PROJECT, "Demo", "high", "First message"):
            self.assertIn(field, text)
        run, = self.buttons("run")
        return run

    async def tap(self, key, *, topic=88, mid=101, sender=42):
        panel = {"message_id": mid, "message_thread_id": topic, "is_topic_message": True,
                 "date": bot.now(), "chat": {"type": "private", "id": 42}, "from": {"id": 2}}
        await self.client.handle({"callback_query": {"id": "q", "from": {"id": sender},
                                                    "message": panel, "data": key}})

    @staticmethod
    def thread():
        return {"id": "fresh", "name": "Editor title", "cwd": PROJECT, "source": "vscode", "updatedAt": bot.now()}

    async def test_first_confirmed_chat_remembers_the_local_folder_only(self):
        self.store.put("topic_preset", None)
        self.models = [dict(MODEL, isDefault=True)]
        run = await self.preview()
        self.assertIsNone(self.store.get("topic_preset"))
        await self.tap(run)
        self.assertEqual(self.store.get("topic_preset"), {"cwd": PROJECT})
        self.sources.return_value = {"/srv/other": ("other", WINDOW)}
        await self.send(topic=89)
        self.assertFalse(self.buttons("run"))
        self.assertIn(PROJECT, self.tg.panel.await_args.args[1])
        self.assertEqual(len(self.launches()), 1)

    async def test_settings_save_and_clear_without_sending(self):
        self.store.put("topic_preset", None)
        await self.tap("defaults", topic=7)
        for action in ("project", "model", "level", "save"):
            key, = self.buttons(action)
            await self.tap(key, topic=7)
        self.assertEqual(self.store.get("topic_preset"), {"cwd": PROJECT, "model": "demo", "effort": "high"})
        self.client = bot.Bot(self.tg, self.editor, self.store)
        self.client.home = 7
        await self.preview()
        await self.tap("defaults", topic=7)
        clear, = self.buttons("clear")
        await self.tap(clear, topic=7)
        self.assertFalse(self.store.get("topic_preset"))
        self.assertFalse(self.launches())
        self.editor.enqueue.assert_not_awaited()

    async def test_project_and_model_override_preserve_first_message_and_saved_defaults(self):
        self.sources.return_value["/srv/other"] = ("base", WINDOW)
        self.models.append({"model": "second", "displayName": "Second", "efforts": ["low"], "defaultEffort": "low"})
        initial = self.store.get("topic_preset")
        old_run = await self.preview()
        await self.tap(self.buttons("projects")[0])
        await self.tap(self.buttons("project")[1])
        await self.tap(self.buttons("model")[1])
        await self.tap(self.buttons("level")[0])
        for value in ("/srv/other", "First message", "Second", "low"):
            self.assertIn(value, self.tg.panel.await_args.args[1])
        run, = self.buttons("run")
        await self.tap(old_run)
        self.assertFalse(self.launches())
        await self.tap(run)
        self.assertEqual(self.store.get("topic_preset"), initial)
        self.assertEqual(self.launches(), [{"op": "new", "threadId": "base", "model": "second",
                                               "effort": "low", "text": "First message"}])

    async def test_first_message_requires_confirmation_and_scan_keeps_the_binding(self):
        run = await self.preview()
        await self.tap(run)
        await self.tap(run)
        self.assertEqual(self.launches(), [{"op": "new", "threadId": "base", "model": "demo",
                                               "effort": "high", "text": "First message"}])
        self.editor.enqueue.assert_not_awaited()
        self.assertEqual(self.store.dialog("fresh")["topic"], 88)
        self.tg.rename.assert_awaited_once_with(88, "demo · First message")
        self.editor.threads.return_value = {"data": [self.thread()]}
        await self.client.scan()
        await self.client.refresh_names()
        row = self.store.find(topic=88)
        self.assertEqual((row["tid"], row["title"]), ("fresh", "demo · Editor title"))
        self.tg.rename.assert_any_await(88, "demo · Editor title")
        self.assertEqual(self.store.dialog("base")["topic"], 9)
        await self.send("Second message", mid=91)
        self.assertEqual(len(self.launches()), 1)
        self.editor.enqueue.assert_awaited_once_with("fresh", "Second message")
        self.tg.topic.assert_not_awaited()

    async def test_confirmation_is_scoped_to_owner_topic_and_preview(self):
        run = await self.preview()
        await self.tap(run, sender=99)
        await self.tap(run, topic=89)
        await self.tap(run, mid=102)
        self.assertFalse(self.launches())
        self.assertIsNone(self.store.find(topic=88))
        await self.tap(run)
        self.assertEqual(len(self.launches()), 1)

    async def test_pending_text_cannot_replace_the_preview_or_start_after_cancel(self):
        run = await self.preview()
        await self.send("Replacement", mid=91)
        self.tg.panel.assert_awaited_once()
        cancel, = self.buttons("cancel")
        await self.tap(cancel)
        await self.tap(run)
        self.assertFalse(self.launches())
        self.editor.enqueue.assert_not_awaited()
        self.assertIsNone(self.store.find(topic=88))

    async def test_existing_link_cannot_be_taken_over_during_preview(self):
        run = await self.preview()
        self.store.remember("other", "Other chat", bot.now())
        self.store.db.execute("UPDATE dialogs SET topic=88, muted=1 WHERE tid='other'")
        await self.tap(run)
        self.assertFalse(self.launches())
        self.assertEqual(self.store.find(topic=88)["tid"], "other")
        self.editor.enqueue.assert_not_awaited()

    async def test_answer_during_launch_waits_for_topic_binding(self):
        self.store.put("my_messages", 1)
        turn = {"id": "turn", "startedAt": bot.now(), "items": [
            {"type": "userMessage", "clientId": "relay-test", "content": [{"type": "text", "text": "First message"}]},
            {"type": "agentMessage", "phase": "final_answer", "text": "Fast reply"}]}
        self.editor.turns.return_value = {"data": [turn]}
        entered = asyncio.Event()
        post = self.client.post

        async def signal_post(*args, **kwargs):
            entered.set()
            return await post(*args, **kwargs)

        async def launch(window, packet):
            if packet["op"] == "new":
                # The editor may publish the first answer before the launch RPC returns its ID.
                self.client.index([self.thread()])
                self.observation = asyncio.create_task(
                    self.client.observe(self.store.dialog("fresh"), False, bot.now()))
                await entered.wait()
            return await self.request(window, packet)

        self.rpc.side_effect = launch
        with patch.object(self.client, "post", side_effect=signal_post):
            async with asyncio.timeout(2):
                await self.tap(await self.preview())
                await self.observation
        replies = [c.args[0] for c in self.tg.send.await_args_list if "Fast reply" in c.args[1]]
        self.assertEqual(replies, [88])
        self.assertFalse(any("First message" in c.args[1] for c in self.tg.send.await_args_list))
        self.assertEqual(self.store.dialog("fresh")["topic"], 88)
        self.assertEqual(len(self.launches()), 1)
        self.tg.topic.assert_not_awaited()
        self.editor.enqueue.assert_not_awaited()

    async def test_private_owner_and_unlock_required(self):
        await self.send(sender=99)
        await self.send(chat={"type": "private", "id": 99})
        await self.send(chat={"type": "supergroup", "id": 42})
        await self.send(forward_origin={"type": "user"})
        self.assertFalse(self.tg.mock_calls)
        self.client.session = Mock()
        self.client.session.remaining.return_value = 0
        self.client.session.attempts.return_value = (5, 0)
        await self.send()
        self.assertIn("/unlock", self.tg.panel.await_args.args[1])
        self.sources.assert_not_called()
        self.rpc.assert_not_awaited()
        self.editor.enqueue.assert_not_awaited()

    async def test_session_expiring_after_preview_blocks_launch(self):
        run = await self.preview()
        self.client.session = Mock()
        self.client.session.remaining.return_value = 0
        self.client.session.attempts.return_value = (5, 0)
        await self.tap(run)
        self.assertIn("/unlock", self.tg.call.await_args.kwargs["text"])
        self.assertFalse(self.launches())
        self.assertIsNone(self.store.find(topic=88))

    async def test_commands_and_general_or_controls_text_never_start_a_chat(self):
        self.store.put("old_control:17", True)
        for text in ("/menu", "/settings@RelayBot", "/unknown arg", " /unexpected\nmessage"):
            await self.send(text)
        for topic in (None, 1, 7, 17):
            await self.send(topic=topic)
        await self.send(date=bot.now() - bot.LIFETIME - 1)
        await self.send(document={"file_id": "mock"})
        self.sources.assert_not_called()
        self.assertFalse(self.launches())
        self.assertIsNone(self.store.find(topic=88))
        self.editor.enqueue.assert_not_awaited()

    async def test_missing_project_or_changed_model_requires_a_new_choice(self):
        self.sources.return_value = {}
        await self.send()
        self.assertFalse(self.buttons("run"))
        self.sources.return_value = {PROJECT: ("base", WINDOW)}
        for topic, models in enumerate(([], [dict(MODEL, model="other")],
                                        [dict(MODEL, efforts=["low"], defaultEffort="low")]), 89):
            self.models = models
            await self.send(topic=topic, mid=topic + 10)
            self.assertEqual(self.tg.panel.await_args.args[0], topic)
            self.assertFalse(self.buttons("run"))
        self.assertFalse(self.launches())
        self.editor.enqueue.assert_not_awaited()
        self.assertEqual([r["tid"] for r in self.store.recent(bound=True)], ["base"])

    async def test_unconfirmed_launch_never_replays_first_message(self):
        async def timeout(window, packet):
            if packet["op"] == "new":
                raise TimeoutError()
            return await self.request(window, packet)

        self.rpc.side_effect = timeout
        run = await self.preview()
        await self.tap(run)
        self.assertIn("не подтверждён", self.tg.panel.await_args.args[1])
        await self.tap(run)
        await self.client.scan()
        await self.client.retry_loads()
        self.assertEqual(len(self.launches()), 1)
        self.assertIsNone(self.store.find(topic=88))
        self.editor.enqueue.assert_not_awaited()
        self.tg.topic.assert_not_awaited()

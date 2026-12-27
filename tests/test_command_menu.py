"""Private menu registration with a local Telegram transport stub."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

import bot
from relay import i18n, ui
from relay.storage import Store
from relay.telegram_api import BotAPI, Telegram


class CommandMenu(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, i18n.language())
        self.tg = Telegram(None, 42)
        self.tg._post = Mock()
        self.scope = {"type": "chat", "chat_id": 42}

    def test_commands_follow_language_and_authentication(self):
        names = ["menu", "home", "dialogs", "new", "model", "active", "stop", "queue", "limits", "history", "draft", "settings", "language"]
        for language in ("ru", "en"):
            i18n.set_language(language)
            commands = ui.bot_commands(True)
            self.assertEqual([item["command"] for item in commands], names + ["unlock", "lock"])
            self.assertEqual(ui.bot_commands(False), commands[:-2])
            for item in commands:
                self.assertTrue(1 <= len(item["description"]) <= 256)
                self.assertEqual(item["description"].isascii(), language == "en")

    async def test_registers_only_in_owner_chat(self):
        commands = ui.bot_commands(True)
        self.tg._post.side_effect = [[], {"type": "default"}, True, True]
        await self.tg.sync_commands(commands)
        self.assertEqual(self.tg._post.call_args_list, [
            call("getMyCommands", {"scope": self.scope}),
            call("getChatMenuButton", {"chat_id": 42}),
            call("setMyCommands", {"scope": self.scope, "commands": commands}),
            call("setChatMenuButton", {"chat_id": 42, "menu_button": {"type": "commands"}}),
        ])

    async def test_reuses_commands_and_preserves_web_app(self):
        commands = ui.bot_commands(False)
        self.tg._post.side_effect = [commands, {"type": "commands"}, [], {"type": "web_app"}, True]
        await self.tg.sync_commands(commands)
        self.assertEqual(self.tg._post.call_count, 2)
        await self.tg.sync_commands(commands)
        self.assertEqual(self.tg._post.call_count, 5)
        self.tg._post.assert_called_with("setMyCommands", {"scope": self.scope, "commands": commands})

    async def test_owner_scope_cannot_be_overridden_or_used_by_pairing_client(self):
        pairing = BotAPI(None)
        pairing._post = Mock()
        for prefix in ("get", "set"):
            for method, params, expected in (
                (prefix + "MyCommands", {"scope": {"type": "default"}}, {"scope": self.scope}),
                (prefix + "ChatMenuButton", {"chat_id": 99}, {"chat_id": 42}),
            ):
                with self.assertRaises(ValueError):
                    await pairing.call(method, **params)
                await self.tg.call(method, **params)
                self.tg._post.assert_called_with(method, expected)
        pairing._post.assert_not_called()


class CommandRouting(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.active = self.enterContext(patch("bot.active_sessions", return_value={}))
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.put("language", "en")
        self.store.remember("A", "Example", bot.now())
        self.store.db.execute("UPDATE dialogs SET topic=9")
        self.tg = AsyncMock(owner=42, bot_id=2, username="RelayBot")
        self.tg.panel.return_value = 31
        self.client = bot.Bot(self.tg, AsyncMock(), self.store)
        self.client.home = 7
        self.client.compose = AsyncMock()

    async def dispatch(self, text, topic=9, *, tap=False, sender=42):
        msg = {"date": bot.now(), "message_thread_id": topic, "message_id": 31,
               "chat": {"type": "private", "id": 42}, "from": {"id": 2 if tap else sender}}
        if tap:
            await self.client.handle({"callback_query": {"id": "q", "from": {"id": sender},
                                                        "message": msg, "data": text}})
        else:
            await self.client.handle({"message": dict(msg, text=text)})

    async def test_native_commands_are_handled_before_drafts(self):
        with patch("bot.editor_status", return_value=({}, 1, 1)), patch("bot.new_dialog.begin") as begin:
            self.client.quota = AsyncMock(return_value="Snapshot")
            for command, label in (("/menu", "Topics"), ("/dialogs@relaybot", "Chats"), ("/active", "Active"),
                                   ("/limits", "Snapshot"), ("/settings", "Settings"), ("/language", "English")):
                await self.dispatch(command)
                self.assertIn(label, self.tg.panel.await_args.args[1])
            self.client.codex.turns.return_value = {"data": []}
            await self.dispatch("/history")
            self.client.codex.turns.assert_awaited_once_with("A")
            await self.dispatch("/draft")
            self.assertIn("No active draft", self.tg.send.await_args.args[1])
            await self.dispatch("/new")
            begin.assert_awaited_once()
            self.assertEqual(begin.await_args.args[1]["tid"], "A")
            await self.dispatch("/model")
            self.assertTrue(begin.await_args.kwargs["edit_model"])
            for command in ("/new", "/model", "/stop", "/queue", "/history", "/draft"):
                await self.dispatch(command, topic=1)
                self.assertIn("Open a chat topic", self.tg.send.await_args.args[1])
        self.client.compose.assert_not_awaited()

    def active_turn(self):
        self.active.return_value = {"A": ("socket", "turn")}
        self.enterContext(patch("relay.codex_link.active_sessions", self.active))
        return self.enterContext(patch("relay.codex_link.request", return_value={"ok": True}))

    async def test_stop_requires_owner_confirmation_in_original_topic_once(self):
        rpc = self.active_turn()
        self.store.remember("B", "Another chat", bot.now())
        self.store.db.execute("UPDATE dialogs SET topic=10 WHERE tid='B'")
        await self.dispatch("/stop@relaybot")
        _, question, rows = self.tg.send.await_args.args
        self.assertIn("Stop the current task", question)
        stop = rows[0][0][1]
        await self.dispatch(stop, tap=True, sender=99)
        await self.dispatch(stop, topic=10, tap=True)
        rpc.assert_not_awaited()
        await self.dispatch(stop, tap=True)
        await self.dispatch(stop, tap=True)
        rpc.assert_awaited_once_with("socket", {"op": "stop", "threadId": "A", "turnId": "turn"})
        self.client.compose.assert_not_awaited()
        self.client.codex.enqueue.assert_not_awaited()
        self.client.codex.remove_queued.assert_not_awaited()

    async def test_stop_cannot_interrupt_a_later_task(self):
        rpc = self.active_turn()
        for case in ("cancel", "expiry", "changed"):
            await self.dispatch("/stop")
            stop, cancel = (data for _, data in self.tg.send.await_args.args[2][0])
            if case == "cancel":
                await self.dispatch(cancel, tap=True)
            elif case == "changed":
                self.active.return_value = {"A": ("socket", "next")}
            with patch("bot.now", return_value=bot.now() + (bot.LIFETIME + 1 if case == "expiry" else 0)):
                await self.dispatch(stop, tap=True)
            rpc.assert_not_awaited()

    async def test_stop_when_idle_unlinked_unauthorized_or_locked(self):
        await self.dispatch("/stop", sender=99)
        self.tg.send.assert_not_awaited()
        await self.dispatch("/stop", topic=88)
        self.assertIn("Open a chat topic", self.tg.send.await_args.args[1])
        self.active.assert_not_awaited()
        await self.dispatch("/stop")
        self.assertIn("No active task", self.tg.send.await_args.args[1])
        self.client.session = Mock()
        self.client.session.remaining.return_value = 0
        self.client.session.attempts.return_value = (5, 0)
        await self.dispatch("/stop")
        self.assertIn("/unlock", self.tg.panel.await_args.args[1])
        self.active.assert_awaited_once()
        self.client.compose.assert_not_awaited()
        self.assertFalse(self.client.drafts)

    async def test_general_can_open_a_chat_and_follow_the_link(self):
        self.store.unbind("A", 9)
        self.tg.topic.return_value = 22
        self.tg.send.return_value = 32
        await self.dispatch("/dialogs", topic=1)
        action = self.tg.panel.await_args.args[2][0][0][1]
        await self.dispatch(action, topic=1, tap=True)
        self.assertEqual(self.store.dialog("A")["topic"], 22)
        origin, _, rows, panel = self.tg.panel.await_args.args
        self.assertEqual((origin, panel), (1, 31))
        self.assertEqual(rows[0][0][1], "topic:22")

    async def test_initial_registration_and_language_change(self):
        updates = asyncio.Queue()
        self.tg.sync_commands.side_effect = updates.put
        worker = asyncio.create_task(self.client.command_menu())
        try:
            initial = await asyncio.wait_for(updates.get(), 1)
            self.assertEqual(initial, ui.bot_commands(False))
            await self.dispatch("language:ru", topic=7, tap=True)
            updated = await asyncio.wait_for(updates.get(), 1)
            self.assertEqual(updated, ui.bot_commands(False))
            self.assertNotEqual(initial, updated)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

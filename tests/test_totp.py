"""Offline authenticator and session tests with the public RFC 6238 test key."""
import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import bot
from relay import i18n, settings, totp
from relay.storage import Store
from relay.telegram_api import BotAPI, Telegram

KEY = base64.b32encode(b"12345678901234567890").decode()


class Codes(unittest.TestCase):
    def test_rfc_6238_sha1_last_six_digits(self):
        for timestamp, code in ((59, "287082"), (1111111109, "081804"), (1111111111, "050471"),
                                (1234567890, "005924"), (2000000000, "279037"),
                                (20000000000, "353130")):
            self.assertEqual(totp.match(KEY, code, timestamp), timestamp // 30)
        for code in ("28708", "0287082", "２８７０８２", "287082\n", "abcdef"):
            self.assertIsNone(totp.match(KEY, code, 59))
        self.assertEqual(totp.match(KEY, "287082", 29), 1)
        self.assertEqual(totp.match(KEY, "287082", 60), 1)
        self.assertIsNone(totp.match(KEY, "287082", 90))

    def test_settings_are_opt_in_and_strict(self):
        old = settings.Settings(3, 5)
        self.assertFalse(old.totp_enabled)
        self.assertEqual(old.totp_hours, 12)
        for value in (0, 169, True, 2.5, "12"):
            with self.assertRaises(settings.SetupError):
                settings.Settings(3, 5, totp_hours=value)
        for value in (1, "true", None):
            with self.assertRaises(settings.SetupError):
                settings.Settings(3, 5, totp_enabled=value)


class Access(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(settings, "TOTP_SECRET", directory / "totp.secret"))
        self.clock = self.enterContext(patch("time.time", return_value=59))
        self.enterContext(patch("bot.active_sessions", return_value={}))
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.put("language", "en")
        self.store.put("control", 7)
        self.store.put("control_title", "Codex · Controls and limits")
        self.store.remember("A", "private title", 1)
        self.store.db.execute("UPDATE dialogs SET topic=9")
        totp.enroll(self.store, KEY, 0)
        self.session = totp.Session(self.store, 12)
        self.tg, self.editor = AsyncMock(), AsyncMock()
        self.tg.owner, self.tg.bot_id = 123, 42
        self.tg.panel.return_value = 456
        self.editor.threads.return_value = {"data": []}
        self.editor.turns.return_value = {"data": []}
        self.client = bot.Bot(self.tg, self.editor, self.store, self.session)

    def message(self, text, **kwargs):
        return {"message": dict({"date": int(self.clock()), "message_thread_id": 9,
                "message_id": 5, "text": text, "chat": {"type": "private", "id": 123},
                "from": {"id": 123}}, **kwargs)}

    def button(self, data):
        msg = self.message("", **{"from": {"id": 42}})["message"]
        return {"callback_query": {"from": {"id": 123}, "id": "q", "message": msg, "data": data}}

    def test_missing_invalid_or_public_secret_fails_closed(self):
        for value, mode in ((KEY, 0o644), ("invalid", 0o600)):
            settings.private_write(settings.TOTP_SECRET, value)
            settings.TOTP_SECRET.chmod(mode)
            with self.assertRaises(settings.SetupError):
                totp.Session(self.store, 12)
        settings.TOTP_SECRET.unlink()
        with self.assertRaises(settings.SetupError):
            totp.Session(self.store, 12)

    def test_throttle_across_restarts_and_stale_codes(self):
        for remaining in range(5, 0, -1):
            self.assertEqual(self.session.attempts(), (remaining, 0))
            self.assertFalse(self.session.verify("999999", 59))
        restarted = totp.Session(self.store, 12)
        self.assertEqual(restarted.attempts(), (0, 359))
        self.assertFalse(restarted.verify("287082", 59))
        self.clock.return_value = 359
        self.assertEqual(restarted.attempts(), (5, 0))
        self.clock.return_value = 1111111109
        self.assertFalse(restarted.verify("081804", 59))
        self.assertEqual(restarted.attempts(), (4, 0))
        self.assertTrue(restarted.verify("081804", 1111111109))
        self.assertEqual(restarted.attempts(), (5, 0))
        self.assertTrue(totp.Session(self.store, 12).remaining())

    async def test_locked_startup_private_only_and_callback_barrier(self):
        await self.client.setup()
        self.assertIn("Locked", self.tg.panel.await_args.args[1])
        for extra in ({"from": {"id": 5}}, {"chat": {"type": "group", "id": 123}},
                      {"forward_origin": {"type": "user"}}, {"via_bot": {"id": 42}}):
            await self.client.handle(self.message("/unlock 287082", **extra))
        self.tg.call.assert_not_awaited()
        self.assertFalse(self.session.remaining())
        self.assertEqual(self.store.get("totp")["failures"], 0)
        for action in ("history", "load", "enqueue:1", "stop", "q:a:0:send", "language:ru"):
            await self.client.handle(self.button(action))
        for text in ("/menu", "/language", "/start", "instructions"):
            await self.client.handle(self.message(text))
        self.assertFalse(self.client.drafts)
        self.assertEqual(self.store.get("language"), "en")
        self.assertFalse(self.editor.mock_calls)
        self.assertNotIn("private title", str(self.tg.mock_calls))
        self.assertIsNone(self.tg.panel.await_args_list[1].args[3])
        self.assertIn("Message not sent", self.tg.panel.await_args.args[1])
        for call in self.tg.panel.await_args_list[2:]:
            self.assertEqual(call.args[3], 456)

    async def test_one_prompt_across_topics_and_restart_then_remove_both_messages(self):
        await self.client.setup()
        self.tg.panel.assert_awaited_once_with(7, self.client.lock_prompt(), [], None)
        self.tg.panel.return_value = 457
        await self.client.handle(self.message("/lock"))
        self.tg.panel.assert_awaited_with(9, self.client.lock_prompt(), [], None)
        self.tg.call.assert_awaited_once_with("deleteMessage", message_id=456)
        self.tg.call.reset_mock()
        await self.client.handle(self.message("/unlock"))
        await self.client.handle(self.message("123456"))
        self.assertIn("Code rejected", self.tg.panel.await_args.args[1])
        self.tg.call.assert_awaited_once_with("deleteMessage", message_id=5)
        self.tg.call.reset_mock()
        restarted = bot.Bot(self.tg, self.editor, self.store, totp.Session(self.store, 12))
        await restarted.setup()
        for call in self.tg.panel.await_args_list[2:]:
            self.assertEqual((call.args[0], call.args[3]), (9, 457))
        self.tg.call.return_value = True
        await restarted.handle(self.message("/unlock 287082", message_id=6))
        self.assertCountEqual([c.kwargs["message_id"] for c in self.tg.call.await_args_list], [6, 457])
        self.assertIsNone(self.store.get("lock_prompt"))
        await restarted.handle(self.message("/lock"))
        self.assertIsNone(self.tg.panel.await_args.args[3])

    async def test_lock_out_feedback_includes_the_deadline_and_does_not_refresh_it(self):
        for i in range(1, 6):
            await self.client.handle(self.message("999999", message_id=i))
            if i < 5:
                self.assertIn(f"{5-i} of 5", self.tg.panel.await_args.args[1])
        text = self.tg.panel.await_args.args[1]
        self.assertIn("paused until", text)
        self.assertIn(":05:59", text)
        self.clock.return_value += 1
        await self.client.handle(self.message("287082"))
        self.assertEqual(self.tg.panel.await_args.args[1], text)
        await self.client.handle(self.message("hello"))
        self.assertIn(text, self.tg.panel.await_args.args[1])
        await self.client.handle(self.button("history"))
        self.assertEqual(self.tg.call.await_args.kwargs["text"], text)
        self.assertLessEqual(len(text), 200)
        self.assertFalse(self.session.remaining())
        self.clock.return_value = 359
        await self.client.handle(self.message("/unlock"))
        self.assertNotIn("paused", self.tg.panel.await_args.args[1])

    async def test_confirmation_does_not_wait_for_deletions_or_indexing(self):
        blocked = asyncio.Event()
        loading = asyncio.Event()
        async def hold(*args, **kwargs):
            await blocked.wait()
            return True
        async def scan(*args, **kwargs):
            self.assertIn("Access granted", self.tg.send.await_args.args[1])
            loading.set()
            await blocked.wait()
            return {"data":[]}
        self.tg.call.side_effect = hold
        self.tg.send.return_value = 100
        self.editor.threads.side_effect = scan
        task = asyncio.create_task(self.client.handle(self.message("287082")))
        try:
            await asyncio.wait_for(loading.wait(), 1)
            self.assertIn("Loading chats", self.tg.send.await_args.args[1])
            self.assertTrue(self.session.remaining())
        finally:
            blocked.set()
            await task
        self.assertEqual(self.tg.panel.await_args.args[3], 100)
        expiry = self.session.expires
        self.clock.return_value += 1
        await self.client.handle(self.message("287082", message_id=6))
        self.assertIn("Already unlocked", self.tg.send.await_args.args[1])
        self.tg.call.assert_awaited_with("deleteMessage", message_id=6)
        self.assertFalse(self.client.drafts)
        self.assertEqual(self.session.expires, expiry)
        self.assertNotIn("287082", str(self.tg.mock_calls))

    async def test_restored_access_skips_lock_and_language_prompts(self):
        self.store.put("panel_language", "en")
        self.assertTrue(self.session.verify("287082", 59))
        self.clock.return_value += 3600
        restarted = bot.Bot(self.tg, self.editor, self.store, totp.Session(self.store, 12))
        await restarted.session.run(restarted.setup)
        self.assertTrue(restarted.ready)
        self.tg.panel.assert_not_awaited()
        self.assertEqual(restarted.session.expires, 59 + 43200)
        await restarted.handle(self.message("/lock"))
        self.assertFalse(totp.Session(self.store, 12).remaining())

    async def test_old_prompt_does_not_prevent_code_deletion_or_login(self):
        await self.client.setup()
        self.tg.call.side_effect = [True, OSError()]
        with self.assertLogs(level="WARNING"):
            await self.client.handle(self.message("287082"))
        self.assertEqual(self.tg.call.await_args_list[0].kwargs["message_id"], 5)
        self.assertTrue(self.session.remaining())
        self.assertEqual(self.store.get("lock_prompt"), 456)

    async def test_unlock_expiry_and_replay(self):
        await self.client.handle(self.message("/unlock 287082"))
        self.tg.call.assert_awaited_once_with("deleteMessage", message_id=5)
        self.assertNotIn("287082", str(self.tg.mock_calls))
        self.assertNotIn("287082", str(self.editor.mock_calls))
        self.assertTrue(self.client.ready)
        self.assertEqual(self.session.expires, 59 + 43200)
        self.editor.turns.reset_mock()  # Ignore the initial scan.
        self.clock.return_value += 43199
        await self.client.handle(self.button("history"))
        self.editor.turns.assert_awaited_once_with("A")
        self.clock.return_value += 1
        await self.client.handle(self.button("history"))
        self.editor.turns.assert_awaited_once()
        self.assertFalse(self.session.remaining())
        self.clock.return_value = 59
        self.assertFalse(self.session.remaining())
        self.assertFalse(totp.Session(self.store, 12).verify("287082", 59))

    async def test_timeout_limits_inflight_work_without_swallowing_network_errors(self):
        self.assertTrue(self.session.verify("287082", 59))
        failed = AsyncMock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            await self.session.run(failed)
        async def late():
            await asyncio.sleep(10)
            self.fail("continued after expiry")
        with patch.object(self.session, "remaining", return_value=0.01):
            await asyncio.wait_for(self.session.run(late), 1)
        self.assertFalse(self.session.operations)

    async def test_lost_welcome_panel_does_not_suspend_workers(self):
        self.tg.panel.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.client.handle(self.message("/unlock 287082"))
        self.assertTrue(self.client.ready)
        self.assertTrue(self.session.remaining())
        job = AsyncMock()
        with (patch("bot.asyncio.sleep", side_effect=asyncio.CancelledError),
              self.assertRaises(asyncio.CancelledError)):
            await self.client.periodic(job, 4)
        job.assert_awaited_once()

    async def test_no_stale_actions_during_unlock_and_immediate_lock(self):
        self.client.pending_loads["A"] = (1000, ("id",))
        self.client.draft(9, "A", "write", None, "expired")
        async def deletion(*args, **kwargs):
            self.assertFalse(self.client.pending_loads)
            self.assertFalse(self.client.drafts)
            raise OSError()
        self.tg.call.side_effect = deletion
        with self.assertLogs(level="WARNING"):
            await self.client.handle(self.message("287082"))
        self.assertTrue(self.session.remaining())
        self.tg.call.side_effect = None
        await self.client.handle(self.message("123456"))
        self.assertEqual(len(self.client.drafts), 1)
        self.assertEqual(self.store.get("totp")["failures"], 0)
        await self.client.handle(self.message("/lock"))
        self.assertFalse(self.client.drafts)
        self.assertFalse(self.session.remaining())
        await self.client.handle(self.message("287082"))
        self.assertFalse(self.session.remaining())

    async def test_pending_questions_after_relock(self):
        from tests.test_questions import FIELDS, request_input
        self.clock.return_value = 1111111109
        await self.client.handle(self.message("/unlock 081804"))
        self.tg.send.return_value = 55
        state = MagicMock()
        (state / "bridge").glob.return_value = [Path("/mock/window.sock")]
        self.enterContext(patch("relay.questions.STATE", state))
        raw = dict(request_input(), threadId="A")
        rpc = self.enterContext(patch("relay.questions.request", return_value={"pending": [raw]}))
        self.enterContext(patch("relay.questions.active_sessions", return_value={"A": ("sock", "turn")}))
        turn = {"id": "turn", "startedAt": bot.now(), "items": [
            {"type": "agentMessage", "questions": FIELDS}]}
        self.editor.turns.return_value = {"data": [turn]}
        inbox = self.client.inbox

        async def refresh():
            await inbox.poll()
            await self.client.scan()

        self.client.watch["A"] = bot.now() + 1
        await refresh()
        self.assertEqual(len(inbox.cards), 2)
        old = set(inbox.cards)
        for card in inbox.cards.values():
            card.answers.append("draft")
        await self.client.handle(self.message("/lock"))
        self.assertFalse(inbox.cards)
        self.tg.send.return_value = 5
        self.clock.return_value = 1111111111
        await self.client.handle(self.message("/unlock 050471"))
        self.assertTrue(self.session.remaining())
        self.tg.send.reset_mock()
        await refresh()
        await refresh()
        self.assertEqual(self.tg.send.await_count, 2)
        self.assertEqual(len(inbox.cards), 2)
        self.assertTrue(old.isdisjoint(inbox.cards))
        # A reply to a retired card must not become an ordinary queued task.
        old_card = {"message_id": 55, "from": {"id": self.tg.bot_id}}
        await self.client.handle(self.message("late reply", reply_to_message=old_card))
        self.editor.enqueue.assert_not_awaited()
        self.assertIn("expired", self.tg.send.await_args.args[1])
        for key in old:
            await self.client.handle(self.button(f"q:{key}:0:0"))
        self.assertTrue(all(not card.answers for card in inbox.cards.values()))
        card = next(card for card in inbox.cards.values() if card.rpc)
        await self.client.handle(self.button(f"q:{card.key}:0:0"))
        self.assertEqual(card.answers, [raw["questions"][0]["options"][0]["label"]])
        self.assertTrue(all(call.args[1]["op"] == "questions" for call in rpc.await_args_list))

        # Both questions close in VS Code while the session is expired.
        from relay.questions import structured_reply
        rpc.return_value = {"pending": []}
        reply = structured_reply("example", FIELDS, ["one", "two"])
        turn["items"].append({"type": "userMessage", "content": [{"type": "text", "text": reply}]})
        self.clock.return_value = 1234567890
        await self.client.handle(self.message("/unlock 005924"))
        self.assertTrue(self.session.remaining())
        self.tg.send.reset_mock()
        await refresh()
        self.tg.send.assert_not_awaited()
        self.assertFalse(inbox.cards)

    async def test_suspended_delivery_cancelled_and_workers_blocked(self):
        self.assertTrue(self.session.verify("287082", 59))
        self.client.ready = True
        started = asyncio.Event()
        async def work():
            started.set()
            await asyncio.sleep(10)
            await self.tg.send(9, "sensitive")
        task = asyncio.create_task(self.session.run(work))
        await asyncio.wait_for(started.wait(), 1)
        await self.client.handle(self.message("/lock"))
        await asyncio.wait_for(task, 1)
        self.assertNotIn("sensitive", str(self.tg.mock_calls))
        for fn in (self.client.scan, self.client.compactions, self.client.quota, self.client.refresh_names,
                   self.client.retry_loads, self.client.inbox.poll):
            with (patch("bot.asyncio.sleep", side_effect=asyncio.CancelledError),
                  self.assertRaises(asyncio.CancelledError)):
                await self.client.periodic(fn, 1)
        self.assertFalse(self.editor.mock_calls)
        self.tg.rename.assert_not_awaited()

    async def test_deletion_is_owner_only(self):
        transport = Telegram(None, 123)
        with patch("relay.telegram_api.asyncio.to_thread", AsyncMock(return_value=True)) as send:
            with self.assertRaises(ValueError):
                await BotAPI(None).call("deleteMessage", chat_id=1, message_id=5)
            await transport.call("deleteMessage", chat_id=1, message_id=5)
            self.assertEqual(send.await_args.args[2], {"chat_id": 123, "message_id": 5})

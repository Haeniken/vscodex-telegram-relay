import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

import bot
from relay.storage import Store, safe, visible
from relay.telegram_api import Telegram, authorized, chunks


def msg(topic=9, user=123, chat=123, kind="private"):
    return {"message_id": 88, "message_thread_id": topic, "date": bot.now(), "text": "уточнение",
            "chat": {"id": chat, "type": kind}, "from": {"id": user}}


class Privacy(unittest.IsolatedAsyncioTestCase):
    async def test_only_owner_and_private(self):
        for message in (msg(user=5), msg(chat=50), msg(kind="group"), msg(chat=-100, kind="supergroup"),
                        dict(msg(), forward_origin={1:1}), dict(msg(), sender_chat={"id":123})):
            self.assertFalse(authorized({"message":message},123,42))
        for query in ({"from":{"id":123}, "message":msg(user=42,kind="group",chat=-123)},
                      {"from":{"id":124}, "message":msg(user=42)},
                      {"from":{"id":123}, "message":msg(user=111)}):
            self.assertFalse(authorized({"callback_query":query},123,42))
        self.assertTrue(authorized({"message":msg()},123,42))

    async def test_private_destination(self):
        t = Telegram("mock", 123)
        async def local(fn, *args):
            return fn(*args)
        with patch("relay.telegram_api.asyncio.to_thread", local), patch.object(t, "_post", return_value={}) as send:
            await t.call("sendMessage", chat_id=-999, text="ignore")
            self.assertEqual(send.call_args.args[1]["chat_id"], 123)
            with self.assertRaises(ValueError):
                await t.call("setWebhook", url="bad")

    def test_allowed_content(self):
        turn = {"id":"a","items":[{"type":"commandExecution","output":"private"},
                                     {"type":"userMessage","text":"private"},
                                     {"type":"reasoning","summary":["открытая сводка"],"content":["private"]},
                                     {"type":"agentMessage","phase":"commentary","text":"password=" + "private"},
                                     {"type":"agentMessage","phase":"final_answer","text":"Ответ"}]}
        text = str(list(visible(turn)))
        self.assertNotIn("private", text)
        self.assertIn("сводка", text)
        self.assertIn("Ответ", text)
        # Exercise the token filter with a visibly synthetic, non-issued value.
        fake = "0" * 6 + ":" + "example_" * 4
        self.assertNotIn(fake, safe(fake))

    def test_chunks(self):
        inp = "🤖"*4300+"\nпоследняя строка"
        parts = list(chunks(inp))
        self.assertEqual("".join(parts), inp)
        self.assertTrue(all(len(p.encode("utf-16-le")) <= 8192 for p in parts))


class Control(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # A scan can reach the question inbox even when no questions exist.
        for module in ("relay.codex_link", "relay.questions"):
            state = self.enterContext(patch(module + ".STATE"))
            (state / "bridge").glob.return_value = []
        self.enterContext(patch("asyncio.open_unix_connection", side_effect=AssertionError("unexpected IPC")))
        self.tg = AsyncMock()
        self.tg.owner = 123
        self.tg.bot_id = 42
        self.ob = AsyncMock()
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.bot = bot.Bot(self.tg, self.ob, self.store)
        for tid, topic in [("A",9), ("B",10)]:
            self.store.remember(tid, "test", 0)
            self.store.db.execute("UPDATE dialogs SET topic=? WHERE tid=?", (topic,tid))

    async def tap(self, topic, data):
        await self.bot.handle({"callback_query":{"id":"a","from":{"id":123},
                             "message":msg(topic=topic,user=42),"data":data}})

    async def test_periodic_retries_without_logging_private_data(self):
        self.ob.reader = Mock()
        self.ob.reader.done.return_value = False
        self.ob.proc.returncode = None
        worker = AsyncMock(side_effect=[TimeoutError("private"), TypeError("private"), None])
        worker.__name__ = "worker"
        sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError])
        with (
            patch("bot.asyncio.sleep", sleep),
            self.assertLogs("bot", level="WARNING") as logs,
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.bot.periodic(worker, 5)
        self.assertEqual(worker.await_count, 3)
        self.assertEqual(len(logs.output), 2)
        self.assertNotIn("private", str(logs.output))

    async def test_periodic_stops_when_observer_closes(self):
        self.ob.reader = Mock()
        self.ob.reader.done.return_value = True
        with self.assertRaisesRegex(RuntimeError, "Observer closed"):
            await self.bot.periodic(AsyncMock(side_effect=ConnectionError), 5)

    async def test_steer_not_queue(self):
        self.store.put("confirm_send", True)
        binding = ("sock","tid1")
        with patch("bot.active_sessions",AsyncMock(return_value={"A":binding})), \
                patch("bot.live_action",AsyncMock(return_value="stale")) as live:
            await self.bot.handle({"message":msg()})
            key = next(iter(self.bot.drafts))
            await self.tap(10,"steer:"+key)
            live.assert_not_awaited()
            await self.tap(9,"steer:"+key)
            live.assert_awaited_once_with(binding,"steer","A","уточнение")
            await self.tap(9,"enqueue:"+key)
            self.ob.enqueue.assert_not_awaited()

    async def test_queue_requires_click_and_scoped(self):
        self.store.put("confirm_send", True)
        with patch("bot.active_sessions",AsyncMock(return_value={})), \
                patch("bot.ensure_loaded",AsyncMock(return_value="resumed")) as load:
            await self.bot.handle({"message":msg(topic=10)})
            self.ob.enqueue.assert_not_awaited()
            key = next(iter(self.bot.drafts))
            await self.tap(10, "steer:"+key)
            self.ob.enqueue.assert_not_awaited()
            await self.tap(10, "enqueue:"+key)
            await self.tap(10, "enqueue:"+key)
            self.ob.enqueue.assert_awaited_once_with("B","уточнение")
            load.assert_awaited_once_with("B")

    async def test_stale(self):
        key = self.bot.draft(9,"A","write",None,"тест")
        with patch("bot.now", return_value=bot.now()+999):
            await self.tap(9, "enqueue:"+key)
            self.ob.enqueue.assert_not_awaited()

    async def test_no_import_or_duplicates(self):
        def turn(tid, text, age=0):
            return {"id":tid,"startedAt":bot.now()-age,"items":[{"type": "agentMessage","text": text}]}
        data = [turn("a","before", 90), turn("old","old",300)]
        self.ob.turns.return_value = {"data":data}
        row = self.store.dialog("A")
        await self.bot.observe(row,True,bot.now())
        self.tg.send.assert_not_awaited()
        data[0]["items"].append({"type": "agentMessage","text": "after"})
        await self.bot.observe(row,False,bot.now())
        await self.bot.observe(row,False,bot.now())
        self.tg.send.assert_awaited_once()
        self.assertEqual(self.tg.send.call_args.args[0],9)
        self.assertIn("after", self.tg.send.call_args.args[1])
        self.ob.enqueue.assert_not_awaited()

    async def test_quota_mode_switch_is_independent_of_alerts(self):
        self.tg.panel.return_value = 88
        self.store.put("alerts", False)
        for enabled, label in ((True, "Лимиты · Одна карточка"), (False, "Лимиты · Отдельные сообщения")):
            await self.tap(9, "settings:quota_card")
            buttons = {action: text for line in self.tg.panel.await_args.args[2] for text, action in line}
            self.assertEqual(buttons["settings:quota_card"], label)
            self.assertEqual(self.store.get("quota_card_mode"), enabled)
            self.assertFalse(self.store.get("alerts"))
            self.assertTrue(buttons["confirm_send:on"].startswith("⚪"))

    async def test_repeated_confirmation_buttons_are_idempotent(self):
        self.tg.panel.return_value = 88
        for action, expected in (("confirm_send:off", False), ("confirm_send:off", False),
                                 ("confirm_send:on", True), ("confirm_send:on", True),
                                 ("confirm_send", True), ("confirm_send:invalid", True)):
            await self.tap(9, action)
            self.assertIs(self.store.get("confirm_send"), expected)
        self.ob.enqueue.assert_not_awaited()

    async def test_independent_notification_filters_and_no_backfill(self):
        self.tg.panel.return_value = 88
        self.tg.send.return_value = 89
        row = self.store.dialog("A")
        turn = {"id": "t", "startedAt": bot.now(), "items": [
            {"type": "reasoning", "summary": ["summary-one"]},
            {"type": "agentMessage", "phase": "commentary", "text": "working"},
        ]}
        self.ob.turns.return_value = {"data": [turn]}
        await self.tap(9, "settings:summaries")
        buttons = {action: label for line in self.tg.panel.await_args.args[2] for label, action in line}
        self.assertTrue(buttons["settings:summaries"].startswith("⚪"))
        self.assertTrue(buttons["settings:progress"].startswith("🟢"))
        self.assertFalse(self.store.get("summaries", True))
        self.bot = bot.Bot(self.tg, self.ob, self.store)
        await self.bot.observe(row, False, bot.now())
        self.tg.send.assert_awaited_once()
        self.assertIn("working", self.tg.send.await_args.args[1])
        await self.tap(9, "history")
        self.assertIn("summary-one", self.tg.send.await_args.args[1])
        self.tg.send.reset_mock()
        await self.tap(9, "settings:summaries")
        await self.tap(9, "settings:progress")
        turn["items"].extend([
            {"type": "reasoning", "summary": ["summary-two"]},
            {"type": "plan", "text": "hidden plan"},
            {"type": "agentMessage", "phase": "commentary", "text": "hidden progress"},
            {"type": "agentMessage", "phase": "partial_answer", "text": "hidden partial"},
            {"type": "agentMessage", "phase": "final_answer", "text": "ready"},
        ])
        await self.bot.observe(row, False, bot.now())
        await self.tap(9, "settings:progress")
        await self.bot.observe(row, False, bot.now())
        self.assertEqual(self.tg.send.await_count, 2)
        self.assertIn("summary-two", self.tg.send.await_args_list[0].args[1])
        self.assertIn("ready", self.tg.send.await_args_list[1].args[1])
        self.ob.enqueue.assert_not_awaited()

    async def test_filtered_updates_keep_questions_and_steer_replies(self):
        self.store.put("summaries", False)
        self.store.put("progress", False)
        self.store.put("follow:A", {"turn": "t", "hash": bot.fingerprint("edit"), "mid": 77, "topic": 9})
        turn = {"id": "t", "startedAt": bot.now(), "items": [
            {"type": "userMessage", "content": [{"type": "text", "text": "edit"}]},
            {"type": "reasoning", "summary": ["skip"]},
            {"type": "agentMessage", "phase": "commentary", "text": "acknowledged"},
            {"type": "agentMessage", "phase": "commentary", "questions": [{"title": "Which one?"}]},
            {"type": "agentMessage", "phase": "final_answer", "text": "All done?"},
        ]}
        self.ob.turns.return_value = {"data": [turn]}
        self.tg.send.return_value = 90
        with patch("relay.questions.active_sessions", AsyncMock(return_value={})):
            await self.bot.observe(self.store.dialog("A"), False, bot.now())
        sent = self.tg.send.await_args_list
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[0].kwargs["reply_to"], 77)
        self.assertIsNone(self.store.get("follow:A"))
        self.assertIn("Which one?", sent[1].args[1])
        self.assertIn("All done?", sent[2].args[1])
        self.assertEqual(len(self.bot.inbox.cards), 1)

    async def test_no_history_for_old_thread_reopened(self):
        self.ob.turns.return_value={"data":[{"id": "old","startedAt": bot.now()-600,
                        "completedAt": bot.now()-500,"items": [{"type": "agentMessage","text": "past"}]}]}
        for _ in range(2):
            await self.bot.observe(self.store.dialog("A"),False,bot.now())
        self.tg.send.assert_not_awaited()

    async def test_first_after_steer_is_audible_reply_and_records_receipt(self):
        from relay.formatting import format_parts
        self.tg.send.return_value = 121
        self.store.remember("A", "demo · Пример **А**", 1)
        binding = ("mock", "live")
        key = self.bot.draft(9, "A", "write", binding, "проверь", 77)
        with patch("bot.live_action", AsyncMock(return_value="ok")):
            await self.bot.apply(9, "A", "steer", key)
        marker = self.store.get("follow:A")
        self.assertNotIn("проверь", str(marker))
        self.store.put("head:A", "live")
        # A service restart occurs before the first public response.
        relay = bot.Bot(self.tg, self.ob, self.store)
        turn = {"id":"live","items":[
            {"type": "agentMessage", "phase": "commentary", "text": "До"},
            {"type": "userMessage", "content": [{"type": "text","text": "проверь"}]},
            {"type": "reasoning", "summary": ["Сводка"]},
            {"type": "agentMessage", "phase": "commentary", "text": "После"},
            {"type": "agentMessage", "phase": "commentary", "text": "Ещё"}]}
        self.ob.turns.return_value = {"data":[turn]}
        for _ in range(2):
            await relay.observe(self.store.dialog("A"), False, bot.now())
        calls = self.tg.send.await_args_list
        self.assertEqual([x.args[3] for x in calls], [True, True, False, True])
        self.assertEqual([x.kwargs["reply_to"] for x in calls], [None, None, 77, None])
        rendered = format_parts(calls[2].args[1])[0][0]
        self.assertEqual(rendered, "💬 Ход работы\nПример **А**\n\nПосле")
        self.assertIsNone(self.store.get("follow:A"))
        receipts = self.store.db.execute("SELECT topic,mid,quiet,sent_at FROM seen WHERE quiet=0").fetchall()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(tuple(receipts[0])[:3], (9,121,0))
        self.assertGreater(receipts[0]["sent_at"], 0)
        self.store.remember("A", "demo · Пример В", 2)
        await relay.observe(self.store.dialog("A"), False, bot.now())
        self.assertEqual(self.tg.send.await_count, 4)

    async def test_stale_action_leaves_no_marker(self):
        key = self.bot.draft(9, "A", "write", ("mock","old"), "слово", 77)
        with patch("bot.live_action", AsyncMock(return_value="stale")):
            await self.bot.apply(9, "A", "steer", key)
        self.assertIsNone(self.store.get("follow:A"))
        self.ob.enqueue.assert_not_awaited()

    async def test_unchanged_scan_only_writes_the_checkpoint_and_still_delivers(self):
        self.ob.threads.return_value = {"data": []}
        turn = {"id": "t", "startedAt": bot.now(), "items": []}
        self.ob.turns.return_value = {"data": [turn]}
        self.tg.send.return_value = 123
        with patch("bot.active_sessions", return_value={"A": ("sock", "t")}):
            await self.bot.scan(initial=True)
            changes = self.store.db.total_changes
            await self.bot.scan()
            self.assertEqual(self.store.db.total_changes - changes, 1)
            turn["items"].append({"type": "agentMessage", "phase": "final_answer", "text": "Done"})
            await self.bot.scan()
            await self.bot.scan()
        self.tg.send.assert_awaited_once()
        self.assertIn("Done", self.tg.send.await_args.args[1])

    async def test_final_after_turn_stops_with_lagging_index(self):
        self.store.put("initialized", True)
        self.store.put("head:A", "t")
        self.store.db.execute("UPDATE dialogs SET scanned=0")
        self.tg.send.return_value = 123
        self.ob.threads.return_value = {"data":[]}
        turn = {"id": "t", "startedAt": bot.now()-180, "items": []}
        self.ob.turns.return_value = {"data":[turn]}
        live = {"A":("sock","t")}
        with patch("bot.active_sessions",AsyncMock(return_value=live)):
            await self.bot.scan()
            live.clear()
            await self.bot.scan()
            turn["items"].append({"type": "agentMessage","phase": "final_answer","text": "Финал"})
            await self.bot.scan()
            await self.bot.scan()
        self.tg.send.assert_awaited_once()
        self.assertIn("Финал",self.tg.send.await_args.args[1])
        self.assertEqual(self.tg.send.await_args.args[0],9)

    async def test_retry_does_not_block_another_dialog_or_skip_late_answer(self):
        self.store.put("initialized",True)
        started = bot.now()
        def page(tid, cursor=None):
            return {"data":[{"id": tid,"startedAt": started,"items": [
                {"type": "agentMessage","phase": "final_answer","text": tid}]}]}
        self.ob.turns.side_effect = page
        self.ob.threads.return_value = {"data":[{"id": i, "updatedAt": started, "source": "vscode"}
                                                  for i in ("B","A")]}
        self.tg.send.side_effect = [bot.ApiError({"error_code":500}), 103, 104]
        with patch("bot.active_sessions",AsyncMock(return_value={})):
            with self.assertLogs(level="WARNING"):
                await self.bot.scan()
            self.assertEqual([x.args[0] for x in self.tg.send.await_args_list],[9,10])
            self.ob.threads.return_value = {"data":[]}
            with patch("bot.now",return_value=started+70):
                self.store.put("last_scan",started+65)
                await self.bot.scan()
                await self.bot.scan()
            self.assertEqual([x.args[0] for x in self.tg.send.await_args_list],[9,10,9])
            self.assertFalse(self.bot.retry_scan)

    async def test_manual_load_does_not_add_prompt(self):
        with patch("bot.ensure_loaded", AsyncMock(return_value="resumed")) as load:
            await self.tap(10,"load")
            load.assert_awaited_once_with("B")
        self.ob.enqueue.assert_not_awaited()
        self.assertIn("загружен", self.tg.send.await_args.args[1])

    async def test_first_chunk_only_replies_to_original(self):
        tg = Telegram("mock", 123)
        tg.output = AsyncMock(return_value={"message_id":321})
        await tg.send(9,"Ответ " * 900, reply_to=77)
        first, rest = tg.output.await_args_list
        self.assertFalse(first.kwargs["disable_notification"])
        self.assertEqual(first.kwargs["message_thread_id"],9)
        self.assertEqual(first.kwargs["reply_parameters"], {"message_id":77,"allow_sending_without_reply":True})
        self.assertNotIn("reply_parameters",rest.kwargs)

    async def test_locate_avoids_ambiguous_window_or_duplicate_resume(self):
        from pathlib import Path

        from relay import codex_link
        paths = [Path("/test/1.sock"),Path("/test/2.sock")]
        loaded = {}
        def request(path, data):
            if data["op"] == "list":
                return {"active":{}, "known":[]}
            if data["op"] == "locate":
                return {"ok":True,"status": loaded.get(path,"notLoaded")}
            self.fail("unexpected resume")
        with patch("relay.codex_link.STATE") as state, patch("relay.codex_link.request", side_effect=request):
            (state / "bridge").glob.return_value = paths
            self.assertEqual(await codex_link.ensure_loaded("B"), "ambiguous")
            loaded[paths[1]] = "idle"
            self.assertEqual(await codex_link.ensure_loaded("B"), "idle")
            loaded[paths[0]] = "active"
            self.assertEqual(await codex_link.ensure_loaded("B"), "ambiguous")

    async def test_parallel_topic_names_for_answers_questions_and_history(self):
        from relay.formatting import format_parts
        self.tg.send.return_value = 333
        for tid, topic, title, text, label in (("A",9,"Пример А","Готово.","✅ Ответ"),
                                                 ("B",10,"Пример Б","Продолжить?","🟠 Вопрос от Codex")):
            self.store.remember(tid, "demo · " + title, bot.now())
            turn = {"id": tid,"startedAt": bot.now(),"items": [
                {"type": "agentMessage","phase": "final_answer","text": text}]}
            self.ob.turns.return_value = {"data":[turn]}
            await self.bot.observe(self.store.dialog(tid),False,bot.now())
            event = self.tg.send.await_args
            self.assertEqual(event.args[0], topic)
            self.assertFalse(event.args[3])
            self.assertEqual(format_parts(event.args[1])[0][0], f"{label}\n{title}\n\n{text}")
            if tid == "B":
                self.assertIn("reply", str(event.args[2]))
            await self.tap(topic,"history")
            recent = self.tg.send.await_args
            self.assertEqual(recent.args[0], topic)
            self.assertIn(f"\n{title}\n\n{text}",format_parts(recent.args[1])[0][0])

    async def test_cold_editor_is_distinct_from_rejection_and_wrong_project(self):
        from pathlib import Path

        from relay import codex_link
        known, reason = [], "project"
        async def rpc(path, msg):
            if msg["op"] == "list":
                return {"active": {}, "known": known}
            self.assertEqual(msg["op"], "locate")
            return {"ok":False, "error":reason}
        with patch("relay.codex_link.STATE") as state, patch("relay.codex_link.request", side_effect=rpc):
            (state / "bridge").glob.return_value = [Path("/test/1.sock")]
            self.assertEqual(await codex_link.ensure_loaded("B"), "cold")
            known.append("A")
            self.assertEqual(await codex_link.ensure_loaded("B"), "project")
            reason = "rejected"
            self.assertEqual(await codex_link.ensure_loaded("B"), "rejected")

    async def test_only_unchanged_pending_queue_can_resume(self):
        self.ob.queued.return_value = [{"id":"one"}]
        with patch("bot.ensure_loaded", AsyncMock(side_effect=["cold","busy","resumed"])) as load:
            await self.tap(10,"load")
            self.assertIn("10 минут", self.tg.send.await_args.args[1])
            for _ in range(3):
                await self.bot.retry_loads()
            self.assertFalse(self.bot.pending_loads)
            self.assertEqual(load.await_count, 3)
        self.ob.enqueue.assert_not_awaited()

    async def test_no_retry_after_edit_with_same_submission_id(self):
        item = {"id": "one", "input": [{"type": "text", "text": "original"}]}
        self.ob.queued.return_value = [item]
        with patch("bot.ensure_loaded", AsyncMock(return_value="cold")) as load:
            await self.bot.load_dialog("B", "one")
            self.assertIn("B", self.bot.pending_loads)
            item["input"][0]["text"] = "changed in VS Code"
            await self.bot.retry_loads()
            self.assertNotIn("B", self.bot.pending_loads)
            load.assert_awaited_once_with("B")

    async def test_no_retry_after_queue_change_expiry_or_uncertain_resume(self):
        for state, updated, delta in (("cold",[],0),("project",[{"id":"other"}],0),
                                      ("offline",[{"id":"one"}],601),("unconfirmed",[{"id":"one"}],0),
                                      ("ambiguous",[{"id":"one"}],0)):
            self.ob.queued.return_value = [{"id":"one"}]
            with patch("bot.ensure_loaded", AsyncMock(return_value=state)) as load:
                await self.bot.load_dialog("B")
                self.ob.queued.return_value = updated
                with patch("bot.now",return_value=bot.now()+delta):
                    await self.bot.retry_loads()
                self.assertFalse(self.bot.pending_loads)
                load.assert_awaited_once_with("B")
        self.ob.enqueue.assert_not_awaited()

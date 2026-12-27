"""Local owner, multiple topics, and a disposable editor queue."""
import unittest
from unittest.mock import AsyncMock, patch

import bot
from relay import codex_link, i18n
from relay.storage import Store, public_items
from relay.telegram_api import ApiError, Telegram, keyboard


def entry(key, text="hello"):
    return {"id": key, "input": [{"type": "text", "text": text}]}


def action(rows, name):
    return next(key for row in rows for _, key in row if key.partition(":")[0] == name)


class Controls(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.db = Store(":memory:")
        self.addCleanup(self.db.db.close)
        for tid, topic in [("A", 9), ("B", 10)]:
            self.db.remember(tid, "Project", bot.now())
            self.db.db.execute("UPDATE dialogs SET topic=? WHERE tid=?", (topic, tid))
        self.tg, self.editor = AsyncMock(owner=123, bot_id=42), AsyncMock()
        self.tg.send.return_value = 41
        self.tg.panel.return_value = 71
        self.editor.queued.return_value = [entry("one"), entry("two")]
        self.client = bot.Bot(self.tg, self.editor, self.db)
        self.active = self.enterContext(patch("relay.codex_link.active_sessions", return_value={"A": ("sock", "t1")}))
        self.enterContext(patch("bot.active_sessions", self.active))
        self.rpc = self.enterContext(patch("relay.codex_link.request", return_value={"ok": True}))
        self.start = self.enterContext(patch("relay.queue_ops.resume_queue", return_value="ok"))
        self.load = self.enterContext(patch("bot.ensure_loaded", return_value="idle"))

    def message(self, mid, topic=9, sender=123):
        return {"chat": {"type": "private", "id": 123}, "message_thread_id": topic,
                "message_id": mid, "from": {"id": sender}, "date": bot.now()}

    async def tap(self, data, mid=41, topic=9, sender=123):
        await self.client.handle({"callback_query": {"id": "test", "from": {"id": sender}, "data": data,
                                                      "message": self.message(mid, topic, 42)}})

    async def send(self, text):
        await self.client.handle({"message": dict(self.message(54), text=text)})

    async def attach(self):
        await self.client.post("A", "Work", dialog=True, toolbar=True)
        await self.client.quick.refresh()
        rows = self.tg.set_buttons.await_args.args[1]
        self.assertIn("Очередь · 2", str(rows))
        self.assertEqual(len(rows), 2)
        self.assertEqual(action(rows, "model"), "model")
        return action(rows, "halt")

    async def test_no_visible_toolbar_skips_editor_but_clears_retired_buttons(self):
        quick = self.client.quick
        await quick.refresh()
        quick.attach("A", 9, 40, [])
        quick.attach("A", 9, 41, [])
        self.db.db.execute("UPDATE dialogs SET muted=1 WHERE tid='A'")
        await quick.refresh()
        self.active.assert_not_awaited()
        self.editor.queued.assert_not_awaited()
        self.tg.clear_buttons.assert_awaited_once_with(40)
        self.db.db.execute("UPDATE dialogs SET muted=0 WHERE tid='A'")
        await quick.refresh()
        self.active.assert_awaited_once()
        self.editor.queued.assert_awaited_once_with("A")
        self.tg.clear_buttons.assert_awaited_once_with(40)

    async def test_quick_stop_once_same_message_same_topic_same_task(self):
        halt = await self.attach()
        await self.tap(halt, mid=40)
        await self.tap(halt, topic=10)
        await self.tap(halt, sender=12)
        self.rpc.assert_not_awaited()
        self.client.pending_loads["A"] = (bot.now() + 100, ("one", "two"))
        await self.tap(halt)
        await self.tap(halt)
        self.rpc.assert_awaited_once_with("sock", {"op": "stop", "threadId": "A", "turnId": "t1"})
        self.assertTrue(self.client.queue.paused("A"))
        self.assertFalse(self.client.queue.paused("B"))
        self.assertFalse(self.client.pending_loads)
        self.editor.remove_queued.assert_not_awaited()
        self.active.return_value = {}
        self.client = bot.Bot(self.tg, self.editor, self.db)
        await self.client.quick.refresh()
        rows = self.tg.set_buttons.await_args.args[1]
        self.assertNotIn("halt:", str(rows))
        resume = action(rows, "resume_queue")
        await self.tap(resume, topic=10)
        self.start.assert_not_awaited()
        await self.tap(resume)
        await self.tap(resume)
        self.start.assert_awaited_once_with("A", "one", self.client.queue.snapshot([entry("one")]))
        self.assertFalse(self.client.queue.paused("A"))
        self.editor.enqueue.assert_not_awaited()

    async def test_stale_stop_and_lost_rpc_do_not_claim_success(self):
        halt = await self.attach()
        self.active.return_value["A"] = ("sock", "t2")
        await self.tap(halt)
        self.rpc.assert_not_awaited()
        self.assertFalse(self.client.queue.paused("A"))
        await self.client.quick.refresh()
        new = action(self.tg.set_buttons.await_args.args[1], "halt")
        self.assertNotEqual(new, halt)
        self.rpc.side_effect = TimeoutError()
        await self.tap(new)
        self.assertIn("не подтверждена", self.tg.call.await_args.kwargs["text"])
        self.assertFalse(self.client.queue.paused("A"))

    async def test_unchanged_layout_not_edited_and_latest_panel_survives_restart(self):
        halt = await self.attach()
        await self.client.quick.refresh()
        self.tg.set_buttons.assert_awaited_once()
        self.tg.send.return_value = 55
        await self.client.post("A", "Progress", dialog=True, toolbar=True)
        await self.client.quick.refresh()
        self.tg.clear_buttons.assert_awaited_once_with(41)
        await self.tap(halt)
        self.rpc.assert_not_awaited()
        self.active.return_value = {}
        self.editor.queued.return_value = []
        await self.client.quick.refresh()
        mid, rows = self.tg.set_buttons.await_args.args
        self.assertEqual(mid, 55)
        self.assertIn("Очередь · 0", str(rows))
        self.assertNotIn("halt", str(rows))
        self.client = bot.Bot(self.tg, self.editor, self.db)
        await self.client.quick.refresh()
        self.assertEqual(self.tg.set_buttons.await_count, 2)
        self.editor.queued.side_effect = TimeoutError()
        await self.client.quick.refresh()
        self.assertNotIn("Очередь · 0", str(self.tg.set_buttons.await_args.args))

    async def test_no_destructive_fallback_after_missing_answer_or_on_special_card(self):
        await self.attach()
        self.tg.set_buttons.side_effect = ApiError({"error_code": 400, "description": "message to edit not found"})
        self.active.return_value = {}
        await self.client.quick.refresh()
        await self.client.quick.refresh()
        self.assertEqual(self.tg.set_buttons.await_count, 2)
        self.tg.send.assert_awaited_once()
        self.db.put("toolbar:A", None)
        turn = {"id": "t", "items": [{"type": "agentMessage", "questions": [{"title": "choose"}]}]}
        key, _, _ = next(public_items(turn))
        self.db.mark("A", key, (9, 60, bot.now(), True))
        self.client.quick.adopt(self.db.dialog("A"), [(turn, False)])
        self.assertIsNone(self.db.get("toolbar:A"))
        turn["items"].append({"type": "agentMessage", "text": "OK"})
        key = list(public_items(turn))[-1][0]
        self.db.mark("A", key, (9, 70, bot.now(), False))
        self.db.mark("A", "owner-message", (9, 71, bot.now(), True))
        self.client.quick.adopt(self.db.dialog("A"), [(turn, False)])
        self.assertEqual(self.db.get("toolbar:A")["mid"], 70)

    async def test_new_messages_and_drafts_do_not_load_a_paused_chat(self):
        self.client.queue.pause("A", "t1")
        self.active.return_value = {}
        self.editor.enqueue.return_value = "new"
        await self.send("test")
        self.assertIn("паузе", self.tg.send.await_args.args[1])
        self.assertNotIn("promote:", str(self.tg.send.await_args.args[2]))
        self.assertIn("resume_queue:", str(self.tg.send.await_args.args[2]))
        self.db.put("confirm_send", True)
        await self.send("draft")
        await self.tap("enqueue:" + next(iter(self.client.drafts)))
        self.assertEqual(self.editor.enqueue.await_count, 2)
        self.assertTrue(self.client.queue.paused("A"))
        self.load.assert_not_awaited()
        self.start.assert_not_awaited()

    async def test_stale_queue_panel_never_starts_replacement_after_editor_change(self):
        self.client.queue.pause("A", "t1")
        await self.send("/queue")
        rows = self.tg.panel.await_args.args[2]
        key = action(rows, "resume_queue")
        self.assertLessEqual(len(key.encode()), 64)
        self.editor.queued.return_value.reverse()
        await self.tap(key, mid=71)
        self.start.assert_not_awaited()
        self.assertIn("устарела", self.tg.call.await_args.kwargs["text"])
        await self.tap(action(self.tg.panel.await_args.args[2], "resume_queue"), mid=71)
        self.start.assert_awaited_once_with("A", "two", self.client.queue.snapshot([entry("two")]))
        self.assertNotIn("Пауза", self.tg.panel.await_args.args[1])
        self.editor.enqueue.assert_not_awaited()

    async def test_stale_and_partial_clear_never_remove_new_entries(self):
        existing = [entry("one"), entry("two")]
        self.editor.queued.return_value = [entry("one", "changed"), entry("two")]
        for operation in ("remove", "clear", "down", "edit"):
            self.assertFalse(await self.client.queue.change("A", existing, operation, "one", "edit"))
        self.editor.remove_queued.assert_not_awaited()
        self.editor.edit_queued.assert_not_awaited()
        self.editor.reorder_queued.assert_not_awaited()
        self.editor.remove_queued.return_value = True
        self.editor.queued.side_effect = [existing, [entry("two"), entry("new")]]
        self.assertFalse(await self.client.queue.change("A", existing, "clear"))
        self.editor.remove_queued.assert_awaited_once_with("A", "one")

    async def test_lagging_history_does_not_clear_new_pause(self):
        async def late(tid, cursor):
            self.client.queue.pause(tid, "t2")
            return {"data": [{"id": "t1", "status": "completed", "items": []}]}
        self.editor.turns.side_effect = late
        await self.client.observe(self.db.dialog("A"), False, 0)
        self.assertTrue(self.client.queue.paused("A"))
        self.client.quick.update({"A": ("sock", "t3")})
        self.assertFalse(self.client.queue.paused("A"))

    async def test_old_bridge_and_uncertain_start_never_resubmit(self):
        with patch("relay.codex_link.ensure_loaded", return_value="idle"), \
                patch("relay.codex_link.project_window", return_value="sock"):
            info = {"known": ["A"], "active": {}, "canResumeQueue": True}
            self.rpc.return_value = info
            snapshot = self.client.queue.snapshot([entry("one")])
            self.assertEqual(await codex_link.resume_queue("A", "one", snapshot), "reload")
            self.rpc.side_effect = [dict(info, canCheckQueueHead=True), TimeoutError()]
            self.assertEqual(await codex_link.resume_queue("A", "one", snapshot), "unconfirmed")
            self.assertEqual(self.rpc.await_count, 3)
            self.rpc.assert_awaited_with("sock", {"op": "resume_queue", "threadId": "A",
                                                  "submissionId": "one", "headSnapshot": snapshot})

    async def test_keyboard_update_edits_only_markup(self):
        tg = Telegram("mock", 123)
        tg.output = AsyncMock()
        rows = [[("Stop", "halt:abc"), ("Resume", "resume_queue:def")]]
        await tg.set_buttons(55, rows)
        tg.output.assert_awaited_once_with("editMessageReplyMarkup", message_id=55, reply_markup=keyboard(rows))
        self.assertEqual([x["style"] for x in keyboard(rows)["inline_keyboard"][0]], ["danger", "success"])

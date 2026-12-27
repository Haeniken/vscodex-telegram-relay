"""Telegram input, queue receipts and their single-use actions without a running editor."""
import unittest
from unittest.mock import AsyncMock, patch

import bot
from relay import i18n
from relay.codex_link import Observer
from relay.questions import Card
from relay.storage import Store
from relay.telegram_api import ApiError


class AutoQueue(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        for tid, topic in (("A", 9), ("B", 10)):
            self.store.remember(tid, "Example", bot.now())
            self.store.db.execute("UPDATE dialogs SET topic=? WHERE tid=?", (topic, tid))
        self.binding = ("window", "turn")
        self.active = self.enterContext(patch("bot.active_sessions", return_value={"A": self.binding}))
        self.live = self.enterContext(patch("bot.live_action", return_value="ok"))
        self.load = self.enterContext(patch("bot.ensure_loaded", return_value="resumed"))
        self.tg = AsyncMock(owner=42, bot_id=2, username="RelayBot")
        self.tg.send.return_value = self.tg.panel.return_value = 55
        self.editor = AsyncMock()
        self.editor.enqueue.return_value = "ours"
        self.editor.queued.return_value = [
            {"id": key, "input": [{"type": "text", "text": "hello"}]} for key in ("other", "ours")]
        self.editor.remove_queued.return_value = True
        self.client = bot.Bot(self.tg, self.editor, self.store)
        self.client.home = 7

    async def dispatch(self, text, topic=9, *, tap=False, source=55):
        message = {"message_thread_id": topic, "date": bot.now(), "message_id": source if tap else 54,
                   "chat": {"type": "private", "id": 42}, "from": {"id": 2 if tap else 42}}
        if tap:
            await self.client.handle({"callback_query": {"id": "c", "from": {"id": 42},
                                                        "message": message, "data": text}})
        else:
            await self.client.handle({"message": dict(message, text=text)})

    async def submit(self, topic=9):
        self.tg.send.reset_mock()
        await self.dispatch("hello", topic)
        return {key.partition(":")[0]: key for send in self.tg.send.await_args_list
                if len(send.args) >= 3 for row in send.args[2] for _, key in row}

    async def test_idle_queues_directly_and_withdraws_only_the_matching_submission(self):
        actions = await self.submit(10)
        self.editor.enqueue.assert_awaited_once_with("B", "hello")
        self.load.assert_awaited_once_with("B")
        self.assertNotIn("promote", actions)
        await self.dispatch(actions["withdraw"], 10, tap=True)
        await self.dispatch(actions["withdraw"], 10, tap=True)
        self.editor.remove_queued.assert_awaited_once_with("B", "ours")
        self.live.assert_not_awaited()

    async def test_confirmation_setting_switches_between_drafts_and_auto_queue(self):
        await self.dispatch("confirm_send:on", 7, tap=True)
        self.assertTrue(self.store.get("confirm_send"))
        actions = await self.submit()
        self.assertTrue({"steer", "enqueue", "cancel"} <= actions.keys())
        self.editor.enqueue.assert_not_awaited()
        await self.dispatch("confirm_send:off", 7, tap=True)
        self.assertIn("withdraw", await self.submit())
        self.editor.enqueue.assert_awaited_once_with("A", "hello")

    async def test_promotion_is_scoped_to_topic_and_single_use(self):
        actions = await self.submit()
        await self.dispatch(actions["promote"], 10, tap=True)
        await self.dispatch(actions["promote"], tap=True, source=99)
        await self.dispatch(actions["withdraw"] + "x", tap=True)
        self.editor.remove_queued.assert_not_awaited()
        self.live.assert_not_awaited()
        await self.dispatch(actions["promote"], tap=True)
        await self.dispatch(actions["promote"], tap=True)
        await self.dispatch(actions["withdraw"], tap=True)
        self.editor.remove_queued.assert_awaited_once_with("A", "ours")
        self.live.assert_awaited_once_with(self.binding, "steer", "A", "hello")
        self.editor.enqueue.assert_awaited_once_with("A", "hello")

    async def test_expired_buttons_leave_the_queue_and_task_untouched(self):
        actions = await self.submit()
        with patch("bot.now", return_value=bot.now() + bot.LIFETIME + 1):
            for op in ("withdraw", "promote"):
                await self.dispatch(actions[op], tap=True)
        self.editor.remove_queued.assert_not_awaited()
        self.live.assert_not_awaited()

    async def test_new_turn_cannot_take_the_previous_turn_correction(self):
        actions = await self.submit()
        self.active.return_value = {"A": ("window", "next-turn")}
        await self.dispatch(actions["promote"], tap=True)
        self.editor.remove_queued.assert_not_awaited()
        self.live.assert_not_awaited()
        await self.dispatch(actions["withdraw"], tap=True)
        self.editor.remove_queued.assert_awaited_once_with("A", "ours")

    async def test_only_the_queue_receipt_is_deleted_when_taken_by_editor(self):
        actions = await self.submit()
        await self.client.refresh_tickets()
        self.tg.call.assert_not_awaited()
        self.editor.queued.return_value = []
        await self.client.refresh_tickets()
        await self.client.refresh_tickets()
        self.tg.call.assert_awaited_once_with("deleteMessage", message_id=55)
        self.tg.clear_buttons.assert_not_awaited()
        await self.dispatch(actions["promote"], tap=True)
        self.live.assert_not_awaited()
        self.editor.remove_queued.assert_not_awaited()

    async def test_expired_controls_do_not_delete_a_waiting_receipt(self):
        await self.submit()
        with patch("bot.now", return_value=bot.now() + bot.LIFETIME + 1):
            await self.client.refresh_tickets()
            self.tg.clear_buttons.assert_awaited_once_with(55)
            self.tg.call.assert_not_awaited()
            self.editor.queued.return_value = []
            await self.client.refresh_tickets()
        self.tg.call.assert_awaited_once_with("deleteMessage", message_id=55)

    async def test_restart_recovers_only_the_receipt_not_its_actions(self):
        actions = await self.submit(10)
        saved = str(self.store.queue_receipts())
        self.assertNotIn("hello", saved)
        self.assertNotIn(actions["withdraw"].partition(":")[2], saved)
        self.client = bot.Bot(self.tg, self.editor, self.store)
        self.assertFalse(self.client.tickets)
        self.editor.queued.side_effect = [TimeoutError(), []]
        await self.client.refresh_tickets()
        self.tg.call.assert_not_awaited()
        await self.client.refresh_tickets()
        self.tg.call.assert_awaited_once_with("deleteMessage", message_id=55)
        self.assertFalse(self.store.queue_receipts())

    async def test_callback_results_and_editor_errors_stay_visible(self):
        for action in ("promote", "withdraw"):
            actions = await self.submit()
            await self.dispatch(actions[action], tap=True)
            self.assertFalse(self.store.queue_receipts())
        self.load.return_value = "offline"
        await self.submit(10)
        self.editor.queued.return_value = []
        await self.client.refresh_tickets()
        self.assertFalse(self.store.queue_receipts())
        self.assertFalse([c for c in self.tg.call.await_args_list if c.args[0] == "deleteMessage"])

    async def test_queue_read_race_does_not_remove_cancellation_result(self):
        actions = await self.submit()

        async def taken(tid):
            self.assertEqual(tid, "A")
            self.editor.queued.side_effect = None
            await self.dispatch(actions["withdraw"], tap=True)
            return []

        self.editor.queued.side_effect = taken
        await self.client.refresh_tickets()
        self.editor.remove_queued.assert_awaited_once()
        self.assertFalse(self.store.queue_receipts())
        self.assertFalse([c for c in self.tg.call.await_args_list if c.args[0] == "deleteMessage"])

    async def test_delete_is_bounded_and_never_resubmits_text(self):
        self.editor.queued.return_value = []
        self.tg.call.side_effect = TimeoutError()
        await self.submit()
        for _ in range(5):
            await self.client.refresh_tickets()
        self.assertEqual(self.tg.call.await_count, 3)
        self.assertFalse(self.store.queue_receipts())
        self.editor.enqueue.assert_awaited_once_with("A", "hello")
        self.tg.call.reset_mock()
        self.tg.call.side_effect = ApiError({"error_code": 400, "description": "message to delete not found"})
        await self.submit()
        await self.client.refresh_tickets()
        await self.client.refresh_tickets()
        self.tg.call.assert_awaited_once_with("deleteMessage", message_id=55)

    async def test_queue_listing_rejects_invalid_pages(self):
        stub = AsyncMock()
        for page in (None, [], {}, {"data": None}, {"data": "invalid"}):
            stub._call.return_value = page
            with self.assertRaisesRegex(ValueError, "Invalid queue page"):
                await Observer.queued(stub, "A")

    async def test_queue_listing_follows_pages_and_rejects_bad_cursors(self):
        stub = AsyncMock()
        stub._call.side_effect = [
            {"data":[{"id":"other"}], "nextCursor":"next"},
            {"data":[{"id":"ours"}], "nextCursor":None}]
        self.assertEqual(await Observer.queued(stub, "A"), [{"id":"other"}, {"id":"ours"}])
        self.assertEqual(stub._call.await_args.kwargs["cursor"], "next")
        for cursor in (False, "", "same"):
            stub._call.side_effect = [{"data":[], "nextCursor":cursor}] * 2
            with self.assertRaises(ValueError):
                await Observer.queued(stub, "A")

    async def test_turn_changes_during_removal_or_steering_reply_is_lost(self):
        for result, count in (("stale", 2), ("timeout", 1)):
            self.editor.enqueue.reset_mock()
            self.live.return_value = result
            actions = await self.submit()
            await self.dispatch(actions["promote"], tap=True)
            await self.dispatch(actions["promote"], tap=True)
            self.assertEqual(self.editor.enqueue.await_count, count)
            self.editor.enqueue.assert_awaited_with("A", "hello")

    async def test_missing_or_unconfirmed_removal_never_steers_or_resubmits(self):
        self.editor.remove_queued.side_effect = [False, TimeoutError()]
        for _ in range(2):
            actions = await self.submit()
            await self.dispatch(actions["promote"], tap=True)
        self.assertEqual(self.editor.remove_queued.await_count, 2)
        self.assertEqual(self.editor.enqueue.await_count, 2)
        self.live.assert_not_awaited()

    async def test_edited_or_consumed_submission_is_left_alone(self):
        queued = self.editor.queued.return_value
        queued[1]["input"][0]["text"] = "changed"
        self.editor.queued.side_effect = [queued, queued[:1]]
        for op in ("withdraw", "promote"):
            actions = await self.submit()
            await self.dispatch(actions[op], tap=True)
        self.editor.remove_queued.assert_not_awaited()
        self.live.assert_not_awaited()

    async def test_commands_and_blank_text_are_neither_prompts_nor_answers(self):
        inputs = ("/menu", "/settings@relaybot", "/status", "/model some-name", " /unexpected arg ",
                  "/unknown@otherbot", "/unknown\nhello", "  \t\n")
        for text in inputs:
            await self.dispatch(text)
        self.editor.enqueue.assert_not_awaited()
        card = Card("A", "turn", [{"title": "Choose a value"}], topic=9, mid=55)
        self.client.inbox.cards[card.key] = card
        await self.dispatch(f"q:{card.key}:0:text", tap=True)
        for text in inputs:
            await self.dispatch(text)
            self.assertIn(9, self.client.inbox.typing)
            self.assertFalse(card.answers)
        await self.dispatch("answer")
        self.assertEqual(card.answers, ["answer"])
        self.editor.enqueue.assert_not_awaited()
        self.live.assert_not_awaited()

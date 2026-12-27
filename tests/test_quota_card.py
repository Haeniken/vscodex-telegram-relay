"""Quota notifications with disposable SQLite and a stubbed Telegram transport."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import bot
from relay import i18n, limits
from relay.storage import Store
from relay.telegram_api import ApiError, Telegram


def snapshot(used, reset=3600):
    return {"rateLimits": {
        "primary": {"usedPercent": used, "windowDurationMins": 300, "resetsAt": reset},
        "secondary": {"usedPercent": 10, "windowDurationMins": 10080, "resetsAt": 604800}}}


class QuotaCard(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.enterContext(patch("bot.now", return_value=123))
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "quota.sqlite"
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.db.close())
        self.tg = Telegram(None, 42)
        self.tg.output = AsyncMock(return_value={"message_id": 11})
        self.editor = AsyncMock()
        self.client = bot.Bot(self.tg, self.editor, self.store)

    async def read(self, response, topic=7):
        self.client.home = topic
        self.editor.quota.return_value = response
        await self.client.quota()

    async def test_separate_messages_by_default_group_changes_per_check(self):
        await self.read(snapshot(1))
        await self.read(snapshot(1))
        self.tg.output.assert_not_awaited()
        both = snapshot(2)
        both["rateLimits"]["secondary"]["usedPercent"] = 11
        await self.read(both)
        self.tg.output.assert_awaited_once()
        first = self.tg.output.await_args
        self.assertEqual(first.args[0], "sendMessage")
        self.assertEqual(first.kwargs["message_thread_id"], 7)
        self.assertIn("99% → 98%", first.kwargs["text"])
        self.assertIn("90% → 89%", first.kwargs["text"])
        await self.read(both)
        self.tg.output.assert_awaited_once()
        await self.read(snapshot(3))
        self.assertEqual(self.tg.output.await_count, 2)
        self.assertEqual(self.tg.output.await_args.args[0], "sendMessage")
        self.assertFalse(self.store.get("quota_card"))

    async def test_no_backfill_after_missing_topic_or_disabled_alerts(self):
        await self.read(snapshot(1))
        await self.read(snapshot(2), topic=None)
        await self.read(snapshot(2))
        self.store.put("alerts", False)
        await self.read(snapshot(3))
        self.store.put("alerts", True)
        await self.read(snapshot(3))
        self.tg.output.assert_not_awaited()
        await self.read(snapshot(4))
        self.tg.output.assert_awaited_once()
        self.assertIn("97% → 96%", self.tg.output.await_args.kwargs["text"])

    async def test_switch_modes_without_replaying_counts_or_duplicating_cards(self):
        await self.read(snapshot(1))
        await self.read(snapshot(2))
        self.store.put("quota_card_mode", True)
        await self.read(snapshot(2))
        await self.read(snapshot(3))
        self.store.put("quota_card_mode", False)
        await self.read(snapshot(4))
        self.store.put("quota_card_mode", True)
        await self.read(snapshot(5))
        self.assertEqual([call.args[0] for call in self.tg.output.await_args_list],
                         ["sendMessage", "sendMessage", "sendMessage", "editMessageText"])
        self.assertIn("97% → 96%", self.tg.output.await_args_list[2].kwargs["text"])
        self.assertEqual(self.tg.output.await_args.kwargs["message_id"], 11)

    async def test_one_message_across_usage_changes_resets_and_restart(self):
        self.store.put("quota_card_mode", True)
        self.store.put("panel:7", 99)
        await self.read(snapshot(1))
        self.tg.output.assert_not_awaited()
        await self.read(snapshot(2))
        first = self.tg.output.await_args
        self.assertEqual(first.args[0], "sendMessage")
        self.assertFalse(first.kwargs["disable_notification"])
        self.assertEqual(first.kwargs["message_thread_id"], 7)
        self.assertIn("Пять часов", first.kwargs["text"])
        self.assertIn("98%", first.kwargs["text"])
        self.assertIn("Неделя", first.kwargs["text"])
        self.assertIn("90%", first.kwargs["text"])
        self.store.db.close()
        self.store = Store(self.path)
        self.client = bot.Bot(self.tg, self.editor, self.store)
        await self.read(snapshot(2))
        self.tg.output.assert_awaited_once()
        for used, reset in ((3, 3600), (4, 3600), (0, 9000), (0, 10800)):
            await self.read(snapshot(used, reset))
            edit = self.tg.output.await_args
            self.assertEqual(edit.args[0], "editMessageText")
            self.assertEqual(edit.kwargs["message_id"], 11)
            self.assertIn(f"{100-used}%", edit.kwargs["text"])
            self.assertIn("reply_markup", edit.kwargs)
        self.assertEqual(self.tg.output.await_count, 5)
        self.assertEqual(self.store.get("panel:7"), 99)

    async def test_alerts_language_and_new_topic(self):
        self.store.put("quota_card_mode", True)
        await self.read(snapshot(1))
        self.store.put("alerts", False)
        await self.read(snapshot(2))
        self.tg.output.assert_not_awaited()
        self.store.put("alerts", True)
        await self.read(snapshot(2))
        self.tg.output.assert_not_awaited()
        await self.read(snapshot(3))
        self.store.put("alerts", False)
        await self.read(snapshot(4))
        self.tg.output.assert_awaited_once()
        self.store.put("alerts", True)
        await self.read(snapshot(4))
        self.assertIn("96%", self.tg.output.await_args.kwargs["text"])
        self.client.select_language("en")
        await self.read(snapshot(4))
        self.assertIn("Five hours", self.tg.output.await_args.kwargs["text"])
        self.assertIn("Chats", str(self.tg.output.await_args.kwargs["reply_markup"]))
        await self.read(snapshot(5), topic=8)
        self.assertEqual(self.tg.output.await_args.args[0], "sendMessage")
        self.assertEqual(self.tg.output.await_args.kwargs["message_thread_id"], 8)

    async def test_deleted_card_replaced_quietly_and_timeouts_do_not_duplicate(self):
        self.store.put("quota_card_mode", True)
        await self.read(snapshot(1))
        await self.read(snapshot(2))
        self.tg.output.side_effect = [
            ApiError({"error_code": 400, "description": "message to edit not found"}),
            {"message_id": 15}, TimeoutError(), {"message_id": 15}]
        await self.read(snapshot(3))
        self.assertTrue(self.tg.output.await_args.kwargs["disable_notification"])
        self.assertEqual(self.store.get("quota_card")["mid"], 15)
        with self.assertRaises(TimeoutError):
            await self.read(snapshot(4))
        await self.read(snapshot(4))
        self.assertEqual(self.tg.output.await_args.kwargs["message_id"], 15)
        self.assertEqual([call.args[0] for call in self.tg.output.await_args_list],
                         ["sendMessage", "editMessageText", "sendMessage",
                          "editMessageText", "editMessageText"])

    async def test_last_successful_check_even_when_usage_is_unchanged(self):
        self.store.put("quota_card_mode", True)
        self.enterContext(patch.object(limits, "DISPLAY_TZ", ZoneInfo("Europe/Kaliningrad")))
        with patch("bot.now", return_value=1798386420) as clock:
            await self.read(snapshot(1))
            await self.read(snapshot(2))
            first = self.tg.output.await_args.kwargs["text"]
            self.assertIn("Обновлено 27.12 в 17:47 EET", first)
            clock.return_value += 20
            await self.read(snapshot(2))
            self.tg.output.assert_awaited_once()
            clock.return_value += 40
            await self.read(snapshot(2))
            edited = self.tg.output.await_args
            self.assertEqual(edited.args[0], "editMessageText")
            self.assertEqual(edited.kwargs["message_id"], 11)
            self.assertIn("Обновлено 27.12 в 17:48 EET", edited.kwargs["text"])
            stamp = self.store.get("quota_at")
            clock.return_value += 60
            await self.read({})
            await self.read({"rateLimits": {"primary": {"usedPercent": -2}}})
            self.editor.quota.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                await self.client.quota()
            self.assertEqual(self.store.get("quota_at"), stamp)
            self.assertEqual(self.tg.output.await_count, 2)

    async def test_many_buckets_never_split_the_card(self):
        self.store.put("quota_card_mode", True)
        for used in (2, 3, 4):
            await self.read({"rateLimitsByLimitId": {
                f"bucket-{i}": snapshot(used)["rateLimits"] for i in range(90)}})
        self.assertEqual(self.tg.output.await_count, 2)
        self.assertEqual(self.tg.output.await_args.args[0], "editMessageText")
        self.assertIn("Лимиты", self.tg.output.await_args.kwargs["text"])
        self.assertIn("Обновлено", self.tg.output.await_args.kwargs["text"])

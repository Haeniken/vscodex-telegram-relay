"""Compaction notifications use running items from the editor, never saved history."""
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import bot
from relay import codex_link, i18n
from relay.storage import Store, visible


class Compactions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.db = Store(":memory:")
        self.addCleanup(self.db.db.close)
        self.db.remember("A", "Test", 1)
        self.db.db.execute("UPDATE dialogs SET topic=22")
        self.tg = AsyncMock()
        self.tg.send.return_value = 10
        self.client = bot.Bot(self.tg, AsyncMock(), self.db)
        self.client.compactions_since = 1000
        self.item = {"itemId": "one", "turnId": "T", "startedAtMs": 1001}
        self.windows = {Path("first.sock"): {"active": {"A": "T"}, "compactions": {"A": self.item}}}
        state = self.enterContext(patch("relay.codex_link.STATE"))
        (state / "bridge").glob.side_effect = lambda _: list(self.windows)

        async def rpc(path, payload):
            self.assertEqual(payload, {"op": "list"})
            return self.windows[path]
        self.enterContext(patch("relay.codex_link.request", side_effect=rpc))

    async def test_one_notification_per_item_even_after_changing_windows(self):
        await self.client.compactions()
        self.tg.send.assert_awaited_once()
        topic, text = self.tg.send.await_args.args[:2]
        self.assertEqual(topic, 22)
        self.assertIn("Сжатие контекста", text)
        self.windows[Path("second.sock")] = self.windows.pop(Path("first.sock"))
        await self.client.compactions()
        self.tg.send.assert_awaited_once()
        self.client.select_language("en")
        self.item["itemId"] = "two"
        await self.client.compactions()
        self.assertEqual(self.tg.send.await_count, 2)
        self.assertIn("Compacting context", self.tg.send.await_args.args[1])

    async def test_ignore_history_inactive_or_ambiguous_events_and_old_bridges(self):
        self.assertFalse(list(visible({"id": "T", "items": [{"type": "contextCompaction"}]})))
        self.assertFalse(await codex_link.active_compactions(1002))
        self.windows[Path("other.sock")] = {"active": {"A": "T"}}
        self.assertFalse(await codex_link.active_compactions(1000))
        self.windows.pop(Path("other.sock"))
        for key, value in (("turnId", "old"), ("startedAtMs", "1001"), ("itemId", None)):
            with patch.dict(self.item, {key: value}):
                self.assertFalse(await codex_link.active_compactions(1000))
        self.windows[Path("first.sock")].pop("compactions")
        self.assertFalse(await codex_link.active_compactions(1000))
        self.assertEqual(await codex_link.active_sessions(), {"A": (Path("first.sock"), "T")})

    async def test_no_replay_after_unlock_unmute_or_enabling_progress(self):
        self.client.session = Mock(run=AsyncMock())
        self.client.session.remaining.return_value = 0
        self.client.session.verify.return_value = True
        with patch("bot.time.time_ns", return_value=2_000_000_000):
            await self.client.unlock(22, {"date": 2}, "mock")
        self.assertEqual(self.client.compactions_since, 2000)
        await self.client.compactions()
        self.item.update(itemId="two", startedAtMs=2001)
        self.db.db.execute("UPDATE dialogs SET muted=1")
        await self.client.compactions()
        self.db.db.execute("UPDATE dialogs SET muted=0")
        await self.client.compactions()
        self.db.put("relay", False)
        self.item["itemId"] = "three"
        await self.client.compactions()
        self.db.put("relay", True)
        await self.client.compactions()
        self.tg.send.assert_not_awaited()

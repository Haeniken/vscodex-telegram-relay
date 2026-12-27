import asyncio
import hashlib
import unittest
from unittest.mock import AsyncMock, patch

import bot
from relay import ui
from relay.formatting import format_parts
from relay.limits import bars
from relay.storage import Store, visible
from relay.telegram_api import ApiError, Telegram


class Rotation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Store(":memory:")
        self.addCleanup(self.db.db.close)
        self.tg = AsyncMock()
        self.tg.send.return_value = 120
        self.tg.topic.side_effect = iter(range(50,150))
        self.b = bot.Bot(self.tg, AsyncMock(), self.db)
        self.b.home = 42
        for num in range(1, 13):
            self.db.remember(str(num), "test " + str(num), num)
            if num <= 10:
                self.db.db.execute("update dialogs set topic=? where tid=?", (num + 10, str(num)))

    def test_hash_stability(self):
        original = "✅ Ответ\n\n**тест**"
        old = hashlib.sha256(f"turn:0:{original}".encode()).hexdigest()
        key, txt = next(visible({"id":"turn","items":[{"type":"agentMessage","phase":"final_answer","text":"**тест**"}]}))
        self.assertEqual(key,old)
        self.assertTrue(format_parts(txt)[0][1])

    async def test_existing_five_grow_to_ten_before_first_eviction(self):
        self.db.db.execute("UPDATE dialogs SET topic=NULL WHERE topic>15")
        for num in range(6, 11):
            await self.b.post(str(num), "test")
        self.tg.remove_topic.assert_not_awaited()
        self.assertEqual({row["topic"] for row in self.db.recent(bound=True)},
                         {*range(11, 16), *range(50, 55)})
        self.assertIn("10 из 10", ui.dashboard(self.db, {}))
        self.assertIn("10 последних тем", ui.settings(self.db)[0])
        await self.b.post("11", "next")
        self.tg.remove_topic.assert_awaited_once_with(11)
        self.assertEqual(len(self.db.recent(bound=True)), 10)

    @patch("bot.active_sessions", new_callable=AsyncMock, return_value={})
    async def test_ten_dialogs_per_page(self, _sessions):
        self.tg.panel.return_value = 140
        await self.b.dialogs(self.b.home)
        first = self.tg.panel.await_args.args[2]
        self.assertEqual([row[0][1] for row in first[:-2]],
                         ["open:12", "open:11"] + [f"topic:{n}" for n in range(20, 12, -1)])
        self.assertEqual([key for _, key in first[-2]], ["dialogs:10"])
        await self.b.dialogs(self.b.home, 10)
        second = self.tg.panel.await_args.args[2]
        self.assertEqual([row[0][1] for row in second[:-2]], ["topic:12", "topic:11"])
        self.assertEqual([key for _, key in second[-2]], ["dialogs:0"])

    async def test_last_ten(self):
        self.db.touch("1")
        self.db.remember("1", "renamed", 1)
        self.db.mark("2","seen")
        self.db.put("head:2","saved")
        self.b.draft(12,"2","write",None,"draft")
        self.b.new_prompts[12]=333
        await self.b.post("11","hi")
        self.tg.remove_topic.assert_awaited_once_with(12)
        self.assertTrue(self.db.seen("2","seen"))
        self.assertEqual(self.db.get("head:2"),"saved")
        self.assertIsNone(self.db.find(topic=12))
        self.assertFalse(self.b.drafts)
        self.assertFalse(self.b.new_prompts)
        self.assertEqual(len(self.db.recent(bound=True)), 10)
        await self.b.post("2","again")
        self.assertEqual(self.db.dialog("2")["topic"],51)
        self.assertIsNone(self.db.dialog("3")["topic"])
        self.assertEqual(self.db.db.execute("SELECT COUNT(*) FROM dialogs").fetchone()[0], 12)

    async def test_failed_delete_retry_and_home(self):
        self.db.db.execute("update dialogs set topic=42 where tid='12'")
        self.tg.remove_topic.side_effect = [ApiError({"error_code":403}),None]
        with self.assertLogs(level="WARNING"):
            await self.b.post("11","hi")
        self.assertEqual(self.db.dialog("1")["topic"],11)
        self.b.retry_topics = 0
        await self.b.refresh_names()
        self.assertIsNone(self.db.dialog("1")["topic"])
        self.assertEqual(self.db.dialog("12")["topic"],42)
        self.assertEqual([x.args[0] for x in self.tg.remove_topic.await_args_list],[11,11])

    async def test_concurrent_posts(self):
        await asyncio.gather(self.b.post("11","hi"), self.b.post("12","there"), self.b.post("11","again"))
        self.assertEqual(len(self.db.recent(bound=True)), 10)
        self.assertEqual(self.tg.topic.await_count,2)
        self.assertEqual([x.args[0] for x in self.tg.remove_topic.await_args_list],[11,12])

    async def test_menu_does_not_replace_answers_or_other_topics(self):
        self.tg.panel.return_value=141
        await self.b.panel(11,"page",[],100)
        self.tg.panel.assert_awaited_with(11,"page",[],None)
        await self.b.panel(11,"page2",[],141)
        self.tg.panel.assert_awaited_with(11,"page2",[],141)
        await self.b.panel(13,"page3",[],141)
        self.tg.panel.assert_awaited_with(13,"page3",[],None)

    async def test_stale_topic_recreated(self):
        self.tg.send.side_effect=[ApiError({"error_code":400,"description":"Bad Request: message thread not found"}),123]
        self.assertEqual(await self.b.post("3","again"),(50,123))
        self.tg.remove_topic.assert_not_awaited()

    async def test_private_api(self):
        tg=Telegram("mock",123)
        async def local(fn,*args):
            return fn(*args)
        with patch("relay.telegram_api.asyncio.to_thread",local),patch.object(tg,"_post",return_value=True) as post:
            await tg.remove_topic(8)
            post.assert_called_once_with("deleteForumTopic",{"chat_id":123,"message_thread_id":8})
            for bad in (0,-1,None,1,False):
                with self.assertRaises(ValueError):
                    await tg.remove_topic(bad)
        tg.output=AsyncMock(return_value={"message_id":111})
        await tg.send(11,"✅ **Ответ**\n\n`тест`")
        data=tg.output.call_args.kwargs
        self.assertFalse(data["protect_content"])
        self.assertEqual([e["type"] for e in data["entities"]],["bold","code"])
        self.assertEqual(await tg.panel(11,"one",[],111),111)
        self.assertNotIn("message_thread_id",tg.output.call_args.kwargs)
        tg.output.side_effect=ApiError({"error_code":400,"description":"message is not modified"})
        self.assertEqual(await tg.panel(11,"one",[],111),111)

    def test_ui(self):
        state={"codex":{"primary":{"minutes":10080,"remaining":70,"reset":0}}}
        text, entities = format_parts(bars(state))[0]
        self.assertIn('70%',text)
        self.assertEqual(text.count('▰'),7)
        self.assertIn("code",[e["type"] for e in entities])
        with self.assertRaises(ValueError):
            Telegram(None, -1)

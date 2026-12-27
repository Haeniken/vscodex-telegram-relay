"""Private conversation mirroring with synthetic history and no network."""
import unittest
from unittest.mock import AsyncMock, patch

import bot
from relay import i18n
from relay.formatting import format_parts
from relay.storage import Store, user_text, visible


def prompt(text, **meta):
    return {"type": "userMessage", "content": [{"type": "text", "text": text}], **meta}


def steer(text, **meta):
    return {"type": "steeringUserMessage", "input": [{"type": "text", "text": text}], **meta}


def answer(text):
    return {"type": "agentMessage", "phase": "final_answer", "text": text}


class OwnerText(unittest.TestCase):
    def test_explicit_text_only(self):
        for item in ({"type": "userMessage", "text": "private"},
                     {"type": "userMessage", "content": "private"},
                     {"type": "userMessage", "content": [{"type": "localImage", "path": "private"}]},
                     {"type": "reasoning", "content": [{"type":"text", "text":"private"}]},
                     steer("pending"), steer("rejected", status="rejected")):
            self.assertEqual(user_text(item), "")
        self.assertEqual(user_text(steer("correct", status="accepted")), "correct")
        self.assertEqual(user_text(steer("yes", steerAcknowledged=True)), "yes")

    def test_filters_envelopes_credentials_and_ide_context(self):
        for text in ("# AGENTS.md instructions for /test\n<INSTRUCTIONS>\nsecret",
                     "<environment_context>test</environment_context>", "<turn_aborted>",
                     "<send_user_message_question_reply>\n[...]", "123456", "/unlock 123456",
                     "/start private_pairing", "otpauth://totp/test", "Пароль: private",
                     "# Context from my IDE setup:\n## Open tabs:\nprivate"):
            self.assertEqual(user_text(prompt(text)), "")
        item = prompt("# Context from my IDE setup:\n## Active file:\nprivate\n## My request for Codex:\nshow me")
        item["content"] += [{"type": "image", "url": "private"},
                            {"type": "text", "text": "line two"},
                            {"type": "text", "text": "token=private"}]
        self.assertEqual(user_text(item), "show me\nline two\n•••")

    def test_user_display_is_literal_and_keeps_answer_keys(self):
        original = "**plain** [title](https://example.com)\n> quote"
        turn = {"id":"a", "items":[prompt(original), answer("ok")]}
        current = list(visible(turn, include_user=True))
        self.assertEqual(list(visible(turn)), current[1:])
        rendered, spans = format_parts(current[0][1])[0]
        self.assertEqual(rendered, "👤 Вы\n\n" + original)
        self.assertEqual([x["type"] for x in spans], ["bold"])


class Delivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.db = Store(":memory:")
        self.addCleanup(self.db.db.close)
        self.db.remember("A", "project · chat", 12)
        self.db.db.execute("UPDATE dialogs SET topic=9")
        self.tg, self.editor = AsyncMock(), AsyncMock()
        self.tg.send.return_value = 55
        self.tg.panel.return_value = 77
        self.client = bot.Bot(self.tg, self.editor, self.db)
        self.turn = {"id":"one", "startedAt":12, "items":[]}
        self.editor.turns.return_value = {"data":[self.turn]}
        self.enterContext(patch("bot.active_sessions", return_value={}))

    async def scan(self, initial=False):
        await self.client.observe(self.db.dialog("A"), initial, 12)

    async def test_toggle_timing_no_old_messages_and_no_replay_after_restart(self):
        self.turn["items"] = [prompt("old")]
        await self.scan()
        self.tg.send.assert_not_awaited()
        with patch("bot.time.time_ns", return_value=15_000_000_000):
            await self.client.buttons(7, None, "my_messages")
        self.assertEqual(self.db.get("my_messages"), 15000)
        self.turn["items"] += [prompt("older", startedAtMs=14500), prompt("new", startedAtMs=15100)]
        await self.scan()
        self.tg.send.assert_awaited_once()
        args = self.tg.send.await_args.args
        self.assertEqual(args[0], 9)
        self.assertIn("👤 Вы", args[1])
        self.assertIn("new", args[1])
        self.assertEqual(args[2:], (None, True))
        self.client = bot.Bot(self.tg, self.editor, self.db)
        await self.scan()
        self.tg.send.assert_awaited_once()
        await self.client.buttons(7, None, "my_messages")
        self.assertFalse(self.db.get("my_messages"))
        self.turn["items"].append(prompt("disabled", startedAtMs=16000))
        await self.scan()
        self.assertNotIn("disabled", str(self.tg.mock_calls))

    async def test_timing_fallback_for_old_turns_and_legacy_id_changes(self):
        self.db.put("my_messages", 13000)
        self.turn["items"] = [prompt("old")]
        await self.scan()
        self.tg.send.assert_not_awaited()
        self.turn["items"].append(steer("edit", status="accepted", id="a"))
        await self.scan()
        self.turn["items"][-1] = prompt("edit", id="legacy")
        await self.scan()
        self.tg.send.assert_awaited_once()
        self.turn["items"].append(prompt("edit"))
        await self.scan()
        self.assertEqual(self.tg.send.await_count, 2)

    async def test_new_dialog_orders_both_sides_and_hides_telegram_echoes(self):
        self.db.put("my_messages", 11000)
        self.db.db.execute("UPDATE dialogs SET topic=NULL")
        self.tg.topic.return_value = 17
        self.turn["items"] = [prompt("start"), answer("first"), prompt("again", clientId="relay-abc"),
                              steer("change", status="accepted", clientId="relay-xyz"),
                              prompt("again", clientId="editor-a"), answer("second")]
        self.client.select_language("en")
        await self.scan()
        await self.scan()
        self.tg.topic.assert_awaited_once()
        calls = [c.args for c in self.tg.send.await_args_list]
        self.assertEqual([c[1].splitlines()[-1] for c in calls], ["start", "first", "again", "second"])
        self.assertEqual([c[3] for c in calls], [True, False, True, False])
        self.assertIn("👤 You", calls[0][1])
        self.assertTrue(all(c[0] == 17 for c in calls))
        stored = "\n".join(self.db.db.iterdump())
        self.assertNotIn("again", stored)
        self.assertNotIn("relay-abc", stored)

    async def test_muted_disabled_and_seeded_messages_never_replay(self):
        self.db.put("my_messages", 11000)
        self.turn["items"] = [prompt("seed")]
        await self.scan(initial=True)
        self.db.db.execute("UPDATE dialogs SET muted=1")
        self.turn["items"].append(prompt("muted"))
        await self.scan()
        self.db.db.execute("UPDATE dialogs SET muted=0")
        self.db.put("relay", False)
        self.turn["items"].append(prompt("paused"))
        await self.scan()
        self.db.put("relay", True)
        await self.scan()
        self.tg.send.assert_not_awaited()

    async def test_history_includes_questions_and_replies_only_on_request(self):
        self.db.put("my_messages", 20000)
        self.turn["items"] = [prompt("before activation"), prompt("/unlock 123456"),
                              answer("one"), answer("two"), answer("three")]
        await self.client.buttons(9, self.db.dialog("A"), "history")
        text = self.tg.send.await_args.args[1]
        self.assertIn("before activation", text)
        self.assertNotIn("123456", text)
        self.assertIn("three", text)
        self.db.put("my_messages", 0)
        await self.client.buttons(9, self.db.dialog("A"), "history")
        self.assertNotIn("before activation", self.tg.send.await_args.args[1])

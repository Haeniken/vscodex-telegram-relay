"""New chats with Telegram attachments, synthetic messages and an in-memory store."""
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import bot
from relay import i18n, new_dialog
from relay.storage import Store

WINDOW = Path("/mock/editor.sock")
PROJECT = "/project/demo"
PHOTO = {"photo": [{"file_id": "photo_reference", "width": 9, "height": 9}]}
DOCUMENT = {"document": {"file_id": "file_reference", "file_name": "notes.md", "mime_type": "text/markdown"}}
MODELS = [
    {"model": "a", "displayName": "First", "efforts": ["high"], "defaultEffort": "high", "isDefault": True},
    {"model": "b", "displayName": "Second", "efforts": ["low"], "defaultEffort": "low"},
]


class NewAttachments(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.db = Store(":memory:")
        self.addCleanup(self.db.db.close)
        self.db.remember("base", "Existing", bot.now())
        self.db.db.execute("UPDATE dialogs SET topic=9")
        self.row = self.db.dialog("base")
        self.tg = AsyncMock(owner=123, bot_id=42)
        self.tg.panel.side_effect = lambda topic, body, rows, mid: mid or 100 + self.tg.panel.await_count
        self.client = bot.Bot(self.tg, AsyncMock(), self.db)
        self.client.home = 7
        self.enterContext(patch("asyncio.open_unix_connection", side_effect=AssertionError("unexpected IPC")))
        self.projects = self.enterContext(patch("relay.new_dialog.project_sources", return_value={PROJECT: ("base", WINDOW)}))
        self.window = self.enterContext(patch("relay.new_dialog.project_window", return_value=WINDOW))
        self.rpc = self.enterContext(patch("relay.new_dialog.request", side_effect=self.request))
        self.supported = True
        self.lost = False

    async def request(self, window, packet):
        self.assertEqual(window, WINDOW)
        if packet["op"] == "models":
            return {"ok": True, "models": MODELS}
        if packet["op"] == "list":
            return {"canAttachments": self.supported}
        self.assertEqual(packet["op"], "new")
        if self.lost:
            raise TimeoutError()
        return {"ok": True, "threadId": "fresh"}

    def launches(self):
        return [c.args[1] for c in self.rpc.await_args_list if c.args[1]["op"] == "new"]

    def choice(self, op, index=0):
        return [data for row in self.tg.panel.await_args.args[2] for _, data in row if f":{op}:" in data][index]

    async def tap(self, op, index=0):
        form = self.client.presets[88]
        await new_dialog.preset_tap(self.client, 88, self.choice(op, index), form.mid)

    async def test_no_caption_from_all_uses_file_name_and_saves_only_folder(self):
        msg = dict(DOCUMENT, reply_to_message={"text": "old_private_message"}, caption="omitted")
        await new_dialog.begin_preset(self.client, 88, files=[msg])
        self.assertIn("notes.md", self.tg.panel.await_args.args[1])
        self.assertEqual(self.client.presets[88].files, [DOCUMENT])
        self.assertNotIn("file_reference", str(self.tg.mock_calls))
        self.tg.download_file.assert_not_awaited()
        mid, key = self.client.presets[88].mid, self.choice("run")
        await new_dialog.begin_preset(self.client, 88, "replacement")
        self.tg.panel.assert_awaited_once()
        self.tg.download_file.return_value = b"private_body"
        for _ in range(2):
            await new_dialog.preset_tap(self.client, 88, key, mid)
        self.tg.download_file.assert_awaited_once()
        packet, = self.launches()
        self.assertEqual(packet["text"], "")
        self.assertIn("private_body", packet["attachments"][0]["text"])
        self.assertEqual(self.db.get("topic_preset"), {"cwd": PROJECT})
        self.assertEqual(self.db.find(topic=88)["title"], "demo · notes.md")
        self.assertNotIn(88, self.client.presets)
        for value in ("private_body", "file_reference", "old_private_message"):
            self.assertNotIn(value, "".join(self.db.db.iterdump()))
        self.client.codex.enqueue.assert_not_awaited()

    async def test_change_project_and_model_preserves_caption_and_order(self):
        self.db.put("topic_preset", {"cwd": PROJECT, "model": "a", "effort": "high"})
        self.projects.return_value["/project/other"] = ("second", WINDOW)
        await new_dialog.begin_preset(self.client, 88, "Inspect both", files=[PHOTO, DOCUMENT])
        await self.tap("projects")
        await self.tap("project", 1)
        await self.tap("model", 1)
        await self.tap("level")
        for value in ("photo.jpg", "notes.md", "Inspect both", "Second", "/project/other"):
            self.assertIn(value, self.tg.panel.await_args.args[1])
        self.tg.download_file.assert_not_awaited()
        self.tg.download_file.side_effect = [b"\xff\xd8\xfftest\xff\xd9", b"body"]
        await self.tap("run")
        packet, = self.launches()
        self.assertEqual((packet["threadId"], packet["model"], packet["effort"]), ("second", "b", "low"))
        self.assertEqual(packet["text"], "Inspect both")
        self.assertEqual([x["type"] for x in packet["attachments"]], ["image", "text"])
        self.assertEqual(self.db.find(topic=88)["title"], "other · Inspect both")
        self.assertEqual(self.db.get("topic_preset")["cwd"], PROJECT)

    async def test_new_requires_explicit_reply_and_lost_confirmation_never_retries(self):
        await new_dialog.begin(self.client, self.row)
        form = self.client.new_prompts[9]
        for op in ("model", "level"):
            await new_dialog.tap(self.client, self.row, self.choice(op), form.mid)
        msg = {"text": "", "date": bot.now()}
        self.assertTrue(await new_dialog.reply(self.client, self.row, msg, files=[PHOTO]))
        self.assertFalse(form.files)
        msg["reply_to_message"] = {"message_id": form.mid, "message_thread_id": 9, "from": {"id": 42}}
        self.assertTrue(await new_dialog.reply(self.client, self.row, msg, files=[PHOTO]))
        self.assertIn("photo.jpg", self.tg.panel.await_args.args[1])
        self.tg.download_file.assert_not_awaited()
        self.lost = True
        self.tg.download_file.return_value = b"\xff\xd8\xfftest\xff\xd9"
        key = self.choice("run")
        for _ in range(2):
            await new_dialog.tap(self.client, self.row, key, form.mid)
        self.assertIn("не подтверждён", self.tg.panel.await_args.args[1])
        self.tg.download_file.assert_awaited_once()
        packet, = self.launches()
        self.assertEqual(packet["text"], "")
        self.assertEqual(packet["attachments"][0]["type"], "image")
        self.assertNotIn(9, self.client.new_prompts)
        self.assertIsNone(self.db.get("telegram_title:fresh"))

    async def test_no_download_on_cancel_expiry_command_or_old_bridge(self):
        await new_dialog.begin_preset(self.client, 88, files=[PHOTO])
        await self.tap("cancel")
        await new_dialog.begin_preset(self.client, 88, "/stop", files=[PHOTO])
        await self.tap("run")
        await new_dialog.begin_preset(self.client, 88, files=[PHOTO])
        self.client.presets[88].expires = 0
        await self.tap("run")
        self.supported = False
        await new_dialog.begin_preset(self.client, 88, files=[PHOTO])
        await self.tap("run")
        self.assertIn("Developer: Reload Window", self.tg.panel.await_args.args[1])
        self.tg.download_file.assert_not_awaited()
        self.assertEqual(self.launches(), [])

    async def test_failure_after_partial_download_never_sends_caption_alone(self):
        await new_dialog.begin_preset(self.client, 88, "Check", files=[DOCUMENT, PHOTO])
        mid, key = self.client.presets[88].mid, self.choice("run")
        self.tg.download_file.side_effect = [b"private_body", TimeoutError("private_error")]
        for _ in range(2):
            await new_dialog.preset_tap(self.client, 88, key, mid)
        self.assertEqual(self.tg.download_file.await_count, 2)
        self.assertIn("скачать", self.tg.panel.await_args.args[1])
        self.assertNotIn("private_error", str(self.tg.mock_calls))
        self.assertIsNone(self.db.find(topic=88))
        self.assertEqual(self.launches(), [])

    async def test_rebound_topic_during_download_blocks_start(self):
        async def transfer(*args):
            self.assertFalse(self.client.topic_lock.locked())
            self.db.db.execute("UPDATE dialogs SET topic=88 WHERE tid='base'")
            return b"contents"
        self.tg.download_file.side_effect = transfer
        await new_dialog.begin_preset(self.client, 88, files=[DOCUMENT])
        await self.tap("run")
        self.assertEqual(self.launches(), [])
        self.assertEqual(self.db.find(topic=88)["tid"], "base")

"""Telegram ingress, queue controls and privacy with synthetic uploads."""
import asyncio
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import bot
from relay import i18n, queue_editor, storage
from relay.codex_link import message_input

PHOTO = {"photo": [{"file_id": "photo_reference", "width": 1, "height": 1}]}
FILE = {"document": {"file_id": "file_reference", "file_name": "notes.md"}}
JPEG = b"\xff\xd8\xfftest\xff\xd9"


class AttachmentDelivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.s = storage.Store(":memory:")
        self.addCleanup(self.s.db.close)
        self.s.remember("A", "Chat", 1)
        self.s.db.execute("UPDATE dialogs SET topic=9")
        self.s.put("language", "en")
        self.tg = AsyncMock(owner=42, bot_id=2, username="ExampleBot")
        self.tg.send.return_value = self.tg.panel.return_value = 55
        self.tg.download_file.return_value = JPEG
        self.editor = AsyncMock()
        self.editor.enqueue.return_value = "ours"
        self.editor.remove_queued.return_value = True
        self.client = bot.Bot(self.tg, self.editor, self.s)
        self.client.ready, self.client.home = True, 7
        self.binding = ("window", "turn")
        self.active = self.enterContext(patch("bot.active_sessions", return_value={"A": self.binding}))
        self.live = self.enterContext(patch("bot.live_action", return_value="ok"))
        self.load = self.enterContext(patch("bot.ensure_loaded", return_value="idle"))
        self.supported = self.enterContext(patch("bot.supports_attachments", return_value=True))

    def message(self, body, topic=9, **kw):
        msg = {"date": bot.now(), "message_thread_id": topic, "message_id": 54,
               "chat": {"id": 42, "type": "private"}, "from": {"id": 42}}
        return {"message": {**msg, **body, **kw}}

    async def send(self, body, topic=9, **kw):
        await self.client.handle(self.message(body, topic, **kw))

    def queued(self):
        call = self.editor.enqueue.await_args
        parts = message_input(call.args[1], call.kwargs["attachments"])
        for p in parts:
            if p["type"] == "image":
                p["detail"] = None
        self.editor.queued.return_value = [{"id": "ours", "input": parts}]
        return parts

    async def action(self, op):
        key, = self.client.tickets
        await self.client.queue_action(self.s.dialog("A"), op, key, 55)

    async def test_untrusted_or_locked_messages_never_trigger_download(self):
        for kw in ({"from": {"id": 47}}, {"forward_origin": {"type": "user"}},
                   {"chat": {"id": 42, "type": "group"}}, {"via_bot": {"id": 3}}):
            await self.send(PHOTO, **kw)
        self.tg.send.assert_not_awaited()
        self.client.session = Mock()
        self.client.session.remaining.return_value = 0
        self.client.show_lock = AsyncMock()
        await self.send(PHOTO, media_group_id="batch")
        self.client.show_lock.assert_awaited_once()
        self.assertFalse(self.client.uploads.pending)
        self.tg.download_file.assert_not_awaited()
        self.editor.enqueue.assert_not_awaited()

    async def test_no_caption_fallback_on_command_code_stale_control_or_form(self):
        for text in ("/stop", " /unlock 123456", "123456", "/unknown", "x" * 4097):
            await self.send(FILE, caption=text)
        await self.send(PHOTO, date=bot.now() - 700)
        for topic in (7, 1, None):
            await self.send(PHOTO, topic)
        for scope in ("A", "queue-editor", "preset"):
            self.s.mark_form(scope, 9, 100)
            await self.send(PHOTO, reply_to_message={"message_id": 100, "from": {"id": 2}})
        self.client.inbox.typing[9] = ("key", time.time() + 120, 99)
        await self.send(PHOTO)
        self.tg.download_file.assert_not_awaited()
        self.editor.enqueue.assert_not_awaited()

    async def test_photo_with_caption_can_be_promoted_without_redownload(self):
        await self.send(PHOTO, caption="check")
        parts = self.queued()
        self.assertEqual(parts[0]["text"], "check")
        self.assertTrue(parts[1]["url"].startswith("data:image/jpeg;base64,"))
        await self.action("promote")
        image = {"type": "image", "url": parts[1]["url"]}
        self.live.assert_awaited_once_with(self.binding, "steer", "A", "check", attachments=[image])
        self.tg.download_file.assert_awaited_once()
        self.assertNotIn(image["url"], "".join(self.s.db.iterdump()))
        follow = self.s.get("follow:A")
        item = {"type": "userMessage", "content": parts}
        answer = {"type": "agentMessage", "text": "OK"}
        turn = {"id": "turn", "items": [item, answer]}
        self.assertIs(storage.after_steer(turn, follow), answer)
        self.assertTrue(storage.from_relay(item, turn, follow))
        item["content"] = parts[:1]
        self.assertIsNone(storage.after_steer(turn, follow))

    async def test_paused_file_only_is_withdrawable_and_contents_stay_private(self):
        self.client.queue.pause("A", "turn")
        self.tg.download_file.return_value = b"private_body"
        await self.send(FILE)
        self.load.assert_not_awaited()
        parts = self.queued()
        self.assertEqual(len(parts), 1)
        self.assertIn("private_body", parts[0]["text"])
        item = self.editor.queued.return_value[0]
        self.assertFalse(queue_editor.editable(item))
        self.assertIn("notes.md", queue_editor.preview(item, 180))
        self.assertNotIn("private_body", queue_editor.preview(item, 180))
        self.assertFalse(storage.preview_title("title " + parts[0]["text"]))
        await self.action("withdraw")
        self.editor.remove_queued.assert_awaited_once_with("A", "ours")
        self.live.assert_not_awaited()
        self.assertTrue(self.client.queue.paused("A"))
        for data in ("file_reference", "private_body"):
            self.assertNotIn(data, "".join(self.s.db.iterdump()))

    async def test_modified_file_or_outdated_bridge_keeps_queued_message(self):
        await self.send(PHOTO)
        self.queued()[0]["url"] += "changed"
        await self.action("promote")
        await self.send(PHOTO)
        self.queued()
        self.supported.return_value = False
        await self.action("promote")
        self.editor.remove_queued.assert_not_awaited()
        self.live.assert_not_awaited()
        await self.send(PHOTO)
        self.assertNotIn("promote:", str(self.tg.send.await_args))

    async def test_stale_task_restores_exact_file_once(self):
        await self.send(PHOTO)
        part, = self.queued()
        self.live.return_value = "stale"
        await self.action("promote")
        self.assertEqual(self.editor.enqueue.await_count, 2)
        self.editor.enqueue.assert_awaited_with("A", "", attachments=[{"type": "image", "url": part["url"]}])
        self.tg.download_file.assert_awaited_once()

    async def test_confirm_or_cancel_and_single_use_draft(self):
        self.s.put("confirm_send", True)
        await self.send(FILE)
        key, = self.client.drafts
        self.assertIn("notes.md", self.tg.send.await_args.args[1])
        await self.client.apply(9, "A", "cancel", key)
        await self.send(PHOTO)
        key, = self.client.drafts
        await self.client.apply(11, "A", "steer", key)
        self.tg.download_file.assert_not_awaited()
        for _ in range(2):
            await self.client.apply(9, "A", "steer", key)
        self.live.assert_awaited_once()
        self.assertEqual(self.live.await_args.args[-1], "")
        self.assertEqual(self.live.await_args.kwargs["attachments"][0]["type"], "image")
        self.tg.download_file.assert_awaited_once()
        self.editor.enqueue.assert_not_awaited()

    async def test_no_partial_task_on_download_error_or_changed_topic(self):
        self.tg.download_file.side_effect = TimeoutError("private_error")
        await self.send(FILE, caption="analyze")
        self.assertNotIn("private_error", str(self.tg.send.await_args))
        async def unbound(*args):
            self.client.forget("A", 9)
            return JPEG
        self.tg.download_file.side_effect = unbound
        await self.send(PHOTO)
        self.editor.enqueue.assert_not_awaited()

    async def test_upload_from_all_goes_to_new_chat_flow(self):
        with patch("relay.new_dialog.begin_preset") as begin:
            await self.send(FILE, topic=88, caption="analyze")
            begin.assert_awaited_once_with(self.client, 88, "analyze", files=[FILE])
        self.tg.download_file.assert_not_awaited()
        self.editor.enqueue.assert_not_awaited()

    async def test_album_across_polls_keeps_order_and_is_submitted_once(self):
        first = self.message(PHOTO, media_group_id="a", message_id=50, caption="both")
        second = self.message(FILE, media_group_id="a", message_id=51)
        self.tg.download_file.side_effect = [JPEG, b"# file body"]
        async def updates(method, **params):
            self.assertEqual(method, "getUpdates")
            offset = params["offset"]
            if not offset:
                return [dict(second, update_id=1)]
            if offset == 2:
                return [dict(first, update_id=2)]
            if offset == 3:
                self.assertEqual(params["timeout"], 1)
                self.s.put("offset", 4)
                key = (9, "a")
                stamp, *rest = self.client.uploads.pending[key]
                self.client.uploads.pending[key] = stamp - 2, *rest
                return []
            raise asyncio.CancelledError
        self.tg.call.side_effect = updates
        with self.assertRaises(asyncio.CancelledError):
            await self.client.poll()
        await self.client.handle(first)
        self.editor.enqueue.assert_awaited_once()
        self.assertEqual(self.editor.enqueue.await_args.args, ("A", "both"))
        self.assertEqual([p["type"] for p in self.queued()], ["text", "image", "text"])

    async def test_pending_album_keeps_confirmation_if_enabled_at_receipt_or_delivery(self):
        for group, initial, second, final in (("a", True, False, False), ("b", False, False, True),
                                               ("c", False, True, False)):
            with self.subTest(initial=initial, second=second, final=final):
                self.s.put("confirm_send", initial)
                await self.send(PHOTO, media_group_id=group, message_id=50)
                self.s.put("confirm_send", second)
                await self.send(PHOTO, media_group_id=group, message_id=51)
                self.s.put("confirm_send", final)
                await self.client.uploads.flush(before=(9, None))
                self.tg.download_file.assert_not_awaited()
                self.editor.enqueue.assert_not_awaited()
                self.live.assert_not_awaited()
                key, = self.client.drafts
                self.assertEqual(len(self.client.drafts[key][-1]), 2)
                await self.client.apply(9, "A", "cancel", key)

    async def test_later_text_cannot_overtake_a_pending_album(self):
        await self.send(PHOTO, media_group_id="a", message_id=50, caption="album")
        await self.send(PHOTO, media_group_id="a", message_id=51)
        await self.send({"text": "later"}, message_id=52)
        self.assertEqual([c.args[1] for c in self.editor.enqueue.await_args_list], ["album", "later"])
        self.assertEqual(len(self.editor.enqueue.await_args_list[0].kwargs["attachments"]), 2)

    async def test_form_reply_on_second_file_never_launches_an_ordinary_task(self):
        self.s.mark_form("queue-editor", 9, 40)
        await self.send(PHOTO, media_group_id="a", message_id=50)
        await self.send(PHOTO, media_group_id="a", message_id=51,
                        reply_to_message={"message_id": 40, "from": {"id": 2}})
        await self.client.uploads.flush(before=(9, None))
        self.assertIn("requires text", self.tg.send.await_args.args[1])
        self.tg.download_file.assert_not_awaited()
        self.editor.enqueue.assert_not_awaited()

    async def test_invalid_album_and_lock_drop_whole_batch(self):
        await self.send(PHOTO, media_group_id="a", message_id=50)
        await self.send({"video": {}}, media_group_id="a", message_id=51)
        await self.send(PHOTO, topic=11, media_group_id="b", message_id=52)
        stamp, *rest = self.client.uploads.pending[9, "a"]
        self.client.uploads.pending[9, "a"] = stamp - 2, *rest
        await self.client.uploads.flush()
        self.assertIn("Attachment not sent", self.tg.send.await_args.args[1])
        self.client.clear_pending()
        self.assertFalse(self.client.uploads.pending)
        self.tg.download_file.assert_not_awaited()
        self.editor.enqueue.assert_not_awaited()

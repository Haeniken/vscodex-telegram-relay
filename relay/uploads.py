"""Route owner-authorized uploads as one message per Telegram album."""
import re
import time

from relay import attachments, new_dialog
from relay.i18n import tr
from relay.queue_editor import PROMPT


class Uploads:
    def __init__(self, bot):
        self.bot = bot
        self.pending = {}
        self.closed = {}

    def forget(self, topic):
        for key in list(self.pending):
            if key[0] == topic:
                self.close(key)

    def clear(self):
        for key in list(self.pending):
            self.close(key)

    def close(self, key):
        del self.pending[key]
        self.closed[key] = time.monotonic() + 600

    async def receive(self, row, msg, topic):
        group = msg.get("media_group_id")
        if not group:
            return await self.deliver(row, topic, [msg])
        key = (topic, group)
        stamp = time.monotonic()
        self.closed = {k: v for k, v in self.closed.items() if v > stamp}
        if key in self.closed:
            return await self.reject(topic, tr("Альбом уже обработан. Отправьте этот файл отдельно.",
                                                "This album was already processed. Send this file separately."))
        tid = row["tid"] if row else None
        _, expected, items, require_confirmation = self.pending.get(key, (0, tid, {}, False))
        items[msg["message_id"]] = msg
        if expected != tid or len(items) > attachments.MAX_FILES:
            self.close(key)
            return await self.reject(topic, tr("Проверьте тему и отправьте до 10 файлов.",
                                                "Check the topic and send up to 10 files."))
        # Switching to direct sending must never release an album already awaiting confirmation.
        require_confirmation = require_confirmation or self.bot.s.get("confirm_send", False)
        self.pending[key] = stamp, tid, items, require_confirmation

    async def flush(self, *, before=None):
        # Telegram can split one album across multiple getUpdates responses.
        for key, (stamp, tid, items, require_confirmation) in list(self.pending.items()):
            if key not in self.pending:
                continue
            if before is not None:
                # Later input from this topic cannot overtake the preceding album.
                if key[0] != before[0] or key == before:
                    continue
            elif time.monotonic() - stamp < 0.8:
                continue
            self.close(key)
            topic = key[0]
            row = self.bot.s.find(topic=topic) if topic else None
            if (row["tid"] if row else None) != tid:
                continue
            messages = [items[mid] for mid in sorted(items)]
            if self.bot.session:
                await self.bot.session.run(self.deliver, row, topic, messages, require_confirmation)
            else:
                await self.deliver(row, topic, messages, require_confirmation)

    async def reject(self, topic, reason):
        await self.bot.tg.send(topic, tr("Вложение не отправлено. ", "Attachment not sent. ") + reason)

    async def deliver(self, row, topic, messages, require_confirmation=False):
        bot = self.bot
        first = messages[0]
        replies = [m["reply_to_message"] for m in messages if m.get("reply_to_message")]
        if len({(r.get("message_thread_id", topic), r.get("message_id")) for r in replies}) > 1:
            return await self.reject(topic, tr("Отправьте альбом в ответ на одно сообщение.",
                                                "Reply to just one message with the album."))
        captions = [(m.get("caption") or "").strip() for m in messages]
        if any(c.startswith("/") or re.fullmatch(r"[0-9]{6}", c) for c in captions):
            return await self.reject(topic, tr("Команды и коды входа присылайте отдельно.",
                                                "Send commands and sign-in codes separately."))
        text = "\n".join(filter(None, captions))
        if len(text) > 4096 or any(m["date"] < time.time() - 600 for m in messages):
            return await self.reject(topic, tr("Отправьте заново с подписью до 4096 символов.",
                                                "Resend with a caption up to 4,096 characters."))
        if any("animation" in m or "video" in m or "rich_message" in m for m in messages):
            return await self.reject(topic, tr("Нужны фото, JPG, PNG, WebP, TXT или MD.",
                                                "Send photos, JPG, PNG, WebP, TXT or MD files."))
        try:
            files = attachments.references(messages)
        except attachments.AttachmentError as exc:
            return await self.reject(topic, str(exc))
        msg = dict(first, text=text)
        if replies:
            msg["reply_to_message"] = replies[0]
        if row and await new_dialog.reply(bot, row, msg, files=files):
            return
        # A file sent in reply to a form must never silently become a new task.
        reply = msg.get("reply_to_message") or {}
        mid, origin = reply.get("message_id"), reply.get("message_thread_id", topic)
        typing = bot.inbox.typing.get(topic)
        if ((typing and typing[1] > time.time() and not reply)
                or (mid and reply.get("from", {}).get("id") == bot.tg.bot_id and
                    (origin != topic or bot.s.was_form(PROMPT, topic, mid)
                     or bot.s.was_form("preset", topic, mid)
                     or row and bot.s.was_form(row["tid"], topic, mid)))):
            return await self.reject(topic, tr("Для этого ответа нужен текст. Отправьте файл отдельно.",
                                                "This reply requires text. Send the file separately."))
        if row:
            return await bot.compose(row, msg, files=files, require_confirmation=require_confirmation)
        if bot.unlinked_topic(topic):
            return await new_dialog.begin_preset(bot, topic, text, files=files)
        await self.reject(topic, tr("Отправьте файл в тему диалога или создайте тему через «Все».",
                                    "Send the file in a chat topic or create a topic from All."))

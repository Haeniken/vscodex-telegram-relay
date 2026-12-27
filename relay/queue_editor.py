"""Private queue panels scoped to a chat, a Telegram message and one snapshot."""
import secrets
import time
from copy import deepcopy
from dataclasses import dataclass, field

from relay.attachments import TEXT_PREFIX
from relay.codex_link import Rejected
from relay.formatting import literal
from relay.i18n import tr
from relay.storage import user_text
from relay.ui import shorten

PAGE = 5
TTL = 600
PROMPT = "queue-editor"
ERRORS = (Rejected, OSError, ValueError, KeyError)


def editable(item):
    parts = item.get("input")
    return (isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict)
            and parts[0].get("type") == "text" and isinstance(parts[0].get("text"), str)
            and TEXT_PREFIX not in parts[0]["text"]
            and not parts[0].get("text_elements") and not parts[0].get("textElements"))


def preview(item, limit):
    text = user_text({"type": "userMessage", "content": item.get("input")})
    images = sum(isinstance(p, dict) and p.get("type") == "image" for p in item.get("input") or [])
    if images:
        text = f"🖼 × {images}  {text}".rstrip()
    summary = literal(shorten(text, limit)) if text else tr("Текст скрыт", "Text hidden")
    if not editable(item):
        summary += tr(" · Особый формат", " · Rich input")
    return summary


@dataclass
class Panel:
    tid: str
    topic: int
    mid: int | None = None
    items: list = field(default_factory=list)
    actions: dict = field(default_factory=dict)
    expires: float = field(default_factory=lambda: time.time() + TTL)
    page: int = 0
    index: int | None = None
    prompt: int | None = None
    replacement: str = ""
    mode: str = ""


class QueueEditor:
    def __init__(self, bot):
        self.bot = bot
        self.panels = {}

    def clear(self):
        self.panels.clear()

    def forget(self, topic):
        self.panels.pop(topic, None)

    def current(self, row):
        panel = self.panels.get(row["topic"])
        if panel and panel.expires <= time.time():
            self.forget(row["topic"])
        elif panel and panel.tid == row["tid"]:
            return panel

    async def expired(self, topic):
        await self.bot.tg.send(topic, tr("Выбор устарел. Откройте очередь заново.",
                                         "Selection expired. Reopen the queue."), quiet=True)

    async def show(self, row, source=None):
        previous = self.current(row)
        mid = source if previous and source == previous.mid else None
        panel = Panel(row["tid"], row["topic"], mid)
        self.panels[panel.topic] = panel
        await self.load(panel)

    async def load(self, panel, notice=""):
        try:
            panel.items = deepcopy(await self.bot.queue.items(panel.tid))
        except ERRORS:
            await self.bot.tg.send(panel.topic, notice + tr(
                "Не удалось получить очередь. Откройте её заново.",
                "Could not read the queue. Open it again."), quiet=True)
            return
        panel.page = min(panel.page, max(0, len(panel.items) - 1) // PAGE)
        await self.render(panel, "list", notice)

    async def render(self, panel, mode, notice=""):
        if self.panels.get(panel.topic) is not panel:
            return
        token = secrets.token_hex(8)
        actions = {}

        def button(label, op, value=None):
            key = f"qe:{token}:{op}:{len(actions)}"
            actions[key] = op, value
            return label, key

        count = len(panel.items)
        paused = self.bot.queue.paused(panel.tid)
        heading = tr("**Очередь**", "**Queue**") + f" · {count}"
        if paused:
            heading += tr(" · ⏸ Пауза", " · ⏸ Paused")
        lines, rows = [notice + heading], []
        cancel = tr("Отмена", "Cancel")
        if mode == "list":
            panel.index = None
            if not count:
                lines.append(tr("Очередь пуста.", "The queue is empty."))
                if paused:
                    lines.append(tr("Добавьте сообщение и нажмите «Продолжить».",
                                    "Add a message, then tap Resume."))
            start = panel.page * PAGE
            numbers = []
            for i, item in enumerate(panel.items[start:start + PAGE], start):
                lines.append(f"**{i + 1}.**  " + preview(item, 180))
                numbers.append(button(str(i + 1), "item", i))
            if numbers:
                lines.append(tr("Выберите номер сообщения.", "Select a message number."))
                rows.append(numbers)
            nav = []
            if start:
                nav.append(button(tr("‹ Назад", "‹ Back"), "page", panel.page - 1))
            if start + PAGE < count:
                nav.append(button(tr("Ещё ›", "More ›"), "page", panel.page + 1))
            if nav:
                rows.append(nav)
            rows.append([button(tr("Обновить", "Refresh"), "refresh")])
            if count:
                rows.append([button(tr("Очистить очередь", "Clear queue"), "clear")])
            if paused and count:
                rows.append([(tr("▶ Продолжить", "▶ Resume"), self.bot.resume_key(panel.tid, panel.items))])
        elif mode == "clear":
            lines.append(tr("Удалить все ожидающие сообщения?", "Remove all waiting messages?"))
            rows.append([button(tr("Да, очистить", "Yes, clear"), "confirm", "clear"), button(cancel, "list")])
        else:
            i = panel.index
            item = panel.items[i]
            lines.append(f"**{i + 1}.**  " + preview(item, 600))
            if mode == "remove":
                lines.append(tr("Удалить это сообщение?", "Remove this message?"))
                rows.append([button(tr("Да, удалить", "Yes, remove"), "confirm", "remove"), button(cancel, "back")])
            elif mode == "review":
                replacement = {"input": [{"type": "text", "text": panel.replacement}]}
                lines.append(tr("**Новый текст**", "**New text**") + "\n" + preview(replacement, 600))
                rows.append([button(tr("Применить", "Apply"), "confirm", "edit"), button(cancel, "back")])
            elif mode == "edit":
                rows.append([button(cancel, "back")])
            else:
                if editable(item):
                    rows.append([button(tr("Изменить", "Edit"), "edit")])
                moves = []
                if i:
                    moves.append(button(tr("↑ Вверх", "↑ Up"), "up"))
                if i + 1 < count:
                    moves.append(button(tr("↓ Вниз", "↓ Down"), "down"))
                if moves:
                    rows.append(moves)
                rows.append([button(tr("Удалить", "Remove"), "remove")])
                rows.append([button(tr("‹ К списку", "‹ Back to queue"), "list")])
        panel.mid = await self.bot.tg.panel(panel.topic, "\n\n".join(lines), rows, panel.mid)
        panel.mode = mode
        panel.actions = actions

    async def tap(self, row, data, mid):
        panel = self.current(row)
        if not panel or panel.mid != mid or data not in panel.actions:
            return await self.expired(row["topic"])
        op, value = panel.actions[data]
        panel.actions.clear()
        panel.prompt = None
        if op == "confirm" or op in ("up", "down"):
            return await self.change(panel, value if op == "confirm" else op)
        panel.replacement = ""
        if op == "refresh":
            return await self.load(panel)
        if op == "page":
            panel.page, op = value, "list"
        elif op == "item":
            panel.index = value
        elif op == "edit":
            prompt = tr("Нажмите «Ответить» на это сообщение и пришлите новый текст.",
                        "Reply directly to this message with the new text.")
            if not self.bot.queue.paused(panel.tid):
                prompt += tr(" Очередь продолжает работать, пока вы редактируете.",
                             "The queue keeps running while you edit.")
            panel.prompt = await self.bot.tg.send(panel.topic, prompt, quiet=True)
            self.bot.s.mark_form(PROMPT, panel.topic, panel.prompt)
        await self.render(panel, op)

    async def text(self, row, msg):
        reply = msg.get("reply_to_message") or {}
        mid, topic = reply.get("message_id"), row["topic"]
        if not mid or reply.get("from", {}).get("id") != self.bot.tg.bot_id:
            return False
        panel = self.current(row)
        origin = reply.get("message_thread_id", topic)
        if not panel or panel.prompt != mid or origin != topic:
            if not (self.bot.s.was_form(PROMPT, topic, mid)
                    or (origin != topic and self.bot.s.was_form(PROMPT, origin, mid))):
                return False
            await self.expired(topic)
            return True
        text = (msg.get("text") or "").strip()
        if not text or len(text) > 4096 or text.startswith("/") or msg.get("date", 0) < time.time() - TTL:
            await self.bot.tg.send(topic, tr("Пришлите свежий текст от 1 до 4096 символов.",
                                             "Send fresh text of 1 to 4,096 characters."), quiet=True)
            return True
        panel.actions.clear()
        panel.prompt, panel.replacement = None, text
        await self.render(panel, "review")
        return True

    async def change(self, panel, op):
        submission = None if op == "clear" else panel.items[panel.index]["id"]
        text = panel.replacement if op == "edit" else None
        panel.replacement = ""
        try:
            ok = await self.bot.queue.change(panel.tid, panel.items, op, submission=submission, text=text)
        except ERRORS:
            await self.bot.tg.send(panel.topic, tr(
                "Изменение не подтверждено. Проверьте очередь перед повтором.",
                "Change unconfirmed. Check the queue before retrying."), quiet=True)
            return
        notice = (tr("✓ Очередь обновлена.", "✓ Queue updated.") if ok else
                  tr("Очередь успела измениться. Проверьте список.", "The queue changed. Check the list."))
        await self.load(panel, notice + "\n\n")

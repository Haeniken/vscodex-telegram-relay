#!/usr/bin/python3
"""Private, button-driven Telegram companion for VS Code in WSL."""
import asyncio
import fcntl
import http.client
import json
import logging
import os
import re
import secrets
import signal
import ssl
import sys
import time
from dataclasses import dataclass
from datetime import datetime

from relay import attachments, i18n, limits, new_dialog, settings, totp, ui
from relay.chat_controls import ChatControls
from relay.codex_link import (
    STATE,
    Observer,
    Rejected,
    active_compactions,
    active_sessions,
    editor_status,
    ensure_loaded,
    live_action,
    message_input,
    supports_attachments,
)
from relay.formatting import literal
from relay.i18n import tr
from relay.questions import Inbox
from relay.queue_editor import QueueEditor
from relay.queue_ops import ChatQueue
from relay.storage import (
    PAGE_SIZE,
    Store,
    after_steer,
    fingerprint,
    from_relay,
    input_digest,
    name,
    preview_title,
    public_items,
    safe,
    visible,
)
from relay.telegram_api import ApiError, Telegram, authorized
from relay.ui import CONTROLS, HOME, PANEL
from relay.uploads import Uploads

logger = logging.getLogger(__name__)


LIFETIME = 600
RETRY_LOOKUP = {"offline", "busy", "cold", "project"}


def now():
    return int(time.time())


@dataclass
class QueueTicket:
    topic: int
    tid: str
    submission: str
    digest: str
    binding: tuple | None
    origin: int | None
    expires: int
    panel: int | None = None
    file_count: int = 0


class Bot:
    def __init__(self, tg, codex, store, session=None):
        self.tg, self.codex, self.s = tg, codex, store
        self.session = session
        self.ready = False
        language = store.get("language")
        if not language and store.get("control"):
            # Older installs can have a translated control topic but no saved choice.
            language = store.get("panel_language") or (
                "en" if store.get("control_title") == "Codex · Controls and limits" else "ru")
            store.put("language", language)
        self.select_language(language or "ru")
        self.drafts = {}
        self.uploads = Uploads(self)
        self.tickets = {}
        self.new_prompts = {}
        self.presets = {}
        self.topic_lock = asyncio.Lock()
        self.control_lock = asyncio.Lock()
        self.commands_changed = asyncio.Event()
        self.commands_changed.set()
        self.pages = {}
        self.watch = {}
        self.retry_scan = {}
        self.pending_loads = {}
        self.load_lock = asyncio.Lock()
        self.started = now()
        self.compactions_since = time.time_ns() // 1_000_000
        self.home = None

        self.retry_topics = 0
        self.inbox = Inbox(self)
        self.queue = ChatQueue(self)
        self.queue_editor = QueueEditor(self)
        self.quick = ChatControls(self)

    def forget(self, tid, topic):
        self.uploads.forget(topic)
        self.pending_loads.pop(tid, None)
        self.s.unbind(tid, topic)
        self.inbox.forget(topic)
        self.queue_editor.forget(topic)
        self.quick.forget(tid)
        self.new_prompts.pop(topic, None)
        self.presets.pop(topic, None)
        self.drafts = {k: v for k, v in self.drafts.items() if v[1] != topic}
        self.tickets = {k: v for k, v in self.tickets.items() if v.topic != topic}

    async def trim(self):
        # Caller holds topic_lock across delivery, deletion and unbinding.
        if not self.home or self.retry_topics > now():
            return
        rooms = [r for r in self.s.recent(bound=True) if r["topic"] != self.home]
        for old in reversed(rooms[self.s.max_topics:]):
            try:
                await self.tg.remove_topic(old["topic"])
            except (ApiError, OSError, RuntimeError) as exc:
                logger.warning("Topic cleanup postponed (%s)", type(exc).__name__)
                self.retry_topics = now() + 60
                break
            self.forget(old["tid"], old["topic"])

    async def refresh_names(self):
        async with self.topic_lock:
            await self.trim()
            for row in self.s.recent(bound=True):
                topic = row["topic"]
                key = "label:" + str(topic)
                label = ui.label(row)
                if topic == self.home or self.s.get(key) == label:
                    continue
                try:
                    await self.tg.rename(topic, label)
                    self.s.put(key, label)
                except ApiError as exc:
                    if exc.missing_topic:
                        self.forget(row["tid"], topic)
                    else:
                        logger.warning("Topic rename postponed (%s)", exc.code)

    async def post(self, tid, body, rows=None, quiet=False, *, reply=None, dialog=False,
                   toolbar=False, question=False):
        async with self.topic_lock:
            for attempt in range(2):
                row = self.s.dialog(tid)
                topic = row["topic"]
                if not topic:
                    label = ui.label(row)
                    topic = await self.tg.topic(label)
                    self.s.db.execute("UPDATE dialogs SET topic=? WHERE tid=?", (topic, tid))
                    self.s.put("label:" + str(topic), label)
                try:
                    target = reply.get("mid") if reply and reply["topic"] == topic else None
                    if toolbar:
                        rows = self.quick.rows(tid, question)
                    text = ui.dialog_message(row, body) if dialog else body
                    mid = await self.tg.send(topic, text, rows, quiet, reply_to=target)
                except ApiError as exc:
                    if not exc.missing_topic or attempt:
                        raise
                    self.forget(tid, topic)
                    continue
                if toolbar:
                    self.quick.attach(tid, topic, mid, rows, question)
                self.s.touch(tid)
                await self.trim()
                return topic, mid

    async def panel(self, topic, text, rows, source=None):
        # Only edit a dedicated panel, never a delivered answer, alert or user prompt.
        key = "panel:" + str(topic)
        previous = source if source and source == self.s.get(key) else None
        mid = await self.tg.panel(topic, text, rows, previous)
        self.s.put(key, mid)

    @staticmethod
    def select_language(code):
        i18n.set_language(code)
        ui.refresh_buttons()

    @staticmethod
    def control_title():
        return tr("Codex · Управление и лимиты", "Codex · Controls and limits")

    async def language_menu(self, topic, source=None):
        await self.panel(topic, "🌐 **English / Русский**\n\nChoose your language · Выберите язык",
                         [[("English", "language:en"), ("Русский", "language:ru")]], source)

    async def command_menu(self):
        # Registration must never delay polling, including while locked.
        while True:
            await self.commands_changed.wait()
            self.commands_changed.clear()
            try:
                await self.tg.sync_commands(ui.bot_commands(self.session is not None))
            except (ApiError, OSError, http.client.HTTPException, ValueError) as exc:
                logger.warning("Command menu update postponed (%s)", type(exc).__name__)
                await asyncio.sleep(60)
                self.commands_changed.set()

    def control_missing(self):
        return self.home is not None and self.s.get("control_missing") == self.home

    def unlinked_topic(self, topic):
        return (type(topic) is int and topic > 1 and topic not in (self.home, self.s.get("control"))
                and not self.s.get("old_control:" + str(topic)) and not self.s.find(topic=topic))

    def mark_missing(self, topic):
        # Keep the old ID so setup can distinguish deletion from a new install.
        if topic and topic == self.home:
            self.s.put("control_missing", topic)
            self.s.put("old_control:" + str(topic), True)
            self.s.put("panel:" + str(topic), None)
            self.s.put("quota_card", {})
            if self.s.get("lock_topic", topic) == topic:
                self.s.put("lock_prompt", None)
                self.s.put("lock_topic", None)

    async def create_control(self):
        title = self.control_title()
        self.home = await self.tg.topic(title)
        self.s.put("control", self.home)
        self.s.put("control_missing", None)
        self.s.put("control_title", title)
        self.s.put("panel_language", None)

    async def control_panel(self, source=None):
        if not self.s.get("language"):
            await self.language_menu(self.home, source)
        else:
            await self.panel(self.home, ui.dashboard(self.s, await active_sessions()), HOME, source)
            self.s.put("panel_language", i18n.language())

    async def open_home(self, topic):
        try:
            async with self.control_lock:
                if self.home and not self.control_missing():
                    # Editing the saved panel also checks the destination. A deleted
                    # message is replaced in-place by Telegram.panel.
                    source = self.s.get("panel:" + str(self.home)) if topic != self.home else None
                    try:
                        await self.control_panel(source)
                    except ApiError as exc:
                        if not exc.missing_topic:
                            raise
                        self.mark_missing(self.home)
                if not self.home or self.control_missing():
                    await self.create_control()
                    await self.control_panel()
                target = self.home
        except (ApiError, OSError, http.client.HTTPException, json.JSONDecodeError):
            await self.tg.send(topic, tr("Не удалось открыть тему управления. Проверьте список тем и повторите /home.",
                                         "Could not open the controls. Check the topic list and retry /home."), quiet=True)
            return
        if topic != target:
            await self.tg.send(topic, self.control_title(),
                               [[(tr("Открыть управление ↗", "Open controls ↗"), f"topic:{target}")]], quiet=True)

    async def sync_control_title(self):
        title = self.control_title()
        if self.home and not self.control_missing() and self.s.get("control_title") != title:
            try:
                await self.tg.rename(self.home, title)
                self.s.put("control_title", title)
            except (ApiError, OSError) as exc:
                if isinstance(exc, ApiError) and exc.missing_topic:
                    self.mark_missing(self.home)
                else:
                    logger.warning("Could not rename the control topic")

    async def setup(self):
        self.home = self.s.get("control")
        if self.session and not self.session.remaining():
            try:
                topic = self.s.get("lock_topic", self.home) if self.s.get("lock_prompt") else self.home
                if topic == self.home and self.control_missing():
                    topic = None
                try:
                    await self.show_lock(topic)
                except ApiError as exc:
                    if not topic or not exc.missing_topic:
                        raise
                    self.mark_missing(topic)
                    await self.show_lock(None)
            except (ApiError, OSError):
                logger.warning("Could not send the lock prompt")
            logger.info("Telegram ready. Authenticator code required.")
            return
        if not self.home:
            await self.create_control()
        await self.sync_control_title()
        await self.scan(initial=True)
        # A dropped welcome panel must not stall workers after a successful unlock.
        self.ready = True
        if not self.control_missing() and (not self.s.get("language") or self.s.get("panel_language") != i18n.language()):
            try:
                await self.control_panel()
            except ApiError as exc:
                if not exc.missing_topic:
                    raise
                self.mark_missing(self.home)
        logger.info("Telegram ready. Private topics enabled. Observer online.")

    def index(self, data):
        since = self.s.get("my_messages") if self.s.get("relay", True) else None
        for row in data:
            if row.get("source") == "vscode" and not row.get("parentThreadId"):
                tid = row["id"]
                fallback = self.s.get("telegram_title:" + tid, "")
                created = row.get("createdAt")
                if (not fallback and type(since) is int and since > 0
                        and type(created) is int and created > 0 and created * 1000 >= since):
                    linked = self.s.dialog(tid)
                    if (linked and (linked["topic"] or 0) > 1 and linked["topic"] != self.home
                            and not linked["muted"]):
                        fallback = preview_title(row.get("preview"))
                self.s.remember(tid, name(row, fallback=fallback), row["updatedAt"])

    async def scan(self, initial=False):
        stamp = now()
        self.drafts = {k: v for k, v in self.drafts.items() if v[0] > stamp}
        for forms in (self.presets, self.new_prompts, self.queue_editor.panels):
            for topic, form in list(forms.items()):
                if form.expires <= stamp:
                    forms.pop(topic, None)
        page = await self.codex.threads()
        if self.pages.get(0) != page.get("nextCursor"):
            self.pages.clear()
        self.pages[0] = page.get("nextCursor")
        self.index(page["data"])
        active = await active_sessions()
        self.quick.update(active)
        new_store = not self.s.get("initialized")
        cutoff = self.s.get("last_scan", self.started)
        # The app server can drop an active turn before its last items reach the history index.
        self.watch = {tid: until for tid, until in self.watch.items() if until > stamp}
        self.watch.update({tid: stamp + 90 for tid in active})
        for row in self.s.recent(bound=True):
            until = row["touched"] // 1000000 + 90
            if until > stamp:
                self.watch.setdefault(row["tid"], until)
        targets = dict.fromkeys([*(m["id"] for m in reversed(page["data"])),
                                 *self.watch, *self.retry_scan])
        for tid in targets:
            row = self.s.dialog(tid)
            if not row:
                continue
            scanned, updated = row["scanned"], row["updated"]
            if tid not in self.watch and tid not in self.retry_scan:
                if scanned is None and updated < cutoff - (3600 if new_store else 10):
                    continue
                if not initial and scanned == updated and updated < stamp - 20:
                    continue
            seed, since, due, delay = self.retry_scan.get(tid, (new_store, cutoff, 0, 4))
            if stamp < due:
                continue
            try:
                await self.observe(row, seed, since)
            except (Rejected, ApiError, OSError, ValueError, KeyError) as exc:
                self.retry_scan[tid] = seed, since, stamp + delay, min(300, delay * 2)
                logger.warning("Dialog …%s deferred (%s %s)", tid[-6:], type(exc).__name__,
                                getattr(exc, "code", ""))
                continue
            self.retry_scan.pop(tid, None)
            if scanned != updated:
                self.s.db.execute("UPDATE dialogs SET scanned=? WHERE tid=?", (updated, tid))
        self.s.put("last_scan", stamp)
        if new_store:
            self.s.put("initialized", True)

    def show_update(self, item):
        kind = item.get("type")
        if kind == "reasoning":
            return self.s.get("summaries", True)
        if kind == "plan" or (kind == "agentMessage" and not item.get("questions")
                              and item.get("phase") in ("commentary", "partial_answer")):
            return self.s.get("progress", True)
        return True

    async def observe(self, row, initial, cutoff):
        tid = row["tid"]
        head = self.s.get("head:" + tid)
        marker = self.queue.marker(tid)
        cursor = None
        turns = []
        while True:
            page = await self.codex.turns(tid, cursor)
            stop = False
            for turn in page["data"]:
                if initial:
                    # At installation seed only the latest turn. Never export past conversations.
                    turns.append((turn, False))
                    stop = True
                    break
                same = head == turn["id"]
                if not same and (turn.get("startedAt") or 0) < cutoff - 10:
                    # Reopening an older thread must not post its historical answers.
                    if not turns:
                        turns.append((turn, (turn.get("completedAt") or 0) >= cutoff))
                    stop = True
                    break
                turns.append((turn, True))
                if same:
                    stop = True
                    break
            cursor = page.get("nextCursor")
            if stop or not cursor:
                break
        if turns and row["topic"]:
            latest = turns[0][0]
            if marker == self.queue.marker(tid) and tid not in self.quick.live:
                # The history index may still show the turn preceding a stop.
                if latest.get("status") == "interrupted" and not marker.get("key"):
                    self.queue.pause(tid, latest["id"])
                elif head and head == marker.get("turn") and latest.get("status") in ("inProgress", "completed"):
                    self.queue.active(tid, latest["id"])
            self.quick.adopt(row, turns)
        for turn, send in reversed(turns):
            follow = self.s.get("follow:" + tid)
            first = after_steer(turn, follow)
            since = self.s.get("my_messages", 0)
            # Older installs have no receipts for owner text. Seed untimed messages
            # once, then include new corrections in the same ongoing turn.
            seeded = since and self.s.get("user_head:" + tid) == [since, turn["id"]]
            for key, body, item in public_items(turn, include_user=bool(since)):
                pending_questions = (item.get("questions") if turn is turns[0][0]
                                     and item.get("type") == "agentMessage" else None)
                if self.s.seen(tid, key) and not (pending_questions and (tid, key) in self.inbox.reopen):
                    continue
                # Direct replies to corrections stay visible. Never replay skipped updates.
                if item is not first and not self.show_update(item):
                    self.s.mark(tid, key)
                    continue
                receipt = None
                reply = follow if item is first else None
                own = item.get("type") in ("userMessage", "steeringUserMessage")
                if own:
                    started = item.get("startedAtMs")
                    fresh = (started >= since if type(started) is int and started > 0 else
                             seeded or (turn.get("startedAt") or 0) * 1000 >= since)
                    if not fresh or from_relay(item, turn, follow) or self.s.get("my_messages") != since:
                        self.s.mark(tid, key)
                        continue
                if (send or reply) and not row["muted"] and self.s.get("relay", True):
                    if pending_questions:
                        receipt = await self.inbox.history(tid, turn, pending_questions, key, reply=reply)
                    else:
                        quiet = own or (not reply and body.startswith(("**💬", "**💡", "**📋", "**✍️")))
                        question = not own and item.get("phase") == "final_answer" and body.rstrip().endswith("?")
                        if question:
                            body = body.replace("**✅ Ответ**", "🟠 **Вопрос от Codex**", 1)
                        topic, mid = await self.post(tid, body, quiet=quiet, reply=reply, dialog=True,
                                                     toolbar=not own, question=question)
                        if type(mid) is int:
                            receipt = (topic, mid, now(), quiet)
                self.s.mark(tid, key, receipt)
                if reply and self.s.get("follow:" + tid) == reply:
                    self.s.put("follow:" + tid, None)
            if since and not seeded:
                self.s.put("user_head:" + tid, [since, turn["id"]])
            if head != turn["id"]:
                head = turn["id"]
                self.s.put("head:" + tid, head)

    async def compactions(self):
        for tid, key in (await active_compactions(self.compactions_since)).items():
            row = self.s.dialog(tid)
            if not row or self.s.seen(tid, key):
                continue
            if not row["muted"] and self.s.get("relay", True):
                await self.post(tid, ui.compaction_notice(), dialog=True, toolbar=True)
            self.s.mark(tid, key)

    async def quota(self):
        async with self.control_lock:
            snapshot = await self.codex.quota()
            checked_at = now()
            state, changes, received = limits.read_snapshot(self.s.get("quota", {}), snapshot, checked_at)
            if received and self.home and not self.control_missing() and self.s.get("alerts", True):
                try:
                    if self.s.get("quota_card_mode", False):
                        await limits.refresh_card(self.s, self.tg, self.home, state, changes, PANEL, checked_at)
                    elif changes:
                        await self.tg.send(self.home, "\n\n".join(changes), PANEL)
                except ApiError as exc:
                    if not exc.missing_topic:
                        raise
                    self.mark_missing(self.home)
            if received:
                self.s.put("quota", state)
                self.s.put("quota_at", checked_at)
            text = tr("**Лимиты Codex**", "**Codex limits**") + "\n\n" + limits.bars(state)
            if stamp := self.s.get("quota_at"):
                text += "\n\n" + limits.checked_label(stamp)
            if self.control_missing():
                text += tr("\n\nТема управления удалена. Создать заново — /home.",
                           "\n\nThe controls topic was deleted. Use /home to create it again.")
            return text

    async def periodic(self, op, seconds):
        while True:
            try:
                if not self.session:
                    await op()
                elif self.ready:
                    await self.session.run(op)
            except Exception as e:
                if self.codex.reader.done() or self.codex.proc.returncode is not None:
                    raise RuntimeError("Observer closed") from e
                logger.warning("%s failed (%s), will retry", op.__name__, type(e).__name__)
            await asyncio.sleep(seconds)

    async def dialogs(self, topic, offset=0, source=None):
        dialogs = self.s.recent(offset)
        if len(dialogs) <= PAGE_SIZE and self.pages:
            number = max(self.pages)
            if self.pages[number]:
                page = await self.codex.threads(self.pages[number])
                self.pages[number + 1] = page.get("nextCursor")
                self.index(page["data"])
                dialogs = self.s.recent(offset)
        active = await active_sessions()
        rows = []
        for d in dialogs[:PAGE_SIZE]:
            mark = "🟢" if d["tid"] in active else "↗" if d["topic"] else "＋"
            rows.append([(mark + "  " + ui.label(d, 40), ui.destination(d))])
        nav = []
        if offset:
            nav.append((tr("‹ Назад", "‹ Back"), f"dialogs:{max(0,offset-PAGE_SIZE)}"))
        if len(dialogs) > PAGE_SIZE:
            nav.append((tr("Ещё ›", "More ›"), f"dialogs:{offset+PAGE_SIZE}"))
        if nav:
            rows.append(nav)
        title = tr("**Диалоги**", "**Chats**") + f"   ·   {offset // PAGE_SIZE + 1}"
        info = (tr("↗  Открыть тему     ＋  Создать тему", "↗  Open topic     ＋  Create topic") if dialogs else tr("Нет доступных диалогов.", "No chats available."))
        await self.panel(topic, title + "\n\n" + info, rows + [[(tr("‹ Главная", "‹ Home"), "menu")]], source)

    def draft(self, topic, tid, action, binding, text="", mid=None, files=None):
        self.drafts = {k: v for k, v in self.drafts.items() if v[0] > now()}
        key = secrets.token_hex(8)
        self.drafts[key] = (now() + LIFETIME, topic, tid, action, binding, text, mid, files)
        return key

    async def compose(self, row, msg, *, files=None, require_confirmation=False):
        topic, tid = row["topic"], row["tid"]
        text = msg["text"].strip()
        if not (text or files) or len(text) > 4096 or msg["date"] < now() - LIFETIME:
            await self.tg.send(topic, tr("Пришлите свежее сообщение от 1 до 4096 символов.", "Send a new message of 1 to 4096 characters."), PANEL)
            return
        binding = (await active_sessions()).get(tid)
        if binding:
            self.queue.active(tid, binding[1])
        if self.queue.paused(tid):
            binding = None
        if (not require_confirmation and not self.s.get("confirm_send", False)
                and not (self.session and re.fullmatch(r"[0-9]{6}", text))):
            return await self.queue_text(topic, tid, binding, text, msg.get("message_id"), files=files)
        key = self.draft(topic, tid, "write", binding, text, msg.get("message_id"), files)
        await self.show_draft(key)

    async def prepare_files(self, topic, tid, files, deadline=None):
        if not files:
            return []
        inputs = await attachments.download(self.tg, files)
        row = self.s.find(topic=topic)
        if (not row or row["tid"] != tid or (deadline and deadline <= now())
                or (self.session and not self.session.remaining())):
            raise attachments.AttachmentError(tr("Вложение не отправлено. Проверьте тему и повторите отправку.",
                                                 "Attachment not sent. Check the topic and try again."))
        return inputs

    async def enqueue(self, tid, text, inputs):
        if inputs:
            return await self.codex.enqueue(tid, text, attachments=inputs)
        return await self.codex.enqueue(tid, text)

    async def queue_text(self, topic, tid, binding, text, mid, *, files=None):
        try:
            inputs = await self.prepare_files(topic, tid, files)
            submitted = await self.enqueue(tid, text, inputs)
        except attachments.AttachmentError as exc:
            return await self.tg.send(topic, str(exc), reply_to=mid)
        except Rejected:
            return await self.tg.send(topic, tr("Не удалось добавить сообщение в очередь.",
                                                "Could not add the message to the queue."), reply_to=mid)
        except (OSError, ValueError, KeyError):
            return await self.tg.send(topic, tr("Нет подтверждения. Перед повтором проверьте очередь и историю.",
                                                "Delivery unconfirmed. Check the queue and history before retrying."), reply_to=mid)
        key = secrets.token_hex(8)
        digest = input_digest(message_input(text, inputs)) if inputs else fingerprint(text)
        live = binding
        if binding and inputs and not await supports_attachments(binding):
            live = None
        ticket = QueueTicket(topic, tid, submitted, digest, live, mid, now() + LIFETIME, file_count=len(inputs))
        rows = ui.queue_buttons(key, live)
        status = tr("🕓 Сообщение добавлено в очередь.", "🕓 Message added to the queue.")
        paused = self.queue.paused(tid)
        if paused:
            rows = self.pause_rows(tid) + rows
            status += "\n" + ui.load_status("paused")
        notice = self.tg.send(topic, status, rows, True, reply_to=mid)
        if binding or paused:
            panel, info = await notice, ""
        else:
            # Loading the project must not depend on Telegram acknowledging the receipt.
            panel, info = await asyncio.gather(notice, self.load_dialog(tid, submitted, errors_only=True))
        if info:
            panel = await self.tg.panel(topic, status + "\n" + info, rows, panel)
        elif panel != mid:
            self.track_receipt(panel, topic, tid, submitted)
        ticket.panel = panel
        self.tickets[key] = ticket

    def track_receipt(self, panel, topic, tid, submitted):
        # Only the bot's own successful queue notices qualify. Never persist draft
        # text, action keys or a handle that could authorize an editor action.
        if type(panel) is int and panel > 0 and isinstance(submitted, str) and submitted:
            self.s.put("receipt:" + str(panel), [topic, tid, submitted, now() + 48 * 3600, 3])

    async def refresh_tickets(self):
        # Controls expire independently of delivery. Receipts survive restarts
        # and lock/unlock, but action keys never do.
        tickets = list(self.tickets.items())
        receipts = self.s.queue_receipts()
        queues = {}
        tids = {t.tid for _, t in tickets} | {r[1] for r in receipts.values()}
        for tid in tids:
            try:
                queues[tid] = {q["id"] for q in await self.codex.queued(tid)}
            except (OSError, Rejected, ValueError, KeyError):
                continue  # An unreadable queue is not an empty queue.
        for key, ticket in tickets:
            gone = ticket.tid in queues and ticket.submission not in queues[ticket.tid]
            if (gone or ticket.expires <= now()) and self.tickets.get(key) is ticket:
                self.tickets.pop(key)
                if ticket.panel and (not gone or ticket.panel not in receipts):
                    await self.tg.clear_buttons(ticket.panel)
        for panel, receipt in receipts.items():
            topic, tid, submitted, deadline, attempts = receipt
            # A callback may have repurposed this panel during the queue read.
            key = "receipt:" + str(panel)
            if self.s.get(key) != receipt:
                continue
            row = self.s.dialog(tid)
            if deadline <= now() or not row or row["topic"] != topic:
                self.s.forget_receipt(panel)
                continue
            if tid not in queues or submitted in queues[tid]:
                continue
            try:
                await self.tg.call("deleteMessage", message_id=panel)
            except (ApiError, OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
                if attempts > 1 and (not isinstance(exc, ApiError) or exc.code == 429 or (exc.code or 0) >= 500):
                    self.s.put(key, [topic, tid, submitted, deadline, attempts - 1])
                    continue
            self.s.forget_receipt(panel)

    async def queue_action(self, row, op, key, source):
        topic, tid = row["topic"], row["tid"]
        ticket = self.tickets.get(key)
        if (not ticket or ticket.expires <= now() or (ticket.topic, ticket.tid) != (topic, tid)
                or (ticket.panel and source != ticket.panel)
                or (op == "promote" and (not ticket.binding or self.queue.paused(tid)))):
            await self.tg.send(topic, tr("Кнопка устарела. Проверьте очередь и историю.",
                                         "Button expired. Check the queue and history."), quiet=True)
            return
        # A different task cannot take this correction. Keep cancellation available.
        if op == "promote" and (await active_sessions()).get(tid) != ticket.binding:
            if self.tickets.get(key) is ticket:
                ticket.binding = None
                self.s.forget_receipt(ticket.panel)
                ticket.panel = await self.tg.panel(
                    topic, tr("Задача сменилась. Сообщение осталось в очереди, если его ещё не забрали.",
                              "The task changed. The message stays queued until picked up."),
                    ui.queue_buttons(key, None), source)
            return
        if self.tickets.pop(key, None) is not ticket:
            return
        self.s.forget_receipt(ticket.panel)
        try:
            text = await self.change_submission(ticket, op)
        except (OSError, Rejected, ValueError, KeyError):
            text = tr("Действие не подтверждено. Перед повтором проверьте очередь и историю.",
                      "Action unconfirmed. Check the queue and history before retrying.")
        await self.tg.panel(topic, text, [], source)

    async def change_submission(self, ticket, op):
        tid, submitted = ticket.tid, ticket.submission
        gone = tr("Сообщения уже нет в очереди. Проверьте историю диалога.",
                  "This message has already left the queue. Check the chat history.")
        item = next((q for q in await self.codex.queued(tid) if q["id"] == submitted), None)
        if not item:
            return gone
        parts = item["input"]
        if ticket.file_count:
            unchanged = input_digest(parts) == ticket.digest
        else:
            unchanged = (len(parts) == 1 and parts[0].get("type") == "text"
                         and fingerprint(parts[0]["text"]) == ticket.digest)
        if not unchanged:
            return tr("Сообщение изменено в редакторе. Очередь не менялась.",
                      "The message was edited in the editor. The queue is unchanged.")
        if op == "promote" and ticket.file_count and not await supports_attachments(ticket.binding):
            return tr("Вложение осталось в очереди. Для быстрой отправки обновите окно VS Code.",
                      "Attachment left in the queue. Reload the VS Code window to use Send now.")
        # Only a confirmed deletion of this submission authorizes live delivery.
        if not await self.codex.remove_queued(tid, submitted):
            return gone
        if op == "withdraw":
            return tr("✓ Отправка отменена.", "✓ Sending cancelled.")
        text = parts[0]["text"] if len(parts) > ticket.file_count else ""
        # The editor adds optional fields (e.g. detail=null) to queued images.
        inputs = [{"type": "image", "url": p["url"]} if p["type"] == "image"
                  else {"type": "text", "text": p["text"], "text_elements": []}
                  for p in parts[len(parts) - ticket.file_count:]]
        result = await self.send_live(ticket.topic, tid, "steer", ticket.binding, text, ticket.origin, inputs)
        if result == "ok":
            return tr("⚡ Сообщение передано в текущую задачу.", "⚡ Message sent to the current task.")
        if result == "stale":
            # The editor rejected the turn precondition before submitting anything.
            await self.enqueue(tid, text, inputs)
            return tr("Задача завершилась. Сообщение возвращено в очередь.",
                      "The task finished. The message was returned to the queue.")
        return tr("Сообщение снято с очереди. Отправка в текущую задачу не подтверждена. Проверьте историю.",
                  "Removed from the queue. Delivery to the current task is unconfirmed. Check the chat history.")

    async def show_draft(self, key):
        deadline, topic, tid, _, binding, text, mid, files = self.drafts[key]
        choices = [[(tr("В очередь", "Add to queue"), "enqueue:" + key), (tr("Отмена", "Cancel"), "cancel:" + key)]]
        if binding and (not files or await supports_attachments(binding)):
            choices.insert(0, [(tr("⚡ Скорректировать сейчас", "⚡ Steer now"), "steer:" + key)])
        hint = tr("Задача выполняется", "Task in progress") if binding else tr("Доступна очередь", "Ready to queue")
        preview = literal(ui.shorten(safe(text), 160))
        if files:
            names = ["📎 " + literal(safe(attachments.describe(f))) for f in files]
            preview = "\n> ".join(filter(None, [preview, *names]))
        # A lost response can mean Telegram already displayed the card. Both copies
        # share a single-use draft key. Never repeat dispatch, enqueue or steer.
        for attempt in range(2):
            left = deadline - now()
            if left <= 0 or key not in self.drafts or self.s.dialog(tid)["topic"] != topic:
                return
            minutes = (left + 59) // 60
            body = f"**{hint}**   ·   " + tr(f"{minutes} мин", f"{minutes} min") + f"\n\n> {preview}"
            try:
                await self.tg.send(topic, body, choices, True, reply_to=mid)
                logger.info("Draft controls delivered (attempt %d)", attempt + 1)
                return
            except ssl.SSLCertVerificationError:
                raise
            except (OSError, http.client.HTTPException, json.JSONDecodeError, ApiError) as exc:
                if attempt or isinstance(exc, ApiError) and (exc.code or 0) < 500:
                    raise
                logger.warning("Draft controls unconfirmed (%s), retrying the same card", type(exc).__name__)
                await asyncio.sleep(1)

    async def last_draft(self, row):
        for key, draft in reversed(self.drafts.items()):
            if draft[0] > now() and draft[1:4] == (row["topic"], row["tid"], "write"):
                return await self.show_draft(key)
        await self.tg.send(row["topic"], tr(
            "Нет активного черновика. Перед повторной отправкой проверьте историю и очередь.",
            "No active draft. Check history and the queue before resending."), CONTROLS)

    async def load_state(self, tid, submitted=None):
        """Defer only a lookup that failed before a resume RPC was sent."""
        async with self.load_lock:
            self.pending_loads.pop(tid, None)
            if self.queue.paused(tid):
                return "paused"
            state = await ensure_loaded(tid)
            if state in RETRY_LOOKUP:
                try:
                    items = await self.queue.items(tid)
                except (OSError, Rejected, ValueError, KeyError):
                    items = []
                if items and (submitted is None or any(q["id"] == submitted for q in items)):
                    self.pending_loads[tid] = (now() + LIFETIME, self.queue.snapshot(items))
            return state

    async def load_dialog(self, tid, submitted=None, *, errors_only=False):
        state = await self.load_state(tid, submitted)
        if errors_only and state in ("idle", "active", "resumed"):
            return ""
        return ui.load_status(state, tid in self.pending_loads)

    async def retry_loads(self):
        for tid in list(self.pending_loads):
            async with self.load_lock:
                pending = self.pending_loads.get(tid)
                if not pending:
                    continue
                expires, expected = pending
                if now() >= expires or self.queue.paused(tid):
                    self.pending_loads.pop(tid, None)
                    continue
                try:
                    items = await self.queue.items(tid)
                except (OSError, Rejected, ValueError, KeyError):
                    continue
                if tid not in self.pending_loads:
                    continue
                # A changed queue invalidates this request. Never retry a resume with an unknown outcome.
                self.pending_loads.pop(tid)
                if self.queue.snapshot(items) != expected or now() >= expires:
                    continue
                state = await ensure_loaded(tid)
                if state in RETRY_LOOKUP and self.s.dialog(tid)["topic"]:
                    self.pending_loads[tid] = pending

    async def apply(self, topic, tid, op, key, *, queued=None):
        draft = self.drafts.get(key)
        if not draft or draft[1:3] != (topic, tid) or draft[0] < now():
            return tr("Кнопка устарела. Пришлите сообщение заново.", "This button has expired. Send the message again.")
        deadline, _, _, kind, binding, text, mid, files = draft
        if op == "cancel":
            self.drafts.pop(key)
            return tr("Отменено.", "Cancelled.")
        if kind == "write" and op in ("enqueue", "steer"):
            if op == "steer" and not binding:
                return tr("Нет привязки к текущей задаче. В очередь ничего не отправлено.", "No active task is linked. Nothing was queued.")
        elif kind != op or op != "stop":
            return tr("Неверная кнопка.", "Invalid button.")
        self.drafts.pop(key)
        if files and op == "steer" and not await supports_attachments(binding):
            return tr("Вложение не отправлено. Выполните Developer: Reload Window в VS Code и повторите.",
                      "Attachment not sent. Run Developer: Reload Window in VS Code and try again.")
        try:
            inputs = await self.prepare_files(topic, tid, files, deadline)
        except attachments.AttachmentError as exc:
            return str(exc)
        if op == "enqueue":
            submitted = await self.enqueue(tid, text, inputs)
            status = tr("🕓 Добавлено в очередь. ", "🕓 Added to queue. ")
            if not queued:
                return status + await self.load_dialog(tid, submitted)
            return await queued(status, submitted)
        result = await self.send_live(topic, tid, op, binding, text, mid, inputs)
        if result == "ok":
            if op == "steer":
                return tr("⚡ Codex принял корректировку.", "⚡ Codex accepted your correction.")
            return tr("⏹ Остановка запрошена. Очередь на паузе.", "⏹ Stop requested. Queue paused.")
        if result == "timeout":
            return tr("Нет подтверждения от VS Code. Проверьте диалог перед повтором. Очередь не менялась.", "No confirmation from VS Code. Check the chat before retrying. The queue is unchanged.")
        return tr("Текущая задача сменилась или недоступна. В очередь ничего не отправлено.", "The task changed or is unavailable. Nothing was queued.")

    async def send_live(self, topic, tid, op, binding, text, mid, inputs=None):
        if self.queue.paused(tid):
            return "stale"
        if op == "steer":
            # Install the marker before the RPC. A reply can arrive before its acknowledgement.
            previous = self.s.get("follow:" + tid)
            marker = {"turn": binding[1], "hash": fingerprint(text), "topic": topic, "mid": mid}
            if inputs:
                marker["input_hash"] = input_digest(message_input(text, inputs))
            self.s.put("follow:" + tid, marker)
            self.watch[tid] = now() + 90
        result = await live_action(binding, op, tid, text, **({"attachments": inputs} if inputs else {}))
        if op == "stop" and result == "ok":
            self.queue.pause(tid, binding[1])
            self.quick.stops.pop(tid, None)
            self.watch[tid] = now() + 90
        if op == "steer" and result not in ("ok", "timeout") and self.s.get("follow:" + tid) == marker:
            self.s.put("follow:" + tid, previous)
        return result

    def resume_key(self, tid, items=None):
        key = "resume_queue:" + self.queue.marker(tid)["key"]
        return key if items is None else key + ":" + self.queue.snapshot(items)

    def pause_rows(self, tid):
        return [[(tr("▶ Продолжить", "▶ Resume"), self.resume_key(tid)),
                 (tr("Очередь", "Queue"), "queue")]]

    async def quick_action(self, row, data, source):
        op, _, arg = data.partition(":")
        tid = row["tid"]
        stale = tr("Кнопка устарела. Проверьте очередь через /queue.",
                   "Button expired. Check the queue with /queue.")
        if op == "halt":
            binding = self.quick.claim(row, source, arg)
            if not binding:
                return stale
            result = await self.send_live(row["topic"], tid, "stop", binding, "", None)
            if result == "ok":
                return tr("⏹ Остановка запрошена. Очередь на паузе.", "⏹ Stop requested. Queue paused.")
            if result == "timeout":
                return tr("Остановка не подтверждена. Проверьте диалог в VS Code.",
                          "Stop unconfirmed. Check the chat in VS Code.")
            return stale
        if op != "resume_queue":
            return stale
        try:
            result = await self.queue.resume(tid, arg)
        except (OSError, KeyError, ValueError, Rejected):
            result = "unconfirmed"
        if result == "ok":
            self.watch[tid] = now() + 90
            return tr("▶ Очередь запущена.", "▶ Queue resumed.")
        if result == "empty":
            return tr("Очередь пуста. Добавьте сообщение и нажмите «Продолжить».",
                      "Queue empty. Add a message and tap Resume.")
        if result == "reload":
            return tr("Обновите адаптер в VS Code через Developer: Reload Window. Затем откройте /queue.",
                      "Run Developer: Reload Window in VS Code, then open /queue.")
        if result == "stale":
            return stale
        if result in ("timeout", "unconfirmed"):
            return tr("Запуск не подтверждён. Перед повтором проверьте /queue и /history.",
                      "Start unconfirmed. Check /queue and /history before retrying.")
        return ui.load_status(result)

    def controls(self, row, active):
        tid = row["tid"]
        return ui.controls(row, active, self.s.get("confirm_send", False),
                           resume=self.resume_key(tid) if self.queue.paused(tid) else None)

    async def buttons(self, topic, row, data, source=None):
        op, _, arg = data.partition(":")
        if op == "settings" and arg in ("summaries", "progress"):
            self.s.put(arg, not self.s.get(arg, True))
        elif op == "settings" and arg == "quota_card":
            self.s.put("quota_card_mode", not self.s.get("quota_card_mode", False))
        if op == "language" and not arg:
            await self.language_menu(topic, source)
        elif op == "language" and arg in ("en", "ru"):
            self.s.put("language", arg)
            self.select_language(arg)
            self.commands_changed.set()
            await self.sync_control_title()
            await self.panel(topic, ui.dashboard(self.s, await active_sessions()), HOME, source)
            self.s.put("panel_language", arg)
        elif op == "menu":
            await self.panel(topic, ui.dashboard(self.s, await active_sessions()), HOME, source)
        elif op == "dialogs" and arg.isdecimal():
            await self.dialogs(topic, int(arg), source)
        elif op == "active":
            live, online, total = await editor_status()
            rows = []
            for key in live:
                d = self.s.dialog(key)
                if d:
                    rows.append([("🟢  " + ui.label(d, 40), ui.destination(d))])
            text = tr("**В работе**", "**Active**")
            if not online:
                text += "\n\n" + ui.load_status("offline")
            elif rows:
                text += f"   ·   {len(rows)}"
            elif live:
                text += tr("\n\nСписок диалогов обновляется.", "\n\nThe chat list is updating.")
            else:
                text += tr("\n\nАктивных задач пока не видно.", "\n\nNo active tasks found.")
            if 0 < online < total:
                text += tr("\nНе все окна VS Code ответили.", "\nSome VS Code windows did not respond.")
            await self.panel(topic, text, rows + [[(tr("Обновить", "Refresh"), "active"), (tr("‹ Главная", "‹ Home"), "menu")]], source)
        elif op == "limits":
            snapshot = await self.quota()
            await self.panel(topic, snapshot, [[(tr("Обновить", "Refresh"), "limits"), (tr("‹ Главная", "‹ Home"), "menu")]], source)
        elif op == "defaults":
            await new_dialog.begin_preset(self, topic)
        elif op in ("settings", "relay", "alerts", "my_messages", "confirm_send"):
            if op == "my_messages":
                self.s.put(op, 0 if self.s.get(op) else time.time_ns() // 1_000_000)
            elif op == "confirm_send":
                # A double tap or a stale menu must not invert the requested mode.
                if arg in ("on", "off"):
                    self.s.put(op, arg == "on")
            elif op != "settings":
                self.s.put(op, not self.s.get(op, True))
            await self.panel(topic, *ui.settings(self.s), source)
        elif op == "open" and arg.isdecimal():
            d = self.s.find(index=int(arg))
            if d:
                active = d["tid"] in await active_sessions()
                target, mid = await self.post(d["tid"], *self.controls(d, active))
                self.s.put("panel:" + str(target), mid)
                if topic in (None, self.home, 1) or self.s.find(topic=topic) or self.unlinked_topic(topic):
                    await self.panel(topic, tr("**Тема открыта**\n\n", "**Topic opened**\n\n") + literal(ui.label(d)),
                                     [[(tr("Перейти в тему ↗", "Open topic ↗"), f"topic:{target}")]] + PANEL, source)
        elif row:
            tid = row["tid"]
            if op in ("controls", "mute"):
                if op == "mute":
                    self.s.db.execute("UPDATE dialogs SET muted=1-muted WHERE tid=?", (tid,))
                d = self.s.dialog(tid)
                await self.panel(topic, *self.controls(d, tid in await active_sessions()), source)
            elif op == "reply":
                hint = tr(
                    "**Ответ для Codex**\n\nНапишите сообщение в эту тему и выберите способ отправки.",
                    "**Reply to Codex**\n\nEnter your message in this topic and choose how to send it.")
                if not self.s.get("confirm_send", False):
                    hint = tr("Напишите ответ в эту тему. Он сразу попадёт в очередь.",
                              "Send your reply in this topic. It will go straight to the queue.")
                await self.tg.send(topic, hint, quiet=True)
            elif op == "load":
                await self.tg.send(topic, await self.load_dialog(tid), CONTROLS)
            elif op == "history":
                try:
                    page = await self.codex.turns(tid)
                except (Rejected, OSError, ValueError, KeyError):
                    await self.tg.send(topic, tr("Не удалось загрузить историю. Попробуйте ещё раз через несколько секунд.",
                                                 "Could not load history. Try again in a few seconds."), CONTROLS)
                    return
                include_user = self.s.get("my_messages") and self.s.get("relay", True) and not row["muted"]
                recent = [text for t in reversed(page["data"]) for _, text in visible(t, include_user=include_user)]
                await self.tg.send(topic, ui.history(row, recent), CONTROLS)
            elif op == "queue":
                await self.queue_editor.show(row, source)
            elif op == "stop" and not arg:
                binding = (await active_sessions()).get(tid)
                if not binding:
                    await self.tg.send(topic, tr("Активная задача не найдена.", "No active task found."), PANEL)
                    return
                key = self.draft(topic, tid, "stop", binding)
                await self.tg.send(topic, tr("Остановить текущую задачу и поставить очередь этого диалога на паузу?",
                                             "Stop the current task and pause this chat's queue?"),
                                   [[(tr("Да, остановить", "Yes, stop"), "stop:" + key), (tr("Отмена", "Cancel"), "cancel:" + key)]])
            elif op in ("new", "model"):
                await new_dialog.begin(self, row, edit_model=op == "model")
            elif op == "pick":
                await new_dialog.tap(self, row, data, source)
            elif op in ("promote", "withdraw"):
                await self.queue_action(row, op, arg, source)
            elif op in ("steer", "enqueue", "stop", "cancel"):
                progress = receipt = None
                async def confirm_queue(status, submitted):
                    nonlocal progress, receipt
                    if self.queue.paused(tid):
                        receipt = submitted
                        return status + ui.load_status("paused")
                    # A stalled Telegram connection must not delay the editor request.
                    notice = self.tg.send(topic, status + tr("Подключаюсь к VS Code…",
                                                             "Connecting to VS Code…"), quiet=True)
                    progress, state = await asyncio.gather(notice, self.load_state(tid, submitted),
                                                           return_exceptions=True)
                    if isinstance(progress, BaseException):
                        logger.warning("Could not display queue progress")
                    if isinstance(state, (Rejected, OSError, ValueError, KeyError)):
                        state = "unconfirmed"
                    elif isinstance(state, BaseException):
                        raise state
                    if state in ("idle", "active", "resumed"):
                        receipt = submitted
                    return status + ui.load_status(state, tid in self.pending_loads)
                try:
                    result = await self.apply(topic, tid, op, arg, queued=confirm_queue)
                except Rejected:
                    result = tr("Codex отклонил запрос. Проверьте диалог в VS Code.", "Codex rejected the request. Check the chat in VS Code.")
                except (OSError, ValueError, KeyError):
                    result = tr("Нет подтверждения доставки. Проверьте диалог в VS Code перед повтором.", "Delivery unconfirmed. Check the chat in VS Code before retrying.")
                rows = self.pause_rows(tid) if self.queue.paused(tid) else [[(tr("☰ Управление", "☰ Controls"), "controls")]]
                if type(progress) is int:
                    panel = await self.tg.panel(topic, result, rows, progress)
                else:
                    panel = await self.tg.send(topic, result, rows, True)
                if receipt and panel != source:
                    self.track_receipt(panel, topic, tid, receipt)

    def lock_prompt(self, rejected=False):
        left, retry = self.session.attempts()
        if retry:
            until = datetime.fromtimestamp(retry, limits.DISPLAY_TZ).strftime("%H:%M:%S %Z")
            return tr(f"🔒 Пять ошибок. Вход заблокирован до {until}. После этого отправьте новый код.",
                      f"🔒 Five failed attempts. Sign-in is paused until {until}. Send a new code then.")
        if rejected:
            return tr(f"🔒 Код не принят. Осталось попыток — {left} из {totp.MAX_FAILURES}. "
                      "Дождитесь нового кода в приложении и отправьте его один раз.",
                      f"🔒 Code rejected. Attempts left — {left} of {totp.MAX_FAILURES}. "
                      "Wait for a new code in your app and send it once.")
        return tr("🔒 Доступ закрыт. Отправьте 6 цифр из приложения-аутентификатора или /unlock и код. "
                  "Дождитесь подтверждения, оно может занять несколько секунд.",
                  "🔒 Locked. Send the six digits from your authenticator app or /unlock followed by the code. "
                  "Wait for confirmation. It may take a few seconds.")

    async def show_lock(self, topic, rejected=False, unsent=False):
        text = self.lock_prompt(rejected)
        if unsent:
            text += "\n\n" + tr("Сообщение не отправлено. После входа отправьте его заново.",
                                "Message not sent. Send it again after signing in.")
        previous = self.s.get("lock_prompt")
        # Editing by message ID leaves the reminder in its original topic.
        move = previous and self.s.get("lock_topic", self.home) != topic
        mid = await self.tg.panel(topic, text, [], None if move else previous)
        self.s.put("lock_prompt", mid)
        self.s.put("lock_topic", topic)
        if move and previous != mid:
            await self.remove_auth_message(previous)

    async def remove_auth_message(self, mid):
        if not mid:
            return False
        try:
            return await self.tg.call("deleteMessage", message_id=mid)
        except (ApiError, OSError):
            logger.warning("Could not remove an authenticator message")
            return False

    def clear_pending(self):
        self.drafts.clear()
        self.uploads.clear()
        self.quick.stops.clear()
        self.queue_editor.clear()
        self.tickets.clear()
        self.new_prompts.clear()
        self.presets.clear()
        self.pending_loads.clear()
        self.inbox.reset_session()

    async def unlock(self, topic, msg, code):
        already_open = bool(self.session.remaining())
        accepted = not already_open and self.session.verify(code, msg["date"])
        if accepted:
            # Drop expired drafts and automatic queue retries before yielding to a worker.
            self.clear_pending()
            # A conversation with an unanswered question may have left the recent page.
            self.watch.update({tid: now() + 90 for tid, event in self.inbox.reopen
                               if not event.startswith("rpc:")})
            self.compactions_since = time.time_ns() // 1_000_000
            response = self.session.run(self.welcome, topic)
        elif already_open:
            response = self.tg.send(topic, tr("Доступ уже открыт. Закрыть — /lock.",
                                              "Already unlocked. Send /lock to lock now."))
        else:
            response = self.show_lock(topic, rejected=True)
        # Report the outcome without waiting for either deletion.
        _, removed, result = await asyncio.gather(
            self.remove_auth_message(msg.get("message_id")),
            self.remove_auth_message(self.s.get("lock_prompt") if accepted else None),
            response, return_exceptions=True)
        if removed:
            self.s.put("lock_prompt", None)
        if isinstance(result, BaseException):
            raise result

    async def welcome(self, topic):
        until = datetime.fromtimestamp(self.session.expires, limits.DISPLAY_TZ).strftime("%d.%m %H:%M %Z")
        text = tr(f"🔓 Доступ открыт на {self.session.hours} ч, до {until}. Закрыть сейчас — /lock.",
                  f"🔓 Access granted for {self.session.hours} h until {until}. Lock now with /lock.")
        if self.ready:
            return await self.tg.send(topic, text, HOME)
        mid = None
        try:
            mid = await self.tg.send(topic, text + tr("\nЗагружаю диалоги…", "\nLoading chats…"), HOME)
        except (ApiError, OSError):
            logger.warning("Could not confirm sign-in")
        try:
            await self.setup()
        except (ApiError, OSError, Rejected, KeyError, ValueError):
            if type(mid) is int:
                await self.tg.panel(topic, text + tr("\nНе удалось загрузить меню. Повторите /menu.",
                                                     "\nCould not load the menu. Try /menu again."), HOME, mid)
            raise
        if type(mid) is int:
            await self.tg.panel(topic, text, HOME, mid)

    async def handle(self, update):
        if not authorized(update, self.tg.owner, self.tg.bot_id):
            return
        query = update.get("callback_query")
        msg = query["message"] if query else update["message"]
        topic = msg.get("message_thread_id")
        text = "" if query else (msg.get("text") or "").strip()
        command = text.split(maxsplit=1)[0].split("@")[0] if text else ""
        if not self.session:
            if command in ("/unlock", "/lock"):
                await self.tg.send(topic, tr("TOTP отключён. Включите его в WSL.",
                                             "TOTP is off. Enable it in WSL."))
                return
            return await self.dispatch(query, msg, topic)

        if command == "/lock":
            self.session.lock()
            self.clear_pending()
            await self.show_lock(topic)
            return
        if command == "/unlock" or (re.fullmatch(r"[0-9]{6}", text) and
                                    (not self.session.remaining() or self.session.is_code(text, msg["date"]))):
            code = text.split(maxsplit=1)[-1]
            if re.fullmatch(r"[0-9]{6}", code):
                await self.unlock(topic, msg, code)
            elif not self.session.remaining():
                await self.show_lock(topic)
            else:
                await self.tg.send(topic, tr("Отправьте /unlock и 6 цифр.", "Send /unlock and six digits."))
            return
        if not self.session.remaining():
            if query:
                await self.tg.call("answerCallbackQuery", callback_query_id=query["id"],
                                   text=self.lock_prompt(), show_alert=True)
            elif text or msg.get("rich_message") or self.is_attachment(msg):
                await self.show_lock(topic, unsent=not text.startswith("/"))
            return
        await self.session.run(self.dispatch, query, msg, topic)

    @staticmethod
    def is_attachment(msg):
        return any(key in msg for key in ("audio", "video", "voice", "video_note", "sticker",
                                           "photo", "animation", "document", "contact", "location"))

    async def dispatch(self, query, msg, topic):
        if self.session and not self.ready:
            await self.setup()
        if (self.uploads.pending and not query and (msg.get("text") or self.is_attachment(msg))
                and not (msg.get("text") or "").lstrip().startswith("/")):
            await self.uploads.flush(before=(topic, msg.get("media_group_id")))
        async with self.topic_lock:
            row = self.s.find(topic=topic) if topic else None
            if row and (query or msg.get("text") or self.is_attachment(msg)):
                self.s.touch(row["tid"])
        if query:
            data = query.get("data", "")
            if row and data.startswith(("halt:", "resume_queue:")):
                feedback = await self.quick_action(row, data, msg["message_id"])
                try:
                    await self.tg.call("answerCallbackQuery", callback_query_id=query["id"], text=feedback[:200])
                except ApiError:
                    await self.tg.send(topic, feedback, quiet=True)
                panel = self.queue_editor.current(row)
                if panel and panel.mode == "list":
                    await self.queue_editor.load(panel)
                return
            try:
                await self.tg.call("answerCallbackQuery", callback_query_id=query["id"])
            except ApiError:
                return
            if data.startswith("preset:"):
                await new_dialog.preset_tap(self, topic, data, msg["message_id"])
            elif row and data.startswith("qe:"):
                await self.queue_editor.tap(row, data, msg["message_id"])
            elif row and data.startswith("q:"):
                await self.inbox.tap(row, data, msg["message_id"])
            elif (row or topic in (None, self.home, 1)
                  or self.unlinked_topic(topic) and msg["message_id"] == self.s.get("panel:" + str(topic))):
                await self.buttons(topic, row, data, msg["message_id"])
        elif self.is_attachment(msg):
            await self.uploads.receive(row, msg, topic)
        elif msg.get("rich_message") and not msg.get("text"):
            await self.tg.send(topic, tr("Сообщение не отправлено. Пришлите его обычным текстом без сложного оформления.",
                                         "Message not sent. Send it as plain text without rich formatting."))
        elif msg.get("text"):
            command = msg["text"].strip()
            name, sep, username = command.partition("@")
            if sep and username.lower() == str(self.tg.username).lower():
                command = name
            if command == "/home":
                return await self.open_home(topic)
            reply = msg.get("reply_to_message") or {}
            if (not command.startswith("/") and reply.get("message_id")
                    and await self.queue_editor.text(row or {"topic": topic, "tid": None}, msg)):
                return
            if (not command.startswith("/") and reply.get("from", {}).get("id") == self.tg.bot_id
                    and self.s.was_form("preset", topic, reply.get("message_id"))):
                await self.tg.send(topic, tr("Используйте кнопки выбора параметров. Текст не отправлен.",
                                             "Use the selection buttons. Your text was not sent."), quiet=True)
                return
            if topic not in (None, self.home, 1) and not row and not command.startswith("/"):
                if (self.unlinked_topic(topic) and command
                        and len(command) <= 4096 and msg["date"] >= now() - LIFETIME
                        and not (self.session and re.fullmatch(r"[0-9]{6}", command))):
                    return await new_dialog.begin_preset(self, topic, command)
                await self.tg.send(topic, tr("Эта тема не связана с диалогом. Откройте /home и выберите диалог. Сообщение не отправлено.",
                                             "No chat is linked to this topic. Choose a chat from /home. Message not sent."))
                return
            if command == "/language" or (command == "/start" and not self.s.get("language")):
                await self.language_menu(topic)
            elif command in ("/dialogs", "/active", "/limits", "/settings"):
                await self.buttons(topic, row, "dialogs:0" if command == "/dialogs" else command[1:])
            elif command in ("/new", "/model", "/stop", "/queue", "/history", "/draft"):
                if not row:
                    await self.tg.send(topic, tr("Откройте тему нужного диалога и повторите команду там.",
                                                 "Open a chat topic and repeat the command there."), PANEL, True)
                elif command == "/draft":
                    await self.last_draft(row)
                else:
                    await self.buttons(topic, row, command[1:])
            elif command.startswith("/") and command not in ("/menu", "/start"):
                await self.tg.send(topic, tr("Команда не распознана. Откройте /menu. Текст не отправлен.",
                                             "Unknown command. Open /menu. The text was not sent."), quiet=True)
            elif not row or command in ("/menu", "/start"):
                hint = ""
                if command not in ("/menu", "/start"):
                    hint = tr("Сообщение не отправлено. Откройте диалог и отправьте текст в его тему.\n\n",
                              "Message not sent. Open a chat and send the text in its topic.\n\n")
                await self.panel(topic, hint + ui.dashboard(self.s, await active_sessions()), HOME)
            elif await new_dialog.reply(self, row, msg):
                return
            elif not await self.inbox.text(row, msg):
                await self.compose(row, msg)

    async def poll(self):
        delay = 1
        while True:
            try:
                events = await self.tg.call("getUpdates", offset=self.s.get("offset", 0),
                                            timeout=1 if self.uploads.pending else 10)
                delay = 1
            except Exception as exc:
                if isinstance(exc, ApiError) and exc.code in (401, 409):
                    raise
                logger.warning("Polling failed (%s), will retry", type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)
                continue
            for update in events:
                if update["update_id"] < self.s.get("offset", 0):
                    continue
                # At-most-once action delivery. Never repeat a prompt after a crash.
                self.s.put("offset", update["update_id"] + 1)
                try:
                    await self.handle(update)
                except Exception as exc:
                    if isinstance(exc, ApiError) and exc.code in (401, 409):
                        raise
                    kind = "button" if "callback_query" in update else "message"
                    logger.warning("Handling %s failed (%s), action will not be replayed", kind, type(exc).__name__)
            if self.uploads.pending:
                try:
                    await self.uploads.flush()
                except Exception as exc:
                    if isinstance(exc, ApiError) and exc.code in (401, 409):
                        raise
                    logger.warning("Handling album failed (%s), action will not be replayed", type(exc).__name__)


async def main():
    os.umask(0o077)
    settings.private_dir(STATE)
    instance = (STATE / "bot.lock").open("a")
    fcntl.flock(instance, fcntl.LOCK_EX | fcntl.LOCK_NB)
    config = settings.load()
    limits.DISPLAY_TZ = settings.ZoneInfo(config.timezone)
    tg = Telegram(settings.validate_token(settings.private_read(settings.TOKEN)), config.owner_id)
    await tg.check(expected_id=config.bot_id)
    observer = Observer()
    store = Store(config.database, config.max_topics)
    session = totp.Session(store, config.totp_hours) if config.totp_enabled else None
    bot = Bot(tg, observer, store, session)
    quit_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, quit_event.set)
    tasks = []
    try:
        await observer.open()
        if session and session.remaining():
            await session.run(bot.setup)
        else:
            await bot.setup()
        tasks = [asyncio.create_task(job) for job in (
            bot.poll(), bot.command_menu(), bot.periodic(bot.scan, 4), bot.periodic(bot.quota, 60),
            bot.periodic(bot.compactions, 2), bot.periodic(bot.quick.refresh, 3),
            bot.periodic(bot.refresh_names, 60), bot.periodic(bot.inbox.poll, 3),
            bot.periodic(bot.retry_loads, 5), bot.periodic(bot.refresh_tickets, 5), quit_event.wait())]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await observer.close()
        bot.s.db.close()
        instance.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        asyncio.run(main())
    except settings.SetupError as err:
        logger.error("%s", err)
        sys.exit(78)
    except Exception as err:
        code = err.code if isinstance(err, ApiError) else None
        logger.error("Service stopped (%s %s)", type(err).__name__, code or "")
        raise SystemExit(78 if code in (401, 403, 409) else 1) from err

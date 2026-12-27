"""Move a single live keyboard between delivered messages in each topic."""
import asyncio
import http.client
import json
import logging
import secrets

from relay import codex_link
from relay.codex_link import Rejected
from relay.i18n import tr
from relay.storage import fingerprint, public_items
from relay.telegram_api import ApiError

logger = logging.getLogger(__name__)


def signature(rows):
    return fingerprint(json.dumps(rows, ensure_ascii=False))


class ChatControls:
    def __init__(self, bot):
        self.bot = bot
        self.live = {}
        self.stops = {}
        self.retired = set()

    def forget(self, tid):
        self.live.pop(tid, None)
        self.stops.pop(tid, None)
        self.bot.queue.counts.pop(tid, None)
        self.bot.s.put("toolbar:" + tid, None)

    def update(self, active):
        self.live = active
        for tid, binding in active.items():
            self.bot.queue.active(tid, binding[1])
        for tid, (binding, _) in list(self.stops.items()):
            if active.get(tid) != binding:
                self.stops.pop(tid)

    def rows(self, tid, reply=False):
        paused = self.bot.queue.paused(tid)
        count = self.bot.queue.counts.get(tid)
        label = tr("Очередь", "Queue")
        if paused:
            label = "⏸ " + label
        if count is not None:
            label += f" · {count}"
        top = [(label, "queue")]
        bottom = [(tr("Модель", "Model"), "model"), (tr("☰ Ещё", "☰ More"), "controls")]
        if paused and count != 0:
            top.insert(0, (tr("▶ Продолжить", "▶ Resume"), self.bot.resume_key(tid)))
        elif not paused and tid in self.live:
            binding = self.live[tid]
            if self.stops.get(tid, (None,))[0] != binding:
                self.stops[tid] = (binding, secrets.token_hex(8))
            top.insert(0, (tr("⏹ Стоп", "⏹ Stop"), "halt:" + self.stops[tid][1]))
        elif reply:
            top.insert(0, (tr("✎ Ответить", "✎ Reply"), "reply"))
        else:
            top.append((tr("История", "History"), "history"))
        if reply and not any(op == "reply" for _, op in top):
            bottom.insert(0, (tr("Ответить", "Reply"), "reply"))
        return [top, bottom]

    def attach(self, tid, topic, mid, rows, reply=False):
        if type(mid) is not int:
            return
        key = "toolbar:" + tid
        old = self.bot.s.get(key)
        if old and old["topic"] == topic and old["mid"] != mid:
            if old["mid"] > mid:
                # The launch acknowledgement may finish after the first response.
                self.retired.add(mid)
                return
            self.retired.add(old["mid"])
        self.bot.s.put(key, {"topic": topic, "mid": mid, "reply": reply, "layout": signature(rows)})

    def adopt(self, row, turns):
        # Upgrade an existing topic without resending history or taking over
        # a question, form, or mirrored owner message.
        tid, topic = row["tid"], row["topic"]
        if not topic or row["muted"] or self.bot.s.get("toolbar:" + tid) is not None:
            return
        receipts = dict(self.bot.s.db.execute(
            "SELECT event,mid FROM seen WHERE tid=? AND topic=? AND mid IS NOT NULL ORDER BY mid DESC LIMIT 32",
            (tid, topic)))
        if receipts:
            for turn, _ in turns:
                for event, body, item in reversed(list(public_items(turn))):
                    if event in receipts and not item.get("questions"):
                        reply = item.get("phase") == "final_answer" and body.rstrip().endswith("?")
                        self.attach(tid, topic, receipts[event], [], reply)
                        return

    def claim(self, row, source, token):
        tid = row["tid"]
        current = self.bot.s.get("toolbar:" + tid)
        stop = self.stops.get(tid)
        if (not stop or stop[1] != token or not current or current["topic"] != row["topic"]
                or source != current["mid"] or self.bot.queue.paused(tid)):
            return
        return self.stops.pop(tid)[0]

    async def refresh(self):
        if not self.bot.s.get("relay", True):
            return
        rows = [r for r in self.bot.s.recent(bound=True) if not r["muted"] and
                self.bot.s.get("toolbar:" + r["tid"])]
        if rows:
            self.update(await codex_link.active_sessions())
            await asyncio.gather(*(self.count(row["tid"]) for row in rows))
        for row in rows:
            tid = row["tid"]
            key = "toolbar:" + tid
            panel = self.bot.s.get(key)
            if not panel or row["topic"] != panel["topic"]:
                continue
            buttons = self.rows(tid, panel["reply"])
            layout = signature(buttons)
            if layout == panel["layout"]:
                continue
            try:
                await self.bot.tg.set_buttons(panel["mid"], buttons)
            except ApiError as exc:
                if exc.missing_message or exc.missing_topic:
                    if self.bot.s.get(key) == panel:
                        self.bot.s.put(key, {})
                else:
                    logger.warning("Toolbar update failed (%s)", exc.code)
                continue
            if self.bot.s.get(key) == panel:
                self.bot.s.put(key, dict(panel, layout=layout))
        for mid in list(self.retired):
            try:
                await self.bot.tg.clear_buttons(mid)
            except (ApiError, OSError, http.client.HTTPException, ValueError):
                logger.warning("Could not remove previous chat controls")
            self.retired.discard(mid)

    async def count(self, tid):
        try:
            await self.bot.queue.items(tid)
        except (OSError, Rejected, ValueError, KeyError):
            self.bot.queue.counts.pop(tid, None)

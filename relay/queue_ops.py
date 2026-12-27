"""Use the editor's native queue. Only the pause marker is persisted locally."""
import json
import secrets

from relay.codex_link import resume_queue
from relay.queue_editor import editable
from relay.storage import fingerprint


class ChatQueue:
    def __init__(self, bot):
        self.bot = bot
        self.counts = {}

    async def items(self, tid):
        items = await self.bot.codex.queued(tid)
        if not isinstance(items, list) or len({q["id"] for q in items}) != len(items):
            raise ValueError("Invalid queue")
        self.counts[tid] = len(items)
        return items

    def marker(self, tid):
        return self.bot.s.get("pause:" + tid) or {}

    def paused(self, tid):
        return bool(self.marker(tid).get("key"))

    @staticmethod
    def snapshot(items):
        return fingerprint(json.dumps(items, sort_keys=True))[:20]

    def pause(self, tid, turn):
        self.bot.pending_loads.pop(tid, None)
        # Remember a resumed turn as well, so delayed history cannot pause it twice.
        if self.marker(tid).get("turn") != turn:
            self.bot.s.put("pause:" + tid, {"turn": turn, "key": secrets.token_hex(8)})

    def active(self, tid, turn):
        marker = self.marker(tid)
        if marker.get("key") and marker["turn"] != turn:
            self.bot.s.put("pause:" + tid, {"turn": marker["turn"]})

    async def resume(self, tid, key):
        key, _, snapshot = key.partition(":")
        marker = self.marker(tid)
        if not key or marker.get("key") != key:
            return "stale"
        items = await self.items(tid)
        if not items:
            return "empty"
        if self.marker(tid) != marker or snapshot and snapshot != self.snapshot(items):
            return "stale"
        # Rotate before crossing the process boundary. A duplicate tap cannot
        # start another message, including after a lost response or restart.
        pending = dict(marker, key=secrets.token_hex(8))
        self.bot.s.put("pause:" + tid, pending)
        result = await resume_queue(tid, items[0]["id"], self.snapshot(items[:1]))
        if result == "ok" and self.marker(tid) == pending:
            self.bot.s.put("pause:" + tid, {"turn": marker["turn"]})
        return result

    async def change(self, tid, expected, op, submission=None, text=None):
        items = await self.items(tid)
        if not items or items != expected:
            return False
        ids = [item["id"] for item in items]
        editor = self.bot.codex
        if op == "clear":
            # There is no bulk delete. Never include a later arrival.
            for index, item_id in enumerate(ids):
                if index and await self.items(tid) != expected[index:]:
                    return False
                if not await editor.remove_queued(tid, item_id):
                    return False
            self.counts[tid] = 0
            return True
        if submission not in ids:
            return False
        index = ids.index(submission)
        if op == "remove":
            return await editor.remove_queued(tid, submission)
        if op == "edit":
            if (not editable(items[index]) or not isinstance(text, str) or not text.strip()
                    or text.lstrip().startswith("/") or len(text) > 4096):
                return False
            if not await editor.edit_queued(tid, submission, text):
                return False
            for ticket in self.bot.tickets.values():
                if (ticket.tid, ticket.submission) == (tid, submission):
                    ticket.digest = fingerprint(text)
            return True
        if op in ("up", "down"):
            other = index + (-1 if op == "up" else 1)
            if 0 <= other < len(ids):
                ids[index], ids[other] = ids[other], ids[index]
                return await editor.reorder_queued(tid, ids)
        return False

"""Private routing and delivery state. No Telegram drafts or Codex transcripts."""
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path

from relay.attachments import TEXT_PREFIX, text_filename
from relay.formatting import literal
from relay.i18n import tr

PAGE_SIZE = 10

_SECRET = re.compile(
    r"(?ism:-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z))"
    r"|(?i:\b(?:bot)?\d{6,}:[A-Za-z0-9_-]{25,}|\b(?:sk-|ghp_|github_pat_|xox[baprs]-)[\w-]{15,})"
    r"|(?i:\b(?:bearer\s+|[\w-]*(?:passw(?:or)?d|secret|token|api[_-]?key|authorization)"
    r"[\"']?\s*[:=]\s*)[^\n]+)|(?i:[a-z]+://[^/\s:]+:[^/\s@]+@)"
    r"|(?i:\b(?:world|login|character)databaseinfo\s*=.*)")


def safe(text):
    return _SECRET.sub("•••", text).replace("\x00", "")


def name(row, *, fallback=""):
    title = row.get("name")
    title = title.strip() if isinstance(title, str) else ""
    if TEXT_PREFIX in title or "data:image/" in title:
        title = ""
    title = title or fallback or tr("Диалог ", "Chat ") + row["id"][-6:]
    directory = Path(row.get("cwd") or "").name
    return safe(" · ".join(filter(None, (directory, " ".join(title.split())))))[:82]


def fingerprint(text):
    return hashlib.sha256(text.strip().encode()).hexdigest()


def input_digest(parts):
    """Match a multipart submission without retaining files or transport metadata."""
    digest = hashlib.sha256()
    for part in parts:
        if not isinstance(part, dict):
            return None
        if part.get("type") == "image" and part.get("detail") is None:
            data = part.get("url")
            digest.update(b"i")
        elif part.get("type") == "text" and not (part.get("text_elements") or part.get("textElements")):
            data = part.get("text")
            digest.update(b"t")
        else:
            return None
        if not isinstance(data, str):
            return None
        digest.update(hashlib.sha256(data.encode()).digest())
    return digest.hexdigest()


def matches_follow(parts, follow):
    if "input_hash" in follow:
        return input_digest(parts) == follow["input_hash"]
    return any(isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
               and fingerprint(p["text"]) == follow["hash"] for p in parts)


def after_steer(turn, follow):
    # A legacy rollout represents accepted corrections as ordinary user messages.
    if not follow or turn["id"] != follow["turn"]:
        return None
    match = None
    for item in reversed(turn["items"]):
        kind = item.get("type")
        if kind == "agentMessage" and (item.get("questions") or (item.get("text") or "").strip()):
            match = item
        if kind == "steeringUserMessage":
            if item.get("status") != "accepted" and not item.get("steerAcknowledged"):
                continue
        elif kind != "userMessage":
            continue
        parts = item.get("content") or item.get("input") or []
        if matches_follow(parts, follow):
            return match
    return None


_INTERNAL = re.compile(
    r"(?im)^\s*(?:# AGENTS\.md instructions\b|</?(?:environment_context|instructions|"
    r"turn_aborted|skills_instructions|permissions instructions|collaboration_mode|"
    r"subagent_notification|user_instructions|ide_context|app_context)\b)"
    r"|</?send_user_message_question_reply\b")
_PRIVATE_INPUT = re.compile(
    r"(?im)^\s*(?:/unlock\b|/start\s+\S+|[0-9]{6}\s*$)|otpauth://"
    r"|\b(?:пароль|секрет|токен|otp|totp|код входа)\s*[:=]\s*\S+")


def preview_title(text):
    """Keep only a short first line. Check the entire input before truncating it."""
    if not isinstance(text, str):
        return ""
    text = text.replace("\x00", "").strip()
    if (not text or TEXT_PREFIX in text or "data:image/" in text
            or text.startswith(("/", "# Context from my IDE", "<", "```"))
            or _INTERNAL.search(text) or _PRIVATE_INPUT.search(text)
            or _SECRET.search(text) or re.search(r"\b[0-9]{6}\b", text)):
        return ""
    line = " ".join(text.splitlines()[0].split())
    return line if len(line) <= 56 else line[:55].rstrip() + "…"


def user_text(item):
    """Only visible, accepted text. Exclude IDE context, protocol envelopes and attachments."""
    if item.get("type") == "steeringUserMessage":
        if item.get("status") != "accepted" and item.get("steerAcknowledged") is not True:
            return ""
    elif item.get("type") != "userMessage":
        return ""
    parts = item.get("content") or item.get("input") or []
    if not isinstance(parts, list):
        return ""
    plain = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
            continue
        text = part["text"].strip()
        if text.startswith("# Context from my IDE"):
            marker = re.search(r"(?m)^#{1,3} My request for Codex:[ \t]*", text)
            if not marker:
                continue
            text = text[marker.end():].strip()
        if TEXT_PREFIX in text:
            if filename := text_filename(text):
                plain.append("📎 " + filename)
        elif text and not _INTERNAL.search(text):
            plain.append(text)
    text = "\n".join(plain)
    if _PRIVATE_INPUT.search(text):
        return ""
    return safe(text)


def from_relay(item, turn, follow):
    client = item.get("clientId")
    if isinstance(client, str) and client.startswith("relay-"):
        return True
    # Older bridges sent live corrections without client IDs.
    if not client and follow and follow.get("turn") == turn["id"]:
        return matches_follow(item.get("content") or item.get("input") or [], follow)
    return False


def public_items(turn, *, include_user=False):
    """Visible messages, plans and summaries, optionally interleaved with owner text."""
    user_number = 0
    for pos, item in enumerate(turn["items"]):
        kind = item.get("type")
        if include_user and kind in ("userMessage", "steeringUserMessage"):
            text = user_text(item)
            if text:
                # Legacy history can change an accepted steering item into a userMessage.
                key = fingerprint(f"{turn['id']}:user:{user_number}:{text}")
                user_number += 1
                yield key, "**👤 Вы**\n\n" + literal(text), item
            continue
        if kind == "agentMessage":
            text = item.get("text") or ""
            phase = item.get("phase")
            title = {"commentary": "💬 Ход работы", "final_answer": "✅ Ответ",
                     "partial_answer": "✍️ Промежуточный ответ"}.get(phase, "💬 Codex")
            if item.get("questions"):
                title = "❓ Вопрос Codex"
                for question in item["questions"]:
                    text += "\n" + question["title"]
                    text += "".join("\n• " + opt for opt in question.get("options") or [])
        elif kind == "plan":
            title, text = "📋 План", item.get("text") or ""
        elif kind == "reasoning":
            title, text = "💡 Сводка", "\n".join(item.get("summary") or [])
        else:
            continue
        if not text.strip():
            continue
        body = title + "\n\n" + safe(text.strip())
        # Legacy rollouts may renumber item IDs when paging through older turns.
        key = hashlib.sha256(f"{turn['id']}:{pos}:{body}".encode()).hexdigest()
        # Keep the pre-formatting fingerprint stable across UI upgrades.
        yield key, "**" + title + "**" + body[len(title):], item


def visible(turn, *, include_user=False):
    for key, text, _ in public_items(turn, include_user=include_user):
        yield key, text


class Store:
    def __init__(self, path, max_topics=10):
        self.max_topics = max_topics
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS dialogs(
           tid TEXT PRIMARY KEY, title TEXT NOT NULL, updated INTEGER NOT NULL,
           topic INTEGER UNIQUE, muted INTEGER NOT NULL DEFAULT 0, scanned INTEGER
        );
        CREATE TABLE IF NOT EXISTS seen(tid TEXT, event TEXT, PRIMARY KEY(tid,event));
        """)
        if "touched" not in {r[1] for r in self.db.execute("PRAGMA table_info(dialogs)")}:
            self.db.execute("ALTER TABLE dialogs ADD COLUMN touched INTEGER NOT NULL DEFAULT 0")

        columns = {r[1] for r in self.db.execute("PRAGMA table_info(seen)")}
        for column in ("topic", "mid", "sent_at", "quiet"):
            if column not in columns:
                self.db.execute(f"ALTER TABLE seen ADD COLUMN {column} INTEGER")

    def get(self, k, default=None):
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, json.dumps(v)))

    def remember(self, tid, title, updated):
        self.db.execute("""INSERT INTO dialogs(tid,title,updated) VALUES(?,?,?)
            ON CONFLICT(tid) DO UPDATE SET title=excluded.title, updated=excluded.updated
            WHERE excluded.updated>=dialogs.updated AND
                (excluded.title<>dialogs.title OR excluded.updated<>dialogs.updated)""",
                        (tid, title, updated))

    def dialog(self, tid):
        return self.db.execute("SELECT rowid AS idx,* FROM dialogs WHERE tid=?", (tid,)).fetchone()

    def find(self, *, index=None, topic=None):
        return self.db.execute("SELECT * FROM dialogs WHERE rowid=? OR topic=?", (index, topic)).fetchone()

    def touch(self, tid):
        # Codex timestamps have second precision. Keep Telegram actions independent of scans.
        self.db.execute("""UPDATE dialogs SET touched=max(?, (SELECT max(touched)+1 FROM dialogs))
                           WHERE tid=?""", (time.time_ns() // 1000, tid))

    def recent(self, offset=0, *, bound=False):
        query = """SELECT rowid AS idx,*,max(updated*1000000,touched) AS activity FROM dialogs"""
        if bound:
            query += " WHERE topic IS NOT NULL AND topic>1"
        query += " ORDER BY activity DESC,rowid DESC"
        if bound:
            return self.db.execute(query).fetchall()
        return self.db.execute(query + " LIMIT ? OFFSET ?", (PAGE_SIZE + 1, offset)).fetchall()

    def unbind(self, tid, topic):
        self.db.execute("UPDATE dialogs SET topic=NULL WHERE tid=? AND topic=?", (tid, topic))
        for key in ("panel:" + str(topic), "label:" + str(topic)):
            self.db.execute("DELETE FROM kv WHERE k=?", (key,))

    def mark(self, tid, event, receipt=None):
        topic, mid, sent_at, quiet = receipt or (None, None, None, None)
        self.db.execute("""INSERT OR IGNORE INTO seen(tid,event,topic,mid,sent_at,quiet)
                           VALUES(?,?,?,?,?,?)""", (tid, event, topic, mid, sent_at, quiet))

    def seen(self, tid, event):
        return self.db.execute("SELECT 1 FROM seen WHERE tid=? AND event=?", (tid, event)).fetchone()

    def mark_form(self, tid, topic, mid):
        # Keep only message IDs so a reply to an old prompt cannot start a task after restart.
        if type(mid) is int:
            self.mark(tid, f"form:{topic}:{mid}")

    def was_form(self, tid, topic, mid):
        return bool(self.seen(tid, f"form:{topic}:{mid}"))

    def queue_receipts(self):
        return {int(key.split(":")[1]): json.loads(value)
                for key, value in self.db.execute("SELECT k,v FROM kv WHERE k GLOB 'receipt:*'")}

    def forget_receipt(self, mid):
        self.db.execute("DELETE FROM kv WHERE k=?", ("receipt:" + str(mid),))

"""Talk to Codex without taking ownership of VS Code's threads."""
import asyncio
import hashlib
import json
import os
import re
import stat
import uuid
from pathlib import Path

from relay.settings import STATE, SetupError


class Rejected(Exception):
    pass


def message_input(text, attachments=None):
    parts = [{"type": "text", "text": text, "text_elements": []}] if text else []
    return parts + (attachments or [])


async def supports_attachments(binding):
    try:
        return (await request(binding[0], {"op": "list"})).get("canAttachments") is True
    except (OSError, ValueError, AttributeError):
        return False


def executable():
    profile = os.environ.get("CODEX_HOME")
    if profile and Path(profile).resolve() != (Path.home() / ".codex").resolve():
        raise SetupError("This relay requires the default Codex profile in ~/.codex.")
    root = Path.home() / ".vscode-server/extensions"
    files = root.glob("openai.chatgpt-*-linux-x64/bin/linux-x86_64/codex")
    candidates = [p for p in files if p.is_file() and os.access(p, os.X_OK)]
    if not candidates:
        raise SetupError("Install the Codex extension in VS Code on the WSL side first.")
    return max(candidates, key=lambda p: tuple(map(int, re.findall(r"\d+", p.parents[2].name))))


class Observer:
    """No thread/start, resume, turn/start or agent requests from this client."""
    def __init__(self, binary=None):
        self.binary = binary or executable()
        self.pending = {}
        self.index = 0

    async def open(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CODEX_", "TELEGRAM_"))}
        self.proc = await asyncio.create_subprocess_exec(
            self.binary, "-c", "check_for_update_on_startup=false", "app-server", "--stdio",
            cwd=Path.home(), env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=64 * 1024 * 1024)
        self.reader = asyncio.create_task(self._read())
        await self._call("initialize", clientInfo={"name": "telegram_observer", "version": "1.0"},
                         capabilities={"experimentalApi": True})
        self.proc.stdin.write(b'{"method":"initialized"}\n')

    async def close(self):
        if not hasattr(self, "proc"):
            return
        self.proc.stdin.close()
        if self.proc.returncode is None:
            self.proc.terminate()
        try:
            await asyncio.wait_for(self.proc.wait(), 4)
        except TimeoutError:
            self.proc.kill()
            await self.proc.wait()
        await asyncio.gather(self.reader, return_exceptions=True)

    async def _read(self):
        try:
            async for line in self.proc.stdout:
                msg = json.loads(line)
                if "method" in msg:
                    # No tools or approvals are ever serviced by the observer.
                    continue
                reply = self.pending.get(msg.get("id"))
                if reply and not reply.done():
                    if "error" in msg:
                        reply.set_exception(Rejected(msg["error"].get("code")))
                    else:
                        reply.set_result(msg["result"])
        finally:
            for reply in self.pending.values():
                if not reply.done():
                    reply.set_exception(ConnectionError())

    async def _call(self, method, **params):
        if self.reader.done():
            raise ConnectionError()
        self.index += 1
        key = self.index
        reply = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            self.proc.stdin.write(json.dumps({"id": key, "method": method, "params": params}).encode() + b"\n")
            await self.proc.stdin.drain()
            return await asyncio.wait_for(reply, 20)
        finally:
            self.pending.pop(key, None)

    async def threads(self, cursor=None):
        return await self._call("thread/list", limit=24, sortKey="updated_at", cursor=cursor,
                                useStateDbOnly=True, sourceKinds=["vscode"], archived=False)

    async def turns(self, thread, cursor=None):
        return await self._call("thread/turns/list", threadId=thread, limit=3,
                                sortDirection="desc", itemsView="full", cursor=cursor)

    async def quota(self):
        return await self._call("account/rateLimits/read")

    async def model_settings(self, thread):
        data = (await self._call("thread/read", threadId=thread, includeTurns=False))["thread"]
        return data.get("model"), data.get("reasoningEffort")

    async def queued(self, thread):
        # A partial page cannot prove that a submission has left the queue.
        result, cursors = [], set()
        cursor = None
        # Five full image submissions fit below the 64 MiB stdio frame limit.
        for _ in range(200):
            page = await self._call("thread/queue/list", threadId=thread, limit=5, cursor=cursor)
            match page:
                case {"data": list() as items}:
                    cursor = page.get("nextCursor")
                case _:
                    raise ValueError("Invalid queue page")
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                    raise ValueError("Invalid queue item")
                result.append(item)
            if cursor is None:
                return result
            if not isinstance(cursor, str) or not cursor.strip() or cursor in cursors:
                raise ValueError("Invalid queue cursor")
            cursors.add(cursor)
        raise ValueError("Queue exceeds page limit")

    async def remove_queued(self, thread, submission):
        result = await self._call("thread/queue/delete", threadId=thread, queuedSubmissionId=submission)
        return result["deleted"] is True

    async def edit_queued(self, thread, submission, text):
        # Omit metadata to preserve the original editor settings and client ID.
        result = await self._call("thread/queue/update", threadId=thread, queuedSubmissionId=submission,
                                  input=[{"type": "text", "text": text, "text_elements": []}])
        item = result["queuedSubmission"]
        return item["id"] == submission and len(item["input"]) == 1 and item["input"][0]["text"] == text

    async def reorder_queued(self, thread, order):
        return await self._call("thread/queue/reorder", threadId=thread, queuedSubmissionIds=order) == {}

    async def enqueue(self, thread, text, *, attachments=None):
        # The submission goes via stdio, never the process list or shell.
        # A client ID survives queue delivery and is distinct from the submission ID.
        client_id = "relay-" + str(uuid.uuid4())
        result = await self._call("thread/queue/add", threadId=thread,
                                  input=message_input(text, attachments),
                                  clientUserMessageId=client_id)
        return result["queuedSubmission"]["id"]


async def request(path, payload):
    if path.stat().st_uid != os.getuid() or not stat.S_ISSOCK(path.stat().st_mode):
        raise PermissionError()
    async with asyncio.timeout({"list": 1, "new": 23, "resume": 23}.get(payload["op"], 8)):
        reader, writer = await asyncio.open_unix_connection(str(path), limit=1024 * 1024)
        try:
            writer.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
            return json.loads(await reader.readline())
        finally:
            writer.close()


async def _active_windows():
    result = {}
    async def check(path):
        try:
            state = await request(path, {"op": "list"})
            compacting = state.get("compactions")
            for thread, turn in state["active"].items():
                item = compacting.get(thread) if isinstance(compacting, dict) else None
                result[thread] = (path, turn, item) if thread not in result else None
            return True
        except (OSError, KeyError, ValueError, AttributeError):
            return False
    replies = await asyncio.gather(*(check(s) for s in (STATE / "bridge").glob("*.sock")))
    return {k: v for k, v in result.items() if v}, replies


async def editor_status():
    windows, replies = await _active_windows()
    live = {tid: (path, turn) for tid, (path, turn, _) in windows.items()}
    return live, sum(replies), len(replies)


async def active_sessions():
    live, _, _ = await editor_status()
    return live


async def active_compactions(since_ms):
    """Only live, unambiguous compactions started since this relay session opened."""
    events = {}
    windows, _ = await _active_windows()
    for tid, (_, turn, item) in windows.items():
        if (not isinstance(item, dict) or not isinstance(turn, str) or not turn
                or item.get("turnId") != turn or type(item.get("startedAtMs")) is not int
                or item["startedAtMs"] < since_ms or not isinstance(item.get("itemId"), str)
                or not item["itemId"]):
            continue
        # A window change must not repeat the same notice.
        key = json.dumps(["contextCompaction", turn, item["itemId"]]).encode()
        events[tid] = hashlib.sha256(key).hexdigest()
    return events


async def live_action(binding, op, thread, text=None, *, attachments=None):
    if op not in ("steer", "stop"):
        raise ValueError()
    if not binding or (await active_sessions()).get(thread) != binding:
        return "stale"
    path, turn = binding
    msg = {"op": op, "threadId": thread, "turnId": turn}
    if op == "steer":
        msg["text"] = text
        if attachments:
            msg["attachments"] = attachments
    try:
        result = await request(path, msg)
        return "ok" if result.get("ok") is True else result.get("error", "rejected")
    except (OSError, ValueError):
        return "timeout"


async def project_window(thread):
    matches = []
    for path in (STATE / "bridge").glob("*.sock"):
        try:
            if thread in (await request(path, {"op": "list"})).get("known", []):
                matches.append(path)
        except (OSError, ValueError):
            continue
    return matches[0] if len(matches) == 1 else None


async def resume_queue(tid, submission, head_snapshot):
    """Only the project window can start a queued item. Never retry a start RPC."""
    state = await ensure_loaded(tid)
    if state not in ("idle", "resumed"):
        return state
    path = await project_window(tid)
    if not path:
        return "offline"
    try:
        info = await request(path, {"op": "list"})
        if not info.get("canResumeQueue") or info.get("canCheckQueueHead") is not True:
            return "reload"
        if tid not in info["known"] or tid in info["active"]:
            return "stale"
        response = await request(path, {"op": "resume_queue", "threadId": tid,
                                        "submissionId": submission, "headSnapshot": head_snapshot})
        return "ok" if response.get("ok") is True else response.get("error", "rejected")
    except (OSError, ValueError, KeyError, AttributeError):
        return "unconfirmed"


async def project_sources(observer) -> dict[str, tuple[str, Path]]:
    """Map each open project to a recent source chat in one unambiguous editor."""
    async def known(path):
        try:
            ids = (await request(path, {"op": "list"})).get("known")
            return ids if isinstance(ids, list) else []
        except (OSError, ValueError, AttributeError):
            return []

    paths = list((STATE / "bridge").glob("*.sock"))
    owners = {}
    for path, ids in zip(paths, await asyncio.gather(*(known(p) for p in paths))):
        for tid in ids:
            if isinstance(tid, str) and 0 < len(tid) <= 256 and owners.setdefault(tid, path) != path:
                owners[tid] = None
    if not owners:
        return {}

    async def metadata(tid):
        try:
            async with asyncio.timeout(2):
                result = await observer._call("thread/read", threadId=tid, includeTurns=False)
            thread = result.get("thread")
            if isinstance(thread, dict) and thread.get("id") == tid:
                return thread
        except (Rejected, OSError, ValueError, AttributeError):
            pass

    # The first page is ordered by activity. An older open chat can be off that page.
    recent = (await observer.threads())["data"]
    indexed = {r["id"] for r in recent if isinstance(r, dict) and isinstance(r.get("id"), str)}
    missing = [tid for tid in reversed(owners) if tid not in indexed][:8]
    older = await asyncio.gather(*(metadata(tid) for tid in missing))
    sources = {}
    for thread in [*recent, *older]:
        if not isinstance(thread, dict):
            continue
        tid, cwd, path = thread.get("id"), thread.get("cwd"), thread.get("path")
        # thread/read can still resolve an archived chat without an archived flag.
        if (not isinstance(tid, str) or tid not in owners or thread.get("source") != "vscode"
                or thread.get("parentThreadId") or thread.get("archived")
                or isinstance(path, str) and "archived_sessions" in Path(path).parts
                or thread.get("ephemeral") is not False or thread.get("canAcceptDirectInput") is False
                or not isinstance(cwd, str) or not os.path.isabs(cwd) or "\0" in cwd
                or os.path.normpath(cwd) != cwd):
            continue
        window = owners[tid]
        if cwd not in sources:
            sources[cwd] = (tid, window)
        elif sources[cwd][1] != window:
            sources[cwd] = (tid, None)
    return {cwd: source for cwd, source in sources.items() if source[1] is not None}


async def ensure_loaded(tid):
    """Use only the editor for resume. Never replay a queue submission or start a second turn."""
    failures = set()

    async def locate(path):
        try:
            state = await request(path, {"op": "list"})
            if tid in state["active"]:
                return path, "active", True
            result = await request(path, {"op": "locate", "threadId": tid})
            if result.get("ok") is True and result.get("status") in ("idle", "active", "notLoaded"):
                return path, result["status"], tid in state["known"]
            error = result.get("error")
            if error == "project" and not state.get("known"):
                failures.add("cold")
            elif error in ("project", "busy", "stale"):
                failures.add(error)
            else:
                failures.add("rejected")
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            failures.add("offline")
        return None

    paths = (STATE / "bridge").glob("*.sock")
    matches = [r for r in await asyncio.gather(*(locate(p) for p in paths)) if r]
    loaded = [r for r in matches if r[1] != "notLoaded"]
    candidates = loaded or [r for r in matches if r[2]] or matches
    if not candidates:
        # Keep lookup failures distinct from timeouts after a resume was sent.
        return next((e for e in ("cold", "project", "busy", "stale", "rejected") if e in failures), "offline")
    if len(candidates) != 1:
        return "ambiguous"
    path, status, _ = candidates[0]
    if status != "notLoaded":
        return status
    try:
        result = await request(path, {"op": "resume", "threadId": tid})
        if result.get("ok") is True and result.get("status") in ("active", "idle", "resumed"):
            return result["status"]
    except (OSError, ValueError, AttributeError):
        pass
    return "unconfirmed"

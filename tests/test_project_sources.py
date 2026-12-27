"""Project selection using only synthetic editor windows and thread metadata."""
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from relay import codex_link


def thread(tid, cwd, **extra):
    return {"id": tid, "cwd": cwd, "source": "vscode", "ephemeral": False, **extra}


class ProjectSources(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.a, self.b = Path("a.sock"), Path("b.sock")
        self.windows = {self.a: [], self.b: []}
        state = self.enterContext(patch("relay.codex_link.STATE"))
        (state / "bridge").glob.return_value = [self.a, self.b]
        self.observer = AsyncMock()
        self.observer.threads.return_value = {"data": []}

        async def rpc(path, packet):
            self.assertEqual(packet, {"op": "list"})
            if self.windows[path] is None:
                raise TimeoutError()
            return {"known": self.windows[path]}

        self.enterContext(patch("relay.codex_link.request", side_effect=rpc))

    async def test_recent_unique_source_per_full_project_path(self):
        self.windows[self.a] = ["old", "new", "other"]
        self.windows[self.b] = ["third"]
        self.observer.threads.return_value = {"data": [
            thread("closed", "/src/closed"), thread("new", "/src/app"),
            thread("third", "/home/app"), thread("old", "/src/app"),
            thread("other", "/src/lib", canAcceptDirectInput=None)]}
        sources = await codex_link.project_sources(self.observer)
        self.assertEqual(list(sources.items()), [
            ("/src/app", ("new", self.a)), ("/home/app", ("third", self.b)),
            ("/src/lib", ("other", self.a))])
        self.observer.threads.assert_awaited_once_with()
        self.observer._call.assert_not_awaited()

    async def test_conflicting_chat_or_project_windows_are_excluded(self):
        self.windows[self.a] = ["both", "left", "another", "valid"]
        self.windows[self.b] = ["both", "right"]
        self.observer.threads.return_value = {"data": [
            thread("both", "/shared"), thread("left", "/src"), thread("right", "/src"),
            thread("another", "/src"), thread("valid", "/other")]}
        self.assertEqual(await codex_link.project_sources(self.observer), {"/other": ("valid", self.a)})

    async def test_only_eligible_top_level_chats(self):
        rows = [thread("child", "/src", parentThreadId="parent"),
                thread("cli", "/src", source="cli"), thread("old", "/src", archived=True),
                thread("temp", "/src", ephemeral=True), thread("view", "/src", canAcceptDirectInput=False),
                thread("relative", "src"), thread("bad", "/src/../other"), thread("null", "/src\0")]
        self.windows[self.a] = [row["id"] for row in rows]
        self.observer.threads.return_value = {"data": rows}
        self.assertEqual(await codex_link.project_sources(self.observer), {})
        self.observer._call.assert_not_awaited()

    async def test_older_open_chat_uses_bounded_metadata_only(self):
        self.windows[self.a] = [str(n) for n in range(50)] + ["old", "bad", "gone", "archived"]
        self.windows[self.b] = None

        async def read(method, **params):
            tid = params["threadId"]
            self.assertEqual((method, params), ("thread/read", {"threadId": tid, "includeTurns": False}))
            if tid == "old":
                return {"thread": thread(tid, "/app")}
            if tid == "bad":
                return {"thread": thread("old", "/wrong")}
            if tid == "archived":
                return {"thread": thread(tid, "/gone", path="/mock/archived_sessions/test.jsonl")}
            raise codex_link.Rejected()

        self.observer._call.side_effect = read
        self.assertEqual(await codex_link.project_sources(self.observer), {"/app": ("old", self.a)})
        self.assertLessEqual(self.observer._call.await_count, 8)

    async def test_no_open_chats_skips_observer(self):
        self.windows[self.b] = None
        self.assertEqual(await codex_link.project_sources(self.observer), {})
        self.observer.threads.assert_not_awaited()
        self.observer._call.assert_not_awaited()

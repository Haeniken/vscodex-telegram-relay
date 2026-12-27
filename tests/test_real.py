"""Opt-in integration test using two bundled app servers and disposable local state."""
import asyncio
import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from relay.codex_link import Observer, executable, request
from tests import ROOT


class RecordingEditor(Observer):
    """Capture notifications on the editor side of the stdio bridge."""
    async def _read(self):
        self.notifications = []
        stream = self.proc.stdout
        read = stream.readline

        async def record():
            line = await read()
            if line:
                msg = json.loads(line)
                if "method" in msg:
                    self.notifications.append(msg)
            return line

        with patch.object(stream, "readline", record):
            await super()._read()

    def events(self, tid, method):
        return [msg["params"] for msg in self.notifications
                if msg["method"] == method and msg["params"].get("threadId") == tid]


@unittest.skipUnless(os.getenv("RUN_LOCAL_MOCK") == "1", "requires bundled Codex and localhost")
class RealQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        binary = executable()
        home = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        cli = home / ".vscode-server/extensions/openai.chatgpt-test-linux-x64/bin/linux-x86_64/codex"
        cli.parent.mkdir(parents=True)
        cli.symlink_to(binary)
        profile = home / ".codex"
        profile.mkdir()
        waiting = asyncio.Event()
        release = asyncio.Event()
        requests = []
        self.streaming = False

        async def mock(reader, writer):
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                headers = dict(line.lower().split(b": ", 1) for line in head.split(b"\r\n")[1:] if line)
                body = await reader.readexactly(int(headers.get(b"content-length", 0)))
                if not head.startswith(b"POST /v1/responses "):
                    writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                    await writer.drain()
                    return
                requests.append(body)
                waiting.set()
                if self.streaming:
                    await self.mock_stream(writer, len(requests))
                    return
                await release.wait()
                sse = (b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_mock"}}\n\n'
                       b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_mock","output":[]}}\n\n')
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n" + sse)
                await writer.drain()
            finally:
                writer.close()

        server = await asyncio.start_server(mock, "127.0.0.1", 0)
        await self.enterAsyncContext(server)
        self.addCleanup(release.set)
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
        self.enterContext(patch.dict(os.environ, {
            "PATH": "/usr/bin:/bin", "HOME": str(home), "CODEX_HOME": str(profile),
            "TMPDIR": str(home), "OPENAI_BASE_URL": url, "NO_PROXY": "127.0.0.1",
            "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
        }, clear=True))
        (profile / "config.toml").write_text(f"""
model_provider = "mock"
model = "gpt-5.4"
check_for_update_on_startup = false
sandbox_mode = "read-only"
approval_policy = "never"
[analytics]
enabled = false
[feedback]
enabled = false
[model_providers.mock]
name = "mock"
base_url = "{url}"
wire_api = "responses"
requires_openai_auth = false
""")
        owner, observer = RecordingEditor(ROOT / "deploy" / "vscode-bridge"), Observer(binary)
        for client in (owner, observer):
            await client.open()
            self.addAsyncCleanup(client.close)
        self.sock = home / ".local/state/vscodex-telegram-relay/bridge" / f"{owner.proc.pid}.sock"
        started = await owner._call("thread/start", cwd=str(home), modelProvider="mock",
                                    sandbox="read-only", approvalPolicy="on-request")
        self.thread = started["thread"]["id"]
        self.started = started
        self.owner, self.observer = owner, observer
        self.waiting, self.release, self.requests = waiting, release, requests

    async def mock_stream(self, writer, n):
        def emit(kind, **fields):
            data = json.dumps(dict(type=kind, **fields))
            writer.write(f"event: {kind}\ndata: {data}\n\n".encode())

        item = {"type": "message", "role": "assistant", "id": f"msg{n}", "phase": "final_answer", "content": []}
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
        emit("response.created", response={"id": f"resp{n}"})
        emit("response.output_item.added", output_index=0, item=item)
        emit("response.output_text.delta", item_id=item["id"], output_index=0, content_index=0, delta=f"before_{n} ")
        await writer.drain()
        await self.release.wait()
        try:
            emit("response.output_text.delta", item_id=item["id"], output_index=0, content_index=0, delta=f"after_{n}.")
            item["content"] = [{"type": "output_text", "text": f"before_{n} after_{n}."}]
            emit("response.output_item.done", output_index=0, item=item)
            emit("response.completed", response={"id": f"resp{n}", "output": [item]})
            await writer.drain()
        except ConnectionError:
            # A correction can replace the in-flight provider request.
            pass

    async def wait_for_editor(self, tid, method, count):
        async with asyncio.timeout(20):
            while len(events := self.owner.events(tid, method)) < count:
                await asyncio.sleep(.025)
        return events

    async def check_editor_messages(self, tid, texts, relay_start=1):
        live = [p for p in self.owner.events(tid, "item/completed") if p["item"]["type"] == "userMessage"]
        self.assertEqual([p["item"]["content"][0]["text"] for p in live], texts)
        async with asyncio.timeout(5):
            while True:
                page = await self.observer.turns(tid)
                saved = [(t["id"], item) for t in reversed(page["data"]) for item in t["items"]
                         if item["type"] == "userMessage"]
                if len(saved) >= len(texts):
                    break
                await asyncio.sleep(.05)
        self.assertEqual([(t, i["id"], i["clientId"]) for t, i in saved],
                         [(p["turnId"], p["item"]["id"], p["item"]["clientId"]) for p in live])
        for _, item in saved[relay_start:]:
            self.assertRegex(item["clientId"], r"^relay-[0-9a-f-]{36}$")
        return live

    async def test_real_queue(self):
        self.streaming = True
        owner, observer, thread = self.owner, self.observer, self.thread
        release, requests = self.release, self.requests
        await owner._call("turn/start", threadId=thread, input=[{"type": "text", "text": "first_mock"}])
        await self.wait_for_editor(thread, "item/agentMessage/delta", 1)
        submitted = await observer.enqueue(thread, "second_mock")
        queued, = await owner.queued(thread)
        self.assertEqual(submitted, queued["id"])
        self.assertEqual(len(requests), 1)
        release.set()
        await self.wait_for_editor(thread, "turn/completed", 2)
        self.assertIn(b"second_mock", requests[1])
        # No thread/read, resume, or other editor RPC to force a refresh.
        self.assertTrue(await observer.enqueue(thread, "idle_mock"))
        done = await self.wait_for_editor(thread, "turn/completed", 3)
        self.assertIn(b"idle_mock", requests[2])
        self.assertEqual(await owner.queued(thread), [])
        live = await self.check_editor_messages(thread, ["first_mock", "second_mock", "idle_mock"])
        self.assertEqual(live[1]["item"]["clientId"], queued["clientUserMessageId"])
        self.assertEqual([p["turnId"] for p in live], [p["turn"]["id"] for p in done])
        self.assertEqual([p["turn"]["status"] for p in done], ["completed"] * 3)
        deltas = owner.events(thread, "item/agentMessage/delta")
        for n, event in enumerate(live, start=1):
            text = "".join(p["delta"] for p in deltas if p["turnId"] == event["turnId"])
            self.assertEqual(text, f"before_{n} after_{n}.")

    async def mock_files(self):
        from relay.attachments import download

        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        tg = AsyncMock()
        tg.download_file.side_effect = [base64.b64decode(png), b"# attachment_mock"]
        parts = await download(tg, [{"document": {"file_id": "png", "file_name": "tiny.png"}},
                                    {"document": {"file_id": "md", "file_name": "notes.md"}}])
        self.assertEqual(parts[0], {"type": "image", "url": "data:image/png;base64," + png})
        self.assertIn("notes.md", parts[1]["text"])
        self.assertIn("# attachment_mock", parts[1]["text"])
        return parts

    def check_file_delivery(self, body, content, expected):
        # The server may add a model-specific image detail level or a null default.
        self.assertEqual([{k: v for k, v in p.items() if k != "detail"} for p in content], expected)
        messages = [i["content"] for i in json.loads(body)["input"] if i.get("role") == "user"]
        self.assertEqual([(p["type"], p.get("image_url", p.get("text"))) for p in messages[-1]],
                         [("input_image", p["url"]) if p["type"] == "image" else ("input_text", p["text"])
                          for p in expected])

    async def test_attachments_on_queue_and_steer(self):
        self.streaming = True
        tid = self.thread
        extras = await self.mock_files()
        await self.owner._call("turn/start", threadId=tid, input=[{"type": "text", "text": "first_mock"}])
        first = (await self.wait_for_editor(tid, "item/agentMessage/delta", 1))[0]
        submitted = await self.observer.enqueue(tid, "queue_caption", attachments=extras)
        queued, = await self.owner.queued(tid)
        self.assertEqual(queued["id"], submitted)
        result = await request(self.sock, {"op": "steer", "threadId": tid, "turnId": first["turnId"],
                                               "text": "steer_caption", "attachments": extras})
        self.assertEqual(result, {"ok": True})
        self.release.set()
        await self.wait_for_editor(tid, "turn/completed", 2)
        live = await self.check_editor_messages(tid, ["first_mock", "steer_caption", "queue_caption"])
        self.assertEqual(live[1]["turnId"], first["turnId"])
        self.assertNotEqual(live[2]["turnId"], first["turnId"])
        self.assertEqual(live[2]["item"]["content"], queued["input"])
        for body, event, caption in zip(self.requests[-2:], live[1:], ("steer_caption", "queue_caption"), strict=True):
            expected = [{"type": "text", "text": caption, "text_elements": []}, *extras]
            self.check_file_delivery(body, event["item"]["content"], expected)

    async def test_new_dialog_with_image_only(self):
        image, _ = await self.mock_files()
        catalog = await request(self.sock, {"op": "models", "threadId": self.thread})
        default = next(m for m in catalog["models"] if m["isDefault"])
        new = await request(self.sock, {"op": "new", "threadId": self.thread, "text": "", "attachments": [image],
                                            "model": default["model"], "effort": default["defaultEffort"]})
        self.assertIs(new.get("ok"), True, new)
        tid = new["threadId"]
        self.release.set()
        await self.wait_for_editor(tid, "turn/completed", 1)
        live, = [p["item"] for p in self.owner.events(tid, "item/completed") if p["item"]["type"] == "userMessage"]
        self.check_file_delivery(self.requests[0], live["content"], [image])
        async with asyncio.timeout(5):
            while not (saved := [i for t in (await self.observer.turns(tid))["data"] for i in t["items"]
                                 if i["type"] == "userMessage"]):
                await asyncio.sleep(.05)
        self.assertEqual([i["content"] for i in saved], [live["content"]])

    async def test_telegram_album_starts_chat_then_text_file_steers_it(self):
        import bot
        from relay import i18n
        from relay.storage import Store
        from tests.test_attachments import PNG

        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.enterContext(patch("relay.codex_link.STATE", self.sock.parent.parent))
        # A project needs a saved conversation to appear in the picker.
        self.release.set()
        await self.owner._call("turn/start", threadId=self.thread, input=[{"type": "text", "text": "seed"}])
        await self.wait_for_editor(self.thread, "turn/completed", 1)
        self.release.clear()
        self.requests.clear()
        self.streaming = True
        tg = AsyncMock(owner=42, bot_id=2, username="ExampleBot")
        tg.send.return_value, tg.panel.return_value = 102, 101
        tg.download_file.side_effect = [PNG, b"# sample content", b"text only"]
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        client = bot.Bot(tg, self.observer, store)
        client.home = 7
        msg = {"message_thread_id": 88, "from": {"id": 42}, "chat": {"type": "private", "id": 42},
               "date": bot.now()}
        for i, filename in enumerate(("shot.png", "read.md")):
            doc = {"file_name": filename, "file_id": f"id{i}"}
            await client.handle({"message": dict(msg, message_id=90 + i, document=doc,
                                                  caption="" if i else "check", media_group_id="1")})
        await client.uploads.flush(before=(88, None))
        tg.download_file.assert_not_awaited()

        async def tap(key, mid):
            panel = {**msg, "message_id": mid, "from": {"id": 2}}
            await client.handle({"callback_query": {"id": "q", "from": {"id": 42}, "data": key, "message": panel}})

        run, = [key for row in tg.panel.await_args.args[2] for _, key in row if ":run:" in key]
        await tap(run, 101)
        tid = store.find(topic=88)["tid"]
        self.assertNotEqual(tid, self.thread)
        await self.wait_for_editor(tid, "item/agentMessage/delta", 1)
        doc = {"file_name": "extra.txt", "file_id": "id2"}
        await client.handle({"message": dict(msg, message_id=92, document=doc)})
        queued, = await self.owner.queued(tid)
        self.assertIn("extra.txt", queued["input"][0]["text"])
        promote, = [key for row in tg.send.await_args.args[2] for _, key in row if key.startswith("promote:")]
        await tap(promote, 102)
        self.assertEqual(await self.owner.queued(tid), [])
        self.release.set()
        await self.wait_for_editor(tid, "turn/completed", 1)
        messages = [i["content"] for i in json.loads(self.requests[0])["input"] if i.get("role") == "user"]
        self.assertEqual([p["type"] for p in messages[-1]], ["input_text", "input_image", "input_text"])
        self.assertIn(b"# sample content", self.requests[0])
        self.assertIn(b"text only", self.requests[-1])
        self.assertEqual(tg.download_file.await_count, 3)
        for value in ("# sample content", "text only", "data:image/"):
            self.assertNotIn(value, "".join(store.db.iterdump()))

    async def test_stopped_queue_can_be_edited_and_explicitly_resumed(self):
        import bot
        from relay import i18n
        from relay.storage import Store

        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.enterContext(patch("relay.codex_link.STATE", self.sock.parent.parent))
        self.streaming = True
        tid = self.thread
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        store.remember(tid, "Project", bot.now())
        store.db.execute("UPDATE dialogs SET topic=14")
        tg = AsyncMock(owner=123, bot_id=42)
        tg.send.return_value = 81
        client = bot.Bot(tg, self.observer, store)
        row = store.dialog(tid)
        self.assertIs((await request(self.sock, {"op": "list"}))["canResumeQueue"], True)
        await self.owner._call("turn/start", threadId=tid, input=[{"type": "text", "text": "initial"}])
        first, = await self.wait_for_editor(tid, "item/agentMessage/delta", 1)
        a = await self.observer.enqueue(tid, "queued_a")
        b = await self.observer.enqueue(tid, "queued_b")
        original = await client.queue.items(tid)
        resume = {"op": "resume_queue", "threadId": tid, "submissionId": a,
                  "headSnapshot": client.queue.snapshot(original[:1])}
        self.assertEqual((await request(self.sock, resume))["error"], "stale")
        await client.post(tid, "Progress", dialog=True, toolbar=True)
        await client.quick.refresh()
        buttons = tg.set_buttons.await_args.args[1]
        self.assertIn("Очередь · 2", str(buttons))
        stop = buttons[0][0][1]
        self.assertTrue(stop.startswith("halt:"))
        self.assertIn("паузе", await client.quick_action(row, stop, 81))
        stopped, = await self.wait_for_editor(tid, "turn/completed", 1)
        self.assertEqual(stopped["turn"]["status"], "interrupted")
        self.assertEqual(client.queue.marker(tid)["turn"], first["turnId"])
        client = bot.Bot(tg, self.observer, store)
        await client.quick.refresh()
        self.assertTrue(client.queue.paused(tid))
        self.assertTrue(await client.queue.change(tid, await client.queue.items(tid), "edit", b, "edited_b"))
        self.assertTrue(await client.queue.change(tid, await client.queue.items(tid), "up", b))
        self.assertEqual((await request(self.sock, resume))["error"], "stale")
        self.assertEqual([q["id"] for q in await self.owner.queued(tid)], [b, a])
        self.assertEqual(len(self.requests), 1)
        resume["submissionId"] = b
        resume["headSnapshot"] = client.queue.snapshot(original[1:2])
        self.assertEqual((await request(self.sock, resume))["error"], "stale")
        self.assertEqual(len(self.requests), 1)
        resume["headSnapshot"] = client.queue.snapshot((await client.queue.items(tid))[:1])
        action = tg.set_buttons.await_args.args[1][0][0][1]
        self.assertTrue(action.startswith("resume_queue:"))
        self.assertIn("запущена", await client.quick_action(row, action, 81))
        self.assertFalse(client.queue.paused(tid))
        self.assertIn("устарела", await client.quick_action(row, action, 81))
        await self.wait_for_editor(tid, "item/agentMessage/delta", 2)
        self.assertEqual((await request(self.sock, resume))["error"], "stale")
        self.release.set()
        done = await self.wait_for_editor(tid, "turn/completed", 3)
        self.assertEqual([p["turn"]["status"] for p in done], ["interrupted", "completed", "completed"])
        self.assertEqual((await request(self.sock, resume))["error"], "stale")
        self.assertEqual(await self.owner.queued(tid), [])
        self.assertEqual(len(self.requests), 3)
        await self.check_editor_messages(tid, ["initial", "edited_b", "queued_a"])

    async def test_stop_with_empty_queue_then_clear_add_and_restart_editor(self):
        import bot
        from relay import i18n
        from relay.storage import Store

        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.enterContext(patch("relay.codex_link.STATE", self.sock.parent.parent))
        tid = self.thread
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        store.remember(tid, "Project", bot.now())
        store.db.execute("UPDATE dialogs SET topic=14")
        tg = AsyncMock(owner=123, bot_id=42)
        tg.send.return_value = 40
        client = bot.Bot(tg, self.observer, store)
        self.streaming = True
        await self.owner._call("turn/start", threadId=tid, input=[{"type": "text", "text": "before_stop"}])
        first, = await self.wait_for_editor(tid, "item/agentMessage/delta", 1)
        self.assertEqual(await client.send_live(14, tid, "stop", (self.sock, first["turnId"]), "", None), "ok")
        await self.wait_for_editor(tid, "turn/completed", 1)
        self.assertTrue(client.queue.paused(tid))
        await client.queue_text(14, tid, None, "to_clear", 39)
        self.assertIn("паузе", tg.send.await_args.args[1])
        self.assertTrue(await client.queue.change(tid, await client.queue.items(tid), "clear"))
        self.assertEqual(await self.owner.queued(tid), [])
        await self.owner.close()
        self.owner = RecordingEditor(self.owner.binary)
        await self.owner.open()
        self.addAsyncCleanup(self.owner.close)
        await self.owner._call("thread/resume", threadId=tid)
        client = bot.Bot(tg, self.observer, store)
        await client.compose(store.dialog(tid), {"text": "first_after_stop", "date": bot.now(), "message_id": 41})
        await asyncio.sleep(10)
        self.assertEqual(len(self.requests), 1)
        queued, = await self.owner.queued(tid)
        self.assertEqual(queued["input"][0]["text"], "first_after_stop")
        action = tg.send.await_args.args[2][0][0][1]
        self.assertIn("запущена", await client.quick_action(store.dialog(tid), action, 40))
        self.release.set()
        await self.wait_for_editor(tid, "turn/completed", 1)
        self.assertEqual(len(self.requests), 2)
        self.assertIn(b"first_after_stop", self.requests[1])
        self.assertNotIn(b"to_clear", self.requests[1])

    async def test_steer_on_open_stream(self):
        self.streaming = True
        tid = self.thread
        await self.owner._call("turn/start", threadId=tid, input=[{"type": "text", "text": "first_mock"}])
        first = (await self.wait_for_editor(tid, "item/agentMessage/delta", 1))[0]
        result = await request(self.sock, {"op": "steer", "threadId": tid, "turnId": first["turnId"], "text": "steer_mock"})
        self.assertEqual(result, {"ok": True})
        self.release.set()
        completed, = await self.wait_for_editor(tid, "turn/completed", 1)
        self.assertEqual(completed["turn"]["status"], "completed")
        self.assertEqual(len(self.owner.events(tid, "turn/started")), 1)
        live = await self.check_editor_messages(tid, ["first_mock", "steer_mock"])
        self.assertEqual([p["turnId"] for p in live], [first["turnId"]] * 2)
        self.assertIn(b"steer_mock", self.requests[-1])
        deltas = self.owner.events(tid, "item/agentMessage/delta")
        self.assertEqual(deltas[-1]["turnId"], first["turnId"])
        self.assertIn(f"after_{len(self.requests)}.", "".join(p["delta"] for p in deltas))

    async def test_direct_queue_cancel_and_steer_on_open_stream(self):
        import bot
        from relay import i18n
        from relay.storage import Store

        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.enterContext(patch("relay.codex_link.STATE", self.sock.parent.parent))
        self.streaming = True
        tid = self.thread
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        store.remember(tid, "Project", bot.now())
        store.db.execute("UPDATE dialogs SET topic=14")
        tg = AsyncMock()
        tg.owner, tg.bot_id = 123, 42
        client = bot.Bot(tg, self.observer, store)

        def message(mid, sender):
            return {"date": bot.now(), "message_thread_id": 14, "message_id": mid,
                    "chat": {"type": "private", "id": tg.owner}, "from": {"id": sender}}

        async def submit(mid, text):
            tg.send.reset_mock()
            tg.send.return_value = tg.panel.return_value = mid + 1
            await client.handle({"message": dict(message(mid, tg.owner), text=text)})
            queued, = await self.owner.queued(tid)
            self.assertEqual(queued["input"][0]["text"], text)
            tg.send.assert_awaited_once()
            actions = {key.partition(":")[0]: key for row in tg.send.await_args.args[2] for _, key in row}

            async def tap(op):
                query = {"id": str(tg.call.await_count), "data": actions[op],
                         "from": {"id": tg.owner}, "message": message(mid + 1, tg.bot_id)}
                await client.handle({"callback_query": query})
            return tap

        await self.owner._call("turn/start", threadId=tid, input=[{"type": "text", "text": "first_mock"}])
        first = (await self.wait_for_editor(tid, "item/agentMessage/delta", 1))[0]
        old = await submit(80, "withdraw_mock")
        await old("withdraw")
        self.assertEqual(await self.owner.queued(tid), [])
        current = await submit(82, "steer_mock")
        await old("withdraw")
        await old("promote")
        queued, = await self.owner.queued(tid)
        self.assertEqual(queued["input"][0]["text"], "steer_mock")
        await current("promote")
        await current("promote")
        self.assertEqual(await self.owner.queued(tid), [])
        self.release.set()
        await self.wait_for_editor(tid, "turn/completed", 1)
        live = await self.check_editor_messages(tid, ["first_mock", "steer_mock"])
        self.assertEqual([p["turnId"] for p in live], [first["turnId"]] * 2)
        self.assertEqual(len(self.owner.events(tid, "turn/started")), 1)
        self.assertEqual(await self.observer.queued(tid), [])
        self.assertIn(b"steer_mock", self.requests[-1])
        self.assertNotIn(b"withdraw_mock", b"".join(self.requests))

    async def test_editor_messages_during_stream_without_telegram_echo(self):
        import bot
        from relay import i18n
        from relay.storage import Store

        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.streaming = True
        tid = self.thread
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        store.remember(tid, "Project", bot.now())
        store.db.execute("UPDATE dialogs SET topic=14")
        store.put("my_messages", time.time_ns() // 1_000_000)
        tg = AsyncMock()
        tg.send.return_value = 81
        client = bot.Bot(tg, self.observer, store)
        row = store.dialog(tid)

        def copies():
            return [c.args for c in tg.send.await_args_list if "👤" in c.args[1]]

        async def expect_live(text, count):
            async with asyncio.timeout(5):
                while len(copies()) < count:
                    await client.observe(row, False, client.started)
                    await asyncio.sleep(.025)
            self.assertFalse(self.owner.events(tid, "turn/completed"))
            self.assertIn(tid, (await request(self.sock, {"op":"list"}))["active"])
            topic, body, buttons, quiet = copies()[-1]
            self.assertEqual((topic, buttons, quiet), (14, None, True))
            self.assertIn(text, body)

        await self.owner._call("turn/start", threadId=tid, input=[{"type": "text", "text": "editor_first"}])
        first = (await self.wait_for_editor(tid, "item/agentMessage/delta", 1))[0]
        await expect_live("editor_first", 1)
        await self.owner._call("turn/steer", threadId=tid, expectedTurnId=first["turnId"],
                               clientUserMessageId="editor-correction", input=[{"type": "text", "text": "editor_edit"}])
        await expect_live("editor_edit", 2)

        result = await request(self.sock, {"op": "steer", "threadId": tid, "turnId": first["turnId"], "text": "from_telegram"})
        self.assertEqual(result, {"ok": True})
        await self.observer.enqueue(tid, "queued_telegram")
        self.release.set()
        await self.wait_for_editor(tid, "turn/completed", 2)
        await self.check_editor_messages(tid, ["editor_first", "editor_edit", "from_telegram", "queued_telegram"],
                                         relay_start=2)
        for _ in range(2):
            await client.observe(row, False, client.started)
        self.assertEqual(len(copies()), 2)
        self.assertNotIn("from_telegram", str(tg.send.await_args_list))
        self.assertNotIn("queued_telegram", str(tg.send.await_args_list))

    async def test_unloaded_queue(self):
        await self.unloaded_queue(cold=False)

    async def test_unloaded_queue_after_reload(self):
        await self.unloaded_queue(cold=True)

    async def unloaded_queue(self, cold):
        # A previous window finished work. A different window knows only the project.
        import bot
        from relay.storage import Store

        owner, observer, tid = self.owner, self.observer, self.thread
        await owner._call("turn/start", threadId=tid, input=[{"type":"text","text":"prev_mock"}],
                          model="gpt-5.4", effort="high")
        await asyncio.wait_for(self.waiting.wait(), 10)
        self.release.set()
        async with asyncio.timeout(10):
            while (await owner._call("thread/read", threadId=tid))["thread"]["status"]["type"] != "idle":
                await asyncio.sleep(.1)
        await owner.close()
        editor = Observer(owner.binary)
        await editor.open()
        self.addAsyncCleanup(editor.close)
        sock = self.sock.with_name(str(editor.proc.pid) + ".sock")
        self.enterContext(patch("relay.codex_link.STATE", sock.parent.parent))
        self.assertEqual(await request(sock, {"op":"locate","threadId":tid}),
                         {"ok":False,"error":"project"})

        async def open_project():
            await editor._call("thread/start", cwd=str(Path.home()), modelProvider="mock",
                               sandbox="read-only", approvalPolicy="on-request")
            self.assertNotIn(tid, (await request(sock, {"op":"list"}))["known"])
            self.assertEqual(await request(sock, {"op":"locate","threadId":tid}),
                             {"ok":True,"status":"notLoaded"})

        if not cold:
            await open_project()
        self.assertEqual(len(self.requests), 1)
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        store.remember(tid, "Project", bot.now())
        store.db.execute("UPDATE dialogs SET topic=14")
        client = bot.Bot(AsyncMock(), observer, store)
        key = client.draft(14, tid, "write", None, "after_resume_mock")
        result = await client.apply(14, tid, "enqueue", key)
        if cold:
            self.assertIn("10 минут", result)
            self.assertIn(tid, client.pending_loads)
            await client.apply(14, tid, "enqueue", key)
            await client.retry_loads()
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(len(await observer.queued(tid)), 1)
        else:
            self.assertIn("Диалог загружен", result)
            await client.apply(14, tid, "enqueue", key)
        if cold:
            await open_project()
        await client.retry_loads()
        await client.retry_loads()
        self.assertFalse(client.pending_loads)
        async with asyncio.timeout(20):
            while len(self.requests) == 1 or (await editor._call(
                    "thread/read", threadId=tid))["thread"]["status"]["type"] != "idle":
                await asyncio.sleep(.1)
        self.assertEqual(await observer.queued(tid), [])
        self.assertIn(tid, (await request(sock, {"op":"list"}))["known"])
        self.assertIn(b"after_resume_mock", self.requests[1])
        self.assertEqual(json.loads(self.requests[1])["reasoning"]["effort"], "high")
        self.assertEqual(await request(sock, {"op":"resume", "threadId":tid}), {"ok":True,"status":"idle"})
        self.assertEqual(len(self.requests), 2)

    async def test_real_model_selection(self):
        # Compare the picker with the bundled CLI's catalog for the isolated provider.
        raw = {}
        cursor = None
        while True:
            page = await self.owner._call("model/list", limit=100, cursor=cursor, includeHidden=False)
            raw.update((entry["model"], entry) for entry in page["data"] if not entry["hidden"])
            cursor = page.get("nextCursor")
            if not cursor:
                break
        catalog = await request(self.sock, {"op": "models", "threadId": self.thread})
        self.assertIs(catalog.get("ok"), True, catalog)
        models = catalog["models"]
        self.assertTrue(models)
        self.assertEqual({m["model"] for m in models},
                         {m for m, info in raw.items() if info["supportedReasoningEfforts"]})
        for option in models:
            model = raw[option["model"]]
            self.assertEqual(option["displayName"], model["displayName"])
            self.assertEqual(option["defaultEffort"], model["defaultReasoningEffort"])
            self.assertEqual(option["isDefault"], model["isDefault"])
            self.assertEqual(option["efforts"], [e["reasoningEffort"]
                                                  for e in model["supportedReasoningEfforts"]])

        # Force both overrides to matter: avoid the source model, picker default and effort default.
        candidates = [(m["model"], effort) for m in models
                      if not m["isDefault"] and m["model"] != self.started["model"]
                      for effort in ("high", "medium", "low", "xhigh")
                      if effort in m["efforts"] and effort != m["defaultEffort"]]
        self.assertTrue(candidates, "Expected a non-default model and reasoning level")
        model, effort = candidates[0]
        params = {"op": "new", "threadId": self.thread, "text": "selection_mock", "model": model, "effort": effort}
        for invalid in ({"model": "not-in-the-catalog"}, {"effort": "unsupported-effort"}):
            rejected = await request(self.sock, {**params, **invalid})
            self.assertEqual(rejected, {"ok": False, "error": "unavailable"})
        self.assertFalse(self.requests)

        result = await request(self.sock, params)
        self.assertIs(result.get("ok"), True, result)
        self.assertNotEqual(result["threadId"], self.thread)
        await asyncio.wait_for(self.waiting.wait(), 10)
        self.release.set()
        self.assertEqual(len(self.requests), 1)
        body = json.loads(self.requests[0])
        self.assertEqual(body["model"], model)
        self.assertEqual(body["reasoning"]["effort"], effort)
        self.assertIn(b"selection_mock", self.requests[0])
        await self.wait_for_editor(result["threadId"], "turn/completed", 1)
        await self.check_editor_messages(result["threadId"], ["selection_mock"], relay_start=0)

    async def test_first_message_in_unbound_topic_keeps_reply_and_editor_title(self):
        import bot
        from relay import i18n
        from relay.formatting import literal
        from relay.storage import Store

        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.enterContext(patch("relay.codex_link.STATE", self.sock.parent.parent))
        self.streaming = True
        self.release.set()
        await self.owner._call("turn/start", threadId=self.thread, input=[{"type": "text", "text": "seed"}])
        await self.wait_for_editor(self.thread, "turn/completed", 1)
        await self.check_editor_messages(self.thread, ["seed"])
        catalog = await request(self.sock, {"op": "models", "threadId": self.thread})
        model = next(m["model"] for m in catalog["models"] if "high" in m["efforts"])
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        store.put("topic_preset", {"cwd": str(Path.home()), "model": model, "effort": "high"})
        store.put("my_messages", 1)
        tg = AsyncMock(owner=123, bot_id=42)
        tg.panel.return_value, tg.send.return_value = 81, 82
        client = bot.Bot(tg, self.observer, store)
        client.home = 7
        await client.scan(initial=True)

        msg = {"date": bot.now(), "chat": {"type": "private", "id": 123}, "message_thread_id": 88}
        await client.handle({"message": {**msg, "from": {"id": 123}, "message_id": 80, "text": "first_topic"}})
        run, = [key for row in tg.panel.await_args.args[2] for _, key in row
                if key.startswith("preset:") and ":run:" in key]
        self.assertEqual(len(self.requests), 1)
        await client.handle({"callback_query": {"id": "q", "from": {"id": 123}, "data": run,
                             "message": {**msg, "from": {"id": 42}, "message_id": 81}}})
        tid = store.find(topic=88)["tid"]
        self.assertNotEqual(tid, self.thread)
        await self.wait_for_editor(tid, "turn/completed", 1)
        await self.check_editor_messages(tid, ["first_topic"], relay_start=0)
        await client.scan()
        await self.owner._call("thread/name/set", threadId=tid, name="Editor title")
        async with asyncio.timeout(5):
            while not store.dialog(tid)["title"].endswith("Editor title"):
                await asyncio.sleep(.025)
                await client.scan()
        await client.refresh_names()
        tg.rename.assert_awaited_with(88, Path.home().name + " · Editor title")
        tg.topic.assert_not_awaited()
        tg.send.assert_awaited_once()
        self.assertEqual(tg.send.await_args.args[0], 88)
        self.assertIn("after_2.", tg.send.await_args.args[1])
        header, _, body = tg.send.await_args.args[1].partition("\n\n")
        self.assertIn(literal("first_topic"), header)
        self.assertNotIn(literal("first_topic"), body)

    async def test_set_model_applies_to_next_queued_turn(self):
        self.streaming = True
        tid = self.thread
        self.assertIs((await request(self.sock, {"op": "list"}))["canSetModel"], True)
        catalog = await request(self.sock, {"op": "models", "threadId": tid})
        model, effort = next((m["model"], level) for m in catalog["models"]
                             if m["model"] != self.started["model"]
                             for level in ("high", "medium", "low")
                             if level in m["efforts"] and level != m["defaultEffort"])
        await self.owner._call("turn/start", threadId=tid, input=[{"type": "text", "text": "before_change"}])
        first = (await self.wait_for_editor(tid, "item/agentMessage/delta", 1))[0]
        submitted = await self.observer.enqueue(tid, "after_change")
        result = await request(self.sock, {"op": "set_model", "threadId": tid,
                                          "model": model, "effort": effort})
        self.assertEqual(result, {"ok": True})
        self.assertEqual((await request(self.sock, {"op": "list"}))["active"][tid], first["turnId"])
        self.assertEqual([q["id"] for q in await self.owner.queued(tid)], [submitted])
        self.assertEqual(len(self.requests), 1)
        self.release.set()
        done = await self.wait_for_editor(tid, "turn/completed", 2)
        self.assertEqual([p["turn"]["status"] for p in done], ["completed", "completed"])
        await self.check_editor_messages(tid, ["before_change", "after_change"])
        before, after = map(json.loads, self.requests)
        self.assertEqual(before["model"], self.started["model"])
        self.assertEqual((after["model"], after["reasoning"]["effort"]), (model, effort))

    async def test_ultra_from_telegram_to_provider(self):
        import bot
        from relay.storage import Store

        store = Store(":memory:")
        self.addCleanup(store.db.close)
        store.remember(self.thread, "Test", 1)
        store.db.execute("UPDATE dialogs SET topic=14")
        tg = AsyncMock()
        tg.panel.return_value = 81
        client = bot.Bot(tg, self.observer, store)
        row = store.dialog(self.thread)
        self.enterContext(patch("relay.codex_link.STATE", self.sock.parent.parent))
        catalog = await request(self.sock, {"op":"models","threadId":self.thread})
        model = next(m for m in catalog["models"] if "ultra" in m["efforts"])

        async def tap(label):
            rows = tg.panel.await_args.args[2]
            key = next(data for buttons in rows for text,data in buttons if text == label)
            await client.buttons(14, row, key, 81)

        await client.buttons(14, row, "new")
        await tap(model["displayName"])
        await tap("Ultra" + ("  ★" if model["defaultEffort"] == "ultra" else ""))
        tg.owner, tg.bot_id = 123, 42
        await client.handle({"message":{"message_thread_id":14, "date":bot.now(),
            "chat":{"type":"private","id":123},"from":{"id":123},"text":"ultra_mock",
            "reply_to_message":{"message_thread_id":14,"message_id":81,"from":{"id":42}}}})
        self.assertIn("Ultra", tg.panel.await_args.args[1])
        self.assertFalse(self.requests)
        await tap("Создать и запустить")
        self.assertIn("Диалог запущен", tg.panel.await_args.args[1])
        await asyncio.wait_for(self.waiting.wait(), 10)
        live = await request(self.sock, {"op":"list"})
        tid, = live["active"]
        current = (await self.owner._call("thread/read",threadId=tid))["thread"]
        self.release.set()
        body = json.loads(self.requests[0])
        self.assertEqual(body["model"], model["model"])
        # Ultra is a Codex mode. The provider receives the model's multi-agent effort.
        self.assertEqual(current["model"], model["model"])
        self.assertEqual(current["reasoningEffort"], "ultra")
        self.assertIn(b"proactive multi-agent", self.requests[0].lower())
        self.assertIn(body["reasoning"]["effort"], model["efforts"])
        if model["model"] == "gpt-6.3-astra":
            self.assertEqual(body["reasoning"]["effort"], "xhigh")
        self.assertIn(b"ultra_mock", self.requests[0])

    async def test_real_compaction(self):
        # Hold the local provider open while the editor emits the live item.
        await self.owner._call("turn/start", threadId=self.thread, input=[{"type": "text", "text": "first_mock"}])
        await asyncio.wait_for(self.waiting.wait(), 10)
        self.release.set()
        async with asyncio.timeout(10):
            while self.thread in (await request(self.sock, {"op": "list"}))["active"]:
                await asyncio.sleep(.05)
        self.release.clear()
        try:
            await self.owner._call("thread/compact/start", threadId=self.thread)
            async with asyncio.timeout(10):
                while True:
                    state = await request(self.sock, {"op": "list"})
                    if self.thread in state.get("compactions", {}):
                        break
                    await asyncio.sleep(.05)
            self.assertEqual(state["compactions"][self.thread]["turnId"], state["active"][self.thread])
        finally:
            self.release.set()
        async with asyncio.timeout(10):
            while self.thread in (await request(self.sock, {"op": "list"}))["active"]:
                await asyncio.sleep(.05)
        self.assertNotIn("compactions", await request(self.sock, {"op": "list"}))

    async def test_real_bridge(self):
        self.assertEqual(self.started["approvalPolicy"], "on-request")
        self.assertEqual(self.started["sandbox"], {"type": "readOnly", "networkAccess": False})
        initial = await request(self.sock, {"op": "list"})
        self.assertIn(self.thread, initial["known"])
        self.assertFalse(initial["active"])
        catalog = await request(self.sock, {"op": "models", "threadId": self.thread})
        self.assertIs(catalog.get("ok"), True, catalog)
        default = next(m for m in catalog["models"] if m["isDefault"])
        new = await request(self.sock, {"op": "new", "threadId": self.thread, "text": "bridge_mock",
                                        "model": default["model"], "effort": default["defaultEffort"]})
        self.assertIs(new.get("ok"), True, new)
        tid = new["threadId"]
        self.assertNotEqual(tid, self.thread)
        await asyncio.wait_for(self.waiting.wait(), 10)
        self.assertIn(b"bridge_mock", self.requests[0])
        during = await request(self.sock, {"op": "list"})
        self.assertIn(tid, during["known"])
        turn = during["active"][tid]
        pair = {"threadId": tid, "turnId": turn}
        steer = await request(self.sock, {"op": "steer", "text": "steer_mock", **pair})
        self.assertEqual(steer, {"ok": True})
        stop = await request(self.sock, {"op": "stop", **pair})
        self.assertEqual(stop, {"ok": True})
        async with asyncio.timeout(5):
            while tid in (await request(self.sock, {"op": "list"}))["active"]:
                await asyncio.sleep(.05)
        last = await self.owner._call("thread/read", threadId=tid, includeTurns=True)
        self.assertEqual(last["thread"]["turns"][-1]["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()

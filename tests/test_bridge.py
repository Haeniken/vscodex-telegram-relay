"""Tests use a temporary home and a local echo process. No real Codex account."""
import io
import json
import os
import runpy
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from relay.queue_ops import ChatQueue
from tests import ROOT

PROGRAM = ROOT / "deploy" / "vscode-bridge"
MODULE = runpy.run_path(str(PROGRAM))
Bridge = MODULE["Bridge"]
ARGS = ["-c", "features.code_mode_host=true", "-c", "features.windows_sandbox_service=true",
        "app-server", "--analytics-default-enabled"]
PAIR = {"threadId": "thread1", "turnId": "turn1"}
STEER = {"op": "steer", **PAIR, "text": "Перепроверь\nвторой вариант"}
STOP = {"op": "stop", **PAIR}
MODELS = {"op": "models", "threadId": "thread1"}
NEW = {"op": "new", "threadId": "thread1", "text": "Перепроверь вывод",
       "model": "sample", "effort": "high"}
MODEL = {"model": "sample", "displayName": "Sample Model", "isDefault": True,
         "defaultReasoningEffort": "medium", "supportedReasoningEfforts": [
             {"reasoningEffort": "medium"}, {"reasoningEffort": "high"}]}
PAGE = {"data": [MODEL], "nextCursor": None}
CATALOG = {"model": "sample", "displayName": "Sample Model", "isDefault": True,
           "defaultEffort": "medium", "efforts": ["medium", "high"]}
CWD = str(PROGRAM.parent)
START = {"thread": {"id": "fresh", "cwd": CWD}, "cwd": CWD, "approvalPolicy": "on-request",
         "model": "sample", "reasoningEffort": "high",
         "sandbox": {"type": "readOnly", "networkAccess": False}}
TURN = {"turn": {"id": "t2", "status": "inProgress"}}
IMAGE = {"type": "image", "url": "data:image/png;base64,YQ=="}
DOCUMENT = {"type": "text", "text": "файл\nсодержимое", "text_elements": []}


def event(kind="started", thread="thread1", turn="turn1"):
    return {"method": "turn/" + kind, "params": {"threadId": thread, "turn": {"id": turn}}}


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.b = Bridge()
        self.b.observe(json.dumps(event()))

    def test_only_stdio(self):
        stdio = MODULE["uses_stdio"]
        self.assertTrue(stdio(ARGS))
        self.assertTrue(stdio(["app-server", "--listen", "stdio://"]))
        for args in (["queue"], ["app-server", "proxy"], ["app-server", "generate-ts"],
                     ARGS + ["--listen", "unix://"], ARGS + ["--listen=ws://localhost:6666"]):
            self.assertFalse(stdio(args))

    def test_active(self):
        self.b.observe(json.dumps(event(turn="turn2")))
        self.b.observe(json.dumps(event("completed")))  # Delayed old completion.
        self.b.observe(json.dumps({"id": "editor", "result": {"thread": {"id": "thread2",
                            "turns": [{"id": "turn3", "status": "inProgress"}]}}}))
        self.assertEqual(self.b.request({"op": "list"}),
                         {"active": {"thread1": "turn2", "thread2": "turn3"}, "known": [],
                          "canSetModel": True, "canResumeQueue": True, "canCheckQueueHead": True,
                          "canAttachments": True})
        for msg in (STEER, STOP, {**STOP, "threadId": "thread2", "turnId": "turn2"}):
            self.assertEqual(self.b.request(msg), {"ok": False, "error": "stale"})
        self.b.observe(json.dumps(event("completed", turn="turn2")))
        self.assertEqual(self.b.active, {"thread2": "turn3"})
        self.b.observe(json.dumps({"method": "thread/status/changed", "params": {
            "threadId": "thread2", "status": {"type": "idle"}}}))
        self.assertFalse(self.b.active)

    def test_only_live_compaction_metadata_appears_in_list(self):
        def item(phase, key="a", turn="turn1", start=1000):
            event = {"method": "item/" + phase, "params": {
                **PAIR, "turnId": turn, "startedAtMs": start, "item": {
                    "type": "contextCompaction", "id": key, "text": "never return"}}}
            self.assertFalse(self.b.observe(json.dumps(event)))

        def current():
            return self.b.request({"op": "list"}).get("compactions")

        item("completed")
        item("started", turn="old")
        item("started", key=[])
        item("started", start=True)
        self.assertIsNone(current())
        item("started")
        item("started", start=1100)
        self.assertEqual(current(), {"thread1": {"turnId": "turn1", "itemId": "a",
                                                 "startedAtMs": 1000}})
        item("started", key="b", start=1200)
        item("completed")
        self.assertEqual(current()["thread1"]["itemId"], "b")
        item("completed", key="b")
        self.assertIsNone(current())
        self.assertEqual(self.b.active, {"thread1": "turn1"})

    def test_compaction_follows_current_turn_and_clears_on_interrupt(self):
        start = {"method": "item/started", "params": {**PAIR, "item": {
            "type": "contextCompaction", "id": "a"}}}
        for end in (event("completed"), event(turn="next"), {"method": "thread/closed", "params": PAIR},
                    {"method": "thread/compacted", "params": PAIR},
                    {"method": "thread/status/changed", "params": {**PAIR, "status": {"type": "idle"}}}):
            self.b.observe(json.dumps(event()))
            self.b.observe(json.dumps(start))
            self.assertIn("compactions", self.b.request({"op": "list"}))
            self.b.observe(json.dumps(end))
            self.assertNotIn("compactions", self.b.request({"op": "list"}))
        self.b.observe(json.dumps(event()))
        self.b.observe(json.dumps(start))
        self.b.track_editor_request(json.dumps({"id": 8, "method": "turn/interrupt", "params": PAIR}))
        self.assertNotIn("compactions", self.b.request({"op": "list"}))

    def test_no_arbitrary_rpc_or_invalid_data(self):
        for req in (None, {}, [], {"op": "list", "x": 1}, {**STOP, "text": "ignored"},
                    {**STEER, "text": "x"*4097}, {**STEER, "text": "\t"}, {**STEER, "op": []},
                    {**STEER, "method": "turn/start"}, {**STOP, "op": "turn/start"}):
            self.assertEqual(self.b.request(req), {"ok": False, "error": "rejected"})

    def test_known_paths_only_from_successful_editor_rpcs(self):
        for method in ("thread/start", "thread/read", "thread/resume", "thread/list"):
            self.b.track_editor_request(json.dumps({"id": 1, "method": method}).encode())
            self.b.observe(json.dumps({"id": 1, "result": {"thread": {"id": method, "cwd": CWD}}}))
        self.b.track_editor_request(b'{"id":2,"method":"thread/read"}')
        self.b.observe(json.dumps({"id": 2, "error": {}, "result": START}))
        self.b.observe(json.dumps({"id": 3, "result": START}))
        self.b.observe(json.dumps({"method": "thread/started", "params": {
            "thread": {"id": "relative", "cwd": "../elsewhere"}}}))
        self.assertEqual(self.b.request({"op": "list"})["known"],
                         ["thread/start", "thread/read", "thread/resume"])
        self.assertEqual(self.b.request(NEW)["error"], "stale")
        for extra in ({"cwd": CWD}, {"approvalPolicy": "never"}, {"turnId": "turn1"}):
            self.assertEqual(self.b.request({**NEW, **extra})["error"], "rejected")

    def dialog(self, req, *replies):
        bridge = Bridge()
        bridge.observe(json.dumps({"method": "thread/started", "params": {
            "thread": {"id": "thread1", "cwd": CWD}}}))
        bridge.stdin = sys.stdout
        calls = []

        def send(fd, data):
            rpc = json.loads(data)
            calls.append(rpc)
            self.assertLessEqual(len(calls), len(replies), rpc["method"])
            reply = replies[len(calls) - 1]
            if reply is not None:
                self.assertTrue(bridge.observe(json.dumps({"id": rpc["id"], "result": reply})))

        with patch.dict(Bridge.request.__globals__, send_all=send, NEW_TIMEOUT=0.05, TIMEOUT=0.05):
            return bridge.request(req), calls

    def test_models_scoped_filtered_and_paginated(self):
        for req in ({"op": "models"}, {**MODELS, "threadId": []}, {**MODELS, "includeHidden": True}):
            self.assertEqual(self.dialog(req), ({"ok": False, "error": "rejected"}, []))
        self.assertEqual(self.dialog({**MODELS, "threadId": "elsewhere"}),
                         ({"ok": False, "error": "stale"}, []))
        first = {"data": [None, {"model": "bad"}, {**MODEL, "hidden": True},
                          {"model": "other", "defaultReasoningEffort": "high",
                           "supportedReasoningEfforts": [None, {"reasoningEffort": "low"},
                                                         {"reasoningEffort": "low"}]}],
                 "nextCursor": "next"}
        result, calls = self.dialog(MODELS, first, PAGE)
        self.assertEqual(result, {"ok": True, "models": [
            {"model": "other", "displayName": "other", "efforts": ["low"],
             "defaultEffort": None, "isDefault": False}, CATALOG]})
        self.assertEqual([x["method"] for x in calls], ["model/list", "model/list"])
        self.assertEqual([x["params"] for x in calls],
                         [{"limit": 25, "includeHidden": False, "cursor": c} for c in (None, "next")])
        result, calls = self.dialog(NEW, first, PAGE, START, TURN)
        self.assertTrue(result["ok"])
        self.assertEqual([x["method"] for x in calls], ["model/list", "model/list", "thread/start", "turn/start"])

    def test_new_requires_supported_pair_before_start(self):
        for key in ("model", "effort"):
            bad = {k: v for k, v in NEW.items() if k != key}
            for req in (bad, {**NEW, key: " "}, {**NEW, key: []}):
                self.assertEqual(self.dialog(req), ({"ok": False, "error": "rejected"}, []))
        for extra in ({"config": {}}, {"allowProviderModelFallback": True},
                      {"sandbox": "workspace-write"}, {"approvalPolicy": "never"}):
            self.assertEqual(self.dialog({**NEW, **extra}), ({"ok": False, "error": "rejected"}, []))
        catalog = {"data": [MODEL, {**MODEL, "model": "hidden", "hidden": True},
                            {"model": "other", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}]}
        for change in ({"model": "unknown"}, {"model": "hidden"}, {"model": "other"},
                       {"effort": "low"}, {"effort": "unsupported"}):
            result, calls = self.dialog({**NEW, **change}, catalog)
            self.assertEqual(result, {"ok": False, "error": "unavailable"})
            self.assertEqual([x["method"] for x in calls], ["model/list"])
        cycle = {**PAGE, "nextCursor": "same"}
        for pages in (({"data": {}},), (cycle, cycle), ({**PAGE, "nextCursor": 12},)):
            result, calls = self.dialog(NEW, *pages)
            self.assertEqual(result["error"], "catalog")
            self.assertTrue(all(x["method"] == "model/list" for x in calls))

    def test_new_dialog_policy_and_ack(self):
        result, calls = self.dialog(NEW, PAGE, START, TURN)
        self.assertEqual(result, {"ok": True, "threadId": "fresh"})
        self.assertEqual([x["method"] for x in calls], ["model/list", "thread/start", "turn/start"])
        self.assertEqual(calls[1]["params"], {"cwd": CWD, "sandbox": "read-only",
                         "approvalPolicy": "on-request", "model": "sample", "allowProviderModelFallback": False,
                         "config": {"model_reasoning_effort": "high"}})
        self.assertRegex(calls[2]["params"].pop("clientUserMessageId"), r"^relay-[0-9a-f-]{36}$")
        self.assertEqual(calls[2]["params"], {"threadId": "fresh", "model": "sample", "effort": "high",
                         "input": [{"type": "text", "text": NEW["text"], "text_elements": []}]})
        for bad in ({"model": "fallback"}, {"reasoningEffort": "medium"}, {"reasoningEffort": None}):
            result, calls = self.dialog(NEW, PAGE, {**START, **bad})
            self.assertEqual(result, {"ok": False, "error": "mismatch"})
            self.assertEqual([x["method"] for x in calls], ["model/list", "thread/start"])
        for bad in ({"sandbox": {"type": "workspaceWrite"}}, {"approvalPolicy": "never"},
                    {"sandbox": {"type": "readOnly", "networkAccess": True}},
                    {"cwd": "/"}, {"thread": {"id": "thread1", "cwd": CWD}},
                    {"thread": {"id": "fresh", "cwd": "/"}}):
            result, calls = self.dialog(NEW, PAGE, {**START, **bad})
            self.assertEqual(result, {"ok": False, "error": "rejected"})
            self.assertEqual(len(calls), 2)
        failed = {"turn": {"id": "t2", "status": "failed"}}
        self.assertEqual(self.dialog(NEW, PAGE, START, failed)[0]["error"], "rejected")
        for replies in ((None,), (PAGE, None), (PAGE, START, None)):
            result, calls = self.dialog(NEW, *replies)
            self.assertEqual(result["error"], "timeout")
            self.assertEqual(len(calls), len(replies))

    def test_attachment_inputs_and_caption_order(self):
        parts = [IMAGE, DOCUMENT]
        for caption in ("", "Подпись"):
            expected = (MODULE["text_input"](caption) if caption else []) + parts
            result, calls = self.dialog({**NEW, "text": caption, "attachments": parts}, PAGE, START, TURN)
            self.assertTrue(result["ok"])
            self.assertEqual(calls[-1]["params"]["input"], expected)
            with patch.object(self.b, "_rpc", return_value={"turnId": "turn1"}) as rpc:
                self.assertEqual(self.b.request({**STEER, "text": caption, "attachments": parts}), {"ok": True})
                method, params, _, pair = rpc.call_args.args
                self.assertEqual((method, pair), ("turn/steer", ("thread1", "turn1")))
                self.assertEqual(params["input"], expected)
        self.assertEqual(self.b.request({**STEER, "turnId": "other", "attachments": parts})["error"], "stale")

    def test_invalid_attachments_never_reach_server(self):
        invalid = [None, [], {}, "text", [None], [IMAGE] * 11, [{"type": "localImage", "path": "/tmp/x"}],
                   [{**IMAGE, "path": "x"}], [{**IMAGE, "url": 1}], [{**DOCUMENT, "text": ""}],
                   [{**DOCUMENT, "text": "\ud800"}], [{**DOCUMENT, "text_elements": [{}]}],
                   [{**DOCUMENT, "extra": 1}], [{"type": "text", "text": "x"}]]
        for url in ("file:///x", "https://example.org/a.png", "data:image/svg+xml;base64,YQ==",
                    "data:image/png;base64,", "data:image/png;base64,bad!", "data:image/jpeg;base64,YQ=",
                    "data:image/webp;base64,AB==", "data:image/webp;base64,🖼"):
            invalid.append([{**IMAGE, "url": url}])
        rejected = {"ok": False, "error": "rejected"}
        with patch.object(self.b, "_rpc") as rpc:
            for req in (NEW, STEER):
                for parts in invalid:
                    self.assertEqual(self.b.request({**req, "attachments": parts}), rejected)
                for caption in (None, " ", "x" * 4097):
                    self.assertEqual(self.b.request({**req, "text": caption, "attachments": [IMAGE]}), rejected)
                self.assertEqual(self.b.request({**req, "text": ""}), rejected)
            for req in (STOP, MODELS, {"op": "list"}, {**NEW, "op": "set_model"}):
                self.assertEqual(self.b.request({**req, "attachments": [IMAGE]}), rejected)
            rpc.assert_not_called()

    def test_aggregate_attachment_limits(self):
        valid = MODULE["valid_attachments"]
        large = [{**IMAGE, "url": "data:image/" + kind + ";base64," + "A" * (4 * 1024 * 1024)}
                 for kind in ("jpeg", "webp")]
        texts = [{**DOCUMENT, "text": "я" * (MODULE["MAX_TEXT_BYTES"] // 4)}] * 2
        self.assertTrue(valid(large + texts))
        self.assertTrue(valid([IMAGE] * 10))
        self.assertFalse(valid(large + [IMAGE]))
        self.assertFalse(valid(texts + [DOCUMENT]))

    def test_large_queue_reply_is_private_even_if_late(self):
        self.b.sequence = 1
        rid = self.b.prefix + "1"
        replies = self.b.pending[rid] = MODULE["queue"].Queue()
        image = {"type": "image", "url": "data:image/png;base64," + "A" * 1_200_000}
        head = {"data": [{"id": "head", "input": [image]}]}
        reply = json.dumps({"result": head, "id": rid}).encode() + b"\n"
        editor = b'{"id":"editor","result":{}}\n'
        output = io.BytesIO()
        with patch.dict(Bridge.request.__globals__, send_all=lambda fd, data: output.write(data)):
            self.b.forward_output(io.BytesIO(reply + reply + editor))
        self.assertEqual(output.getvalue(), editor)
        self.assertEqual(replies.get_nowait(), head)
        self.assertTrue(replies.empty())

    def test_ack_and_timeout(self):
        self.b.stdin = sys.stdout
        sent = []

        def send(fd, data):
            rpc = json.loads(data)
            sent.append(rpc)
            if reply:
                self.assertTrue(self.b.observe(json.dumps({"id": rpc["id"], **reply})))

        with patch.dict(Bridge.request.__globals__, send_all=send, TIMEOUT=0.01):
            for req, reply, accepted in (
                    (STEER, {"result": {"turnId": PAIR["turnId"]}}, True),
                    (STEER, {"result": {"turnId": "different"}}, False),
                    (STOP, {"result": {}}, True),
                    (STOP, {"result": {"error": "no"}}, False),
                    (STOP, {"error": {"code": -32600}}, False)):
                self.assertEqual(self.b.request(req)["ok"], accepted)
            reply = None
            self.assertEqual(self.b.request(STEER), {"ok": False, "error": "timeout"})
            self.assertTrue(self.b.observe(json.dumps({"id": sent[-1]["id"], "result": {}})))
        self.assertFalse(self.b.observe('{"id":"extension-request:1","result":{}}'))
        self.assertEqual(sent[0]["method"], "turn/steer")
        self.assertRegex(sent[0]["params"]["clientUserMessageId"], r"^relay-[0-9a-f-]{36}$")
        self.assertEqual(sent[0]["params"]["expectedTurnId"], "turn1")
        self.assertEqual(sent[0]["params"]["input"][0]["text"], STEER["text"])
        self.assertEqual(sent[2]["method"], "turn/interrupt")
        self.assertEqual(sent[2]["params"], PAIR)
        self.assertFalse(self.b.pending)


class ResumeTests(unittest.TestCase):
    """Only let the window that knows the project load an existing local dialog."""
    # Fixed version-7 UUIDs with a zero timestamp and synthetic sequence numbers.
    tid = str(UUID(fields=(0, 0, 0x7000, 0x80, 0, 1)))
    other = str(UUID(fields=(0, 0, 0x7000, 0x80, 0, 2)))

    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=PROGRAM.parent)))
        profile = home / ".codex"
        self.enterContext(patch.dict(os.environ, HOME=str(home), CODEX_HOME=str(profile), clear=True))
        self.cwd = home / "project"
        self.cwd.mkdir()
        self.other_cwd = home / "other"
        self.other_cwd.mkdir()
        self.path = profile / "sessions/2000/01/01" / f"rollout-2000-01-01T00-00-00-{self.tid}.jsonl"
        self.path.parent.mkdir(parents=True)
        self.path.touch()
        self.thread = {"id": self.tid, "cwd": str(self.cwd), "source": "vscode",
                       "parentThreadId": None, "ephemeral": False, "path": str(self.path),
                       "model": "m", "reasoningEffort": "high", "status": {"type": "notLoaded"}}
        self.read = {"thread": self.thread}
        self.loaded = {"thread": {**self.thread, "status": {"type": "idle"}},
                       "cwd": str(self.cwd), "model": "m", "reasoningEffort": "high"}
        self.read_call = ("thread/read", {"threadId": self.tid, "includeTurns": False})
        self.resume_call = ("thread/resume", {"threadId": self.tid, "excludeTurns": True})

    def dialog(self, req, *replies, previous_cwd=None, activate=False):
        bridge = Bridge()
        # A different conversation was opened in the same project after reloading the window.
        bridge.observe(json.dumps({"method": "thread/started", "params": {
            "thread": {"id": self.other, "cwd": str(self.cwd)}}}))
        if previous_cwd:
            bridge.remember({"id": self.tid, "cwd": str(previous_cwd)})
        calls = []

        def rpc(method, params, end, pair=None):
            if method == "thread/queue/start":
                self.assertEqual(pair, (self.tid, None))
            calls.append((method, params))
            self.assertLessEqual(len(calls), len(replies), method)
            if activate and method == "thread/read":
                bridge.observe(json.dumps(event(thread=self.tid)))
            response = replies[len(calls) - 1]
            if isinstance(response, Exception):
                raise response
            return response

        with patch.object(bridge, "_rpc", side_effect=rpc):
            result = bridge.request(req)
        return result, calls

    def test_locate_never_loads_and_resume_leaves_live_turns_alone(self):
        for op in ("locate", "resume"):
            for status in ("idle", "active", "notLoaded"):
                if op == "resume" and status == "notLoaded":
                    continue
                with self.subTest(op=op, status=status):
                    snapshot = {"thread": {**self.thread, "status": {"type": status}}}
                    result, calls = self.dialog({"op": op, "threadId": self.tid}, snapshot)
                    self.assertEqual(result, {"ok": True, "status": status})
                    self.assertEqual(calls, [self.read_call])

    def test_resume_only_by_id_and_no_history_or_permission_overrides(self):
        for status in ("idle", "active"):
            with self.subTest(status=status):
                reply = {**self.loaded, "thread": {**self.thread, "status": {"type": status}}}
                result, calls = self.dialog({"op": "resume", "threadId": self.tid}, self.read, reply)
                self.assertEqual(result, {"ok": True, "status": "resumed"})
                self.assertEqual(calls, [self.read_call, self.resume_call])

    def test_resume_queue_only_starts_the_selected_head_once(self):
        head = {"data": [{"id": "head"}]}
        req = {"op": "resume_queue", "threadId": self.tid, "submissionId": "head",
               "headSnapshot": ChatQueue.snapshot(head["data"])}
        for reply, expected in (({"turn": {"id": "abc", "status": "inProgress"}}, {"ok": True}),
                                ({"turn": {"id": "abc", "status": "completed"}}, {"ok": True}),
                                (MODULE["RpcFailure"]("timeout"), {"ok": False, "error": "timeout"}),
                                ({}, {"ok": False, "error": "rejected"})):
            result, calls = self.dialog(req, self.loaded, head, reply, previous_cwd=self.cwd)
            self.assertEqual(result, expected)
            self.assertEqual(calls, [
                self.read_call,
                ("thread/queue/list", {"threadId": self.tid, "limit": 1}),
                ("thread/queue/start", {"threadId": self.tid, "queuedSubmissionId": "head"})])

    def test_resume_queue_rechecks_head_content_right_before_start(self):
        head = [{"id": "head", "input": [{"type": "text", "text": "исходный текст"}]}]
        req = {"op": "resume_queue", "threadId": self.tid, "submissionId": "head"}
        self.assertEqual(self.dialog(req, previous_cwd=self.cwd),
                         ({"ok": False, "error": "rejected"}, []))
        req["headSnapshot"] = ChatQueue.snapshot(head)
        head[0]["input"][0]["text"] = "изменено в VS Code"
        result, calls = self.dialog(req, self.loaded, {"data": head}, previous_cwd=self.cwd)
        self.assertEqual(result, {"ok": False, "error": "stale"})
        self.assertEqual(calls, [self.read_call, ("thread/queue/list", {"threadId": self.tid, "limit": 1})])

    def test_resume_queue_rejects_stale_unloaded_and_foreign_chats(self):
        req = {"op": "resume_queue", "threadId": self.tid, "submissionId": "head",
               "headSnapshot": ChatQueue.snapshot([{"id": "head"}])}
        for extra in ({"submissionId": ""}, {"submissionId": None}, {"submissionId": "a"*257},
                      {"headSnapshot": None}, {"headSnapshot": "a"*19}, {"headSnapshot": "X"*20},
                      {"submissionId": []}, {"text": "replacement"}, {"cwd": str(self.cwd)}):
            self.assertEqual(self.dialog({**req, **extra}, previous_cwd=self.cwd),
                             ({"ok": False, "error": "rejected"}, []))
        self.assertEqual(self.dialog(req), ({"ok": False, "error": "stale"}, []))
        for change in ({"status": {"type": "active"}}, {"status": {"type": "notLoaded"}},
                       {"archived": True}, {"canAcceptDirectInput": False}, {"cwd": str(self.other_cwd)}):
            result, calls = self.dialog(req, {"thread": {**self.loaded["thread"], **change}},
                                        previous_cwd=self.cwd)
            self.assertFalse(result["ok"])
            self.assertEqual(calls, [self.read_call])
        for head in ([], [{"id": "changed"}, {"id": "head"}], [None], None):
            result, calls = self.dialog(req, self.loaded, {"data": head}, previous_cwd=self.cwd)
            self.assertEqual(result["error"], "stale")
            self.assertEqual(len(calls), 2)
        result, calls = self.dialog(req, self.loaded, {"data": [{"id": "head"}]},
                                    previous_cwd=self.cwd, activate=True)
        self.assertEqual(result["error"], "stale")
        self.assertEqual(len(calls), 2)

    def test_set_model_changes_only_future_model_and_effort(self):
        params = {"threadId": self.tid, "model": "sample", "effort": "medium"}
        for status in ("idle", "active"):
            before = {"thread": {**self.thread, "status": {"type": status}}}
            after = {"thread": {**before["thread"], "model": "sample", "reasoningEffort": "medium"}}
            result, calls = self.dialog({"op": "set_model", **params}, before, PAGE, {}, after,
                                        previous_cwd=self.cwd)
            self.assertEqual(result, {"ok": True})
            self.assertEqual(calls, [self.read_call, ("model/list", {"limit": 25, "includeHidden": False,
                                                                    "cursor": None}),
                                     ("thread/settings/update", params), self.read_call])

    def test_set_model_requires_loaded_known_chat_and_catalog_pair(self):
        req = {"op": "set_model", "threadId": self.tid, "model": "sample", "effort": "high"}
        for extra in ({"cwd": str(self.cwd)}, {"approvalPolicy": "never"}, {"text": "task"},
                      {"turnId": "active"}, {"effort": []}, {"model": " "}):
            self.assertEqual(self.dialog({**req, **extra}, previous_cwd=self.cwd),
                             ({"ok": False, "error": "rejected"}, []))
        self.assertEqual(self.dialog(req), ({"ok": False, "error": "stale"}, []))
        for change in ({"status": {"type": "notLoaded"}}, {"parentThreadId": self.other},
                       {"archived": True}, {"canAcceptDirectInput": False}, {"cwd": str(self.other_cwd)}):
            result, calls = self.dialog(req, {"thread": {**self.loaded["thread"], **change}},
                                        previous_cwd=self.cwd)
            self.assertFalse(result["ok"])
            self.assertEqual(calls, [self.read_call])
        for change in ({"model": "unknown"}, {"effort": "low"}):
            result, calls = self.dialog({**req, **change}, self.loaded, PAGE, previous_cwd=self.cwd)
            self.assertEqual(result["error"], "unavailable")
            self.assertEqual([method for method, _ in calls], ["thread/read", "model/list"])

    def test_set_model_never_replays_update_on_timeout_or_mismatch(self):
        req = {"op": "set_model", "threadId": self.tid, "model": "sample", "effort": "medium"}
        timeout = MODULE["RpcFailure"]("timeout")
        for error, replies in (("timeout", [timeout]), ("timeout", [{}, timeout]),
                               ("rejected", [{"unexpected": True}]), ("mismatch", [{}, self.loaded])):
            result, calls = self.dialog(req, self.loaded, PAGE, *replies, previous_cwd=self.cwd)
            self.assertEqual(result["error"], error)
            self.assertEqual([method for method, _ in calls].count("thread/settings/update"), 1)

    def test_invalid_requests_rejected_before_read(self):
        for op in ("locate", "resume"):
            base = {"op": op, "threadId": self.tid}
            bad = [{"op": op}] + [{**base, "threadId": tid}
                                 for tid in (None, [], 1, "thread1", self.tid + "/other")]
            bad += [{**base, key: value} for key, value in (
                ("cwd", str(self.cwd)), ("path", str(self.path)), ("history", []),
                ("approvalPolicy", "never"), ("sandbox", "danger-full-access"),
                ("model", "m"), ("reasoningEffort", "high"), ("includeTurns", True),
                ("text", "do not send"), ("method", "turn/start"))]
            for req in bad:
                with self.subTest(req=req):
                    result, calls = self.dialog(req)
                    self.assertIs(result.get("ok"), False)
                    self.assertEqual(calls, [])

    def test_reject_foreign_project_archives_and_bad_metadata(self):
        changes = [
            {"id": self.other}, {"cwd": str(self.other_cwd)}, {"source": "cli"},
            {"ephemeral": True}, {"parentThreadId": self.other}, {"archived": True},
            {"canAcceptDirectInput": False},
            {"status": {"type": "systemError"}}, {"status": {}},
            {"path": None}, {"path": str(self.cwd / self.path.name)},
            {"path": str(self.path.parent / ".." / self.path.parent.name / self.path.name)},
            {"path": str(Path.home() / ".codex/archived_sessions" / self.path.name)},
        ]
        for op in ("locate", "resume"):
            for bad in changes:
                with self.subTest(op=op, change=bad):
                    result, calls = self.dialog({"op": op, "threadId": self.tid},
                                                {"thread": {**self.thread, **bad}})
                    self.assertIs(result.get("ok"), False)
                    self.assertEqual(calls, [self.read_call])

    def test_previously_bound_thread_cannot_switch_to_another_known_project(self):
        for op in ("locate", "resume"):
            result, calls = self.dialog({"op": op, "threadId": self.tid}, self.read,
                                        previous_cwd=self.other_cwd)
            self.assertIs(result.get("ok"), False)
            self.assertEqual(calls, [self.read_call])

    def test_turn_started_while_reading_prevents_second_resume(self):
        result, calls = self.dialog({"op": "resume", "threadId": self.tid}, self.read, activate=True)
        self.assertEqual(result, {"ok": True, "status": "active"})
        self.assertEqual(calls, [self.read_call])

    def test_resume_mismatch_or_writer_conflict_never_retried(self):
        invalid = [{**self.loaded, "thread": {**self.loaded["thread"], **change}} for change in (
            {"id": self.other}, {"cwd": str(self.other_cwd)}, {"status": {"type": "notLoaded"}},
            {"status": {"type": "systemError"}}, {"archived": True}, {"source": "cli"},
            {"ephemeral": True}, {"path": str(self.other_cwd / self.path.name)})]
        invalid += [{**self.loaded, **change} for change in (
            {"model": "other-model"}, {"reasoningEffort": "low"}, {"cwd": str(self.other_cwd)})]
        invalid += [MODULE["RpcFailure"]("rejected"), MODULE["RpcFailure"]("timeout")]
        for reply in invalid:
            with self.subTest(reply=reply):
                result, calls = self.dialog({"op": "resume", "threadId": self.tid}, self.read, reply)
                self.assertIs(result.get("ok"), False)
                self.assertEqual(calls, [self.read_call, self.resume_call])


Q1 = {"id": "color", "header": "Цвет", "question": "Какой?", "isSecret": False,
      "isOther": False, "options": [{"label": "Красный", "description": "Первый вариант"}]}
Q2 = {"id": "note", "header": "Текст", "question": "Комментарий?", "isSecret": False,
      "isOther": True, "options": None}
ANSWERS = {"color": "Красный", "note": "Свой текст\n🦊"}


def question(rid=0, **params):
    return {"id": rid, "method": "item/tool/requestUserInput",
            "params": {**PAIR, "itemId": "item1", "questions": [Q1, Q2],
                       "isBlocking": True, "autoResolutionMs": None, **params}}


class QuestionTests(unittest.TestCase):
    def setUp(self):
        self.b = Bridge()
        self.b.stdin = sys.stdout
        self.sent = []
        self.enterContext(patch.dict(Bridge.request.__globals__,
                                     send_all=lambda fd, data: self.sent.append(json.loads(data))))
        self.observe(event())

    def observe(self, msg):
        self.assertFalse(self.b.observe(json.dumps(msg)))

    def pending(self):
        return self.b.request({"op": "questions"})["pending"]

    def ask(self, rid=0, **kw):
        self.observe(question(rid, **kw))
        q = self.pending()[-1]
        return {"op": "answer", "key": q["key"], **PAIR, "answers": ANSWERS}

    def test_exact_once_and_response_shape(self):
        for rid, blocking in ((0, True), ("a-string", False)):
            req = self.ask(rid, isBlocking=blocking)
            self.assertRegex(req["key"], r"^[0-9a-f]{16}$")
            self.assertEqual(self.pending(), [{**PAIR, "key": req["key"], "questions": [Q1, Q2],
                                              "isBlocking": blocking}])
            self.assertEqual(self.b.request(req), {"ok": True})
            self.assertEqual(self.b.request(req), {"ok": False, "error": "stale"})
            self.assertFalse(self.pending())
            self.assertEqual(self.sent.pop(), {"id": rid, "result": {"answers": {
                "color": {"answers": ["Красный"]}, "note": {"answers": [ANSWERS["note"]]}}}})
            self.assertFalse(self.sent)

    def test_late_ide_answers_dropped_until_request_id_reused(self):
        import io
        req = self.ask(5)
        self.assertTrue(self.b.request(req)["ok"])
        self.observe({"method": "serverRequest/resolved", "params": {"threadId": "thread1", "requestId": 5}})
        self.observe(event("completed"))
        late = [{"id": 5, "result": {}}, {"id": 5, "error": {"code": -1}}]
        other = [{"id": "5", "result": {}}, {"id": 5, "method": "thread/read"},
                 {"id": 55, "result": {}}, {"method": "initialized"}]
        data = b"".join(json.dumps(msg).encode() + b"\n" for msg in [*late, *other])
        # Feed editor frames through the real input path without touching file descriptors.
        self.b.stdin = unittest.mock.Mock()
        with patch.object(os, "dup", return_value=0), patch.object(os, "fdopen", return_value=io.BytesIO(data)):
            self.b.forward_input()
        self.assertEqual(self.sent[1:], other)
        self.observe({"id": 5, "method": "item/commandExecution/requestApproval", "params": PAIR})
        self.assertFalse(self.b.track_editor_request(json.dumps(late[0]).encode()))

    def test_async_id_requires_complete_matching_current_questions(self):
        questions = [{"title": "Что выбрать?", "options": ["А", "Б"]}, {"title": "Почему?", "options": None}]
        req = {"op": "async-id", **PAIR, "questions": questions}
        stale = {"ok": False, "error": "stale"}

        def add(item_id, method="item/completed", **params):
            item = {"type": "agentMessage", "id": item_id, "questions": questions}
            self.observe({"method": method, "params": {**PAIR, "item": item, **params}})

        add("item-27")
        add("call_started", "item/started")
        add("call_other", turnId="other")
        self.assertEqual(self.b.request(req), stale)
        add("call_first")
        self.assertEqual(self.b.request(req), {"ok": True, "id": "call_first"})
        for bad in ({"turnId": "other"}, {"threadId": []}, {"id": "call_first"}, {"questions": []},
                    {"questions": questions[::-1]}, {"questions": questions[:1]},
                    {"questions": [questions[0], {"title": "Почему?", "options": []}]},
                    {"questions": [{"title": "Что выбрать?", "options": ["Б", "А"]}, questions[1]]}):
            self.assertEqual(self.b.request({**req, **bad}), stale)
        add("call_latest")
        self.assertEqual(self.b.request(req), {"ok": True, "id": "call_latest"})
        self.observe(event(turn="turn2"))
        self.assertEqual(self.b.request(req), stale)
        self.observe(event())
        self.assertEqual(self.b.request(req), stale)

    def test_async_ide_reply_only_retires_matching_item(self):
        questions = [{"title": "Выбрать?", "options": ["А", "Б"]}]
        req = {"op": "async-id", **PAIR, "questions": questions}
        for item_id in ("call_old", "call_new"):
            item = {"type": "agentMessage", "id": item_id, "questions": questions}
            self.observe({"method": "item/completed", "params": {**PAIR, "item": item}})

        def reply(item_id, index=0, kind="request_user_input_async", **pair):
            ref = json.dumps([kind, item_id, index])
            body = json.dumps([{"questionItemId": ref, "answer": "А"}])
            text = "prefix<send_user_message_question_reply>" + body + "</send_user_message_question_reply>"
            item = {"type": "userMessage", "content": [{"type": "text", "text": text}]}
            self.observe({"method": "item/completed", "params": {**PAIR, **pair, "item": item}})

        reply("call_new", turnId="other")
        reply("call_old")
        reply("call_new", index=1)
        reply("call_new", kind="other")
        self.assertEqual(self.b.request(req), {"ok": True, "id": "call_new"})
        reply("call_new")
        self.assertEqual(self.b.request(req), {"ok": False, "error": "stale"})

    def test_never_approve_or_disclose_secrets(self):
        for msg in (question(questions=[Q1, {**Q2, "isSecret": True}]),
                    question(questions=[Q1, Q1]), question(questions=[]), question(questions=[{}]),
                    question(turnId="other"), question(threadId="other"), question(None),
                    question(isBlocking="yes"), question(questions=[{**Q1, "options": [None]}]),
                    {**question(), "method": "item/commandExecution/requestApproval"},
                    {**question(), "method": "item/permissions/requestApproval"}):
            self.observe(msg)
            self.assertFalse(self.pending())
        req = self.ask()
        self.observe({**question(), "method": "item/fileChange/requestApproval"})
        self.assertEqual(self.b.request(req)["error"], "stale")
        self.assertFalse(self.sent)

    def test_invalid_or_incomplete_answer_not_consumed(self):
        req = self.ask()
        for bad in ({"turnId": "late"}, {"threadId": "elsewhere"}, {"id": 0}, {"key": "0"},
                    {"answers": {"note": "text"}}, {"answers": {**ANSWERS, "extra": "test"}},
                    {"answers": {**ANSWERS, "color": "Не из списка"}},
                    {"answers": {**ANSWERS, "note": " "}}, {"answers": {**ANSWERS, "note": True}},
                    {"answers": {**ANSWERS, "note": "x"*4097}}, {"answers": []}):
            self.assertFalse(self.b.request({**req, **bad})["ok"])
        self.assertFalse(self.sent)
        self.assertTrue(self.b.request(req)["ok"])

    def test_ide_answer_and_resolution_are_scoped(self):
        first, second = self.ask(10), self.ask("10")
        self.b.track_editor_request(b'{"id":10,"method":"thread/read"}')
        self.observe({"method": "serverRequest/resolved", "params": {"threadId": "else", "requestId": 10}})
        self.assertEqual(len(self.pending()), 2)
        self.b.track_editor_request(b'{"id":10,"result":{"answers":{}}}')
        self.assertEqual(self.b.request(first)["error"], "stale")
        self.assertEqual(len(self.pending()), 1)
        self.observe({"method": "serverRequest/resolved", "params": {"threadId": "thread1", "requestId": "10"}})
        self.assertEqual(self.b.request(second)["error"], "stale")
        req = self.ask(99)
        self.b.track_editor_request(b'{"id":99,"error":{"code":-1}}')
        self.assertEqual(self.b.request(req)["error"], "stale")
        self.assertFalse(self.sent)

    def test_lifecycle_and_write_error(self):
        for msg in (event("completed"), event(turn="next"), {"method": "thread/closed", "params": PAIR},
                    {"method": "thread/status/changed", "params": {**PAIR, "status": {"type": "idle"}}}):
            self.observe(event())
            req = self.ask()
            self.observe(msg)
            self.assertFalse(self.pending())
            self.assertEqual(self.b.request(req)["error"], "stale")
        self.observe(event())
        req = self.ask()
        self.b.track_editor_request(json.dumps({"id": 15, "method": "turn/interrupt", "params": PAIR}).encode())
        self.assertEqual(self.b.request(req)["error"], "stale")
        req = self.ask()
        with patch.object(Bridge, "_rpc", return_value={}):
            self.assertTrue(self.b.request(STOP)["ok"])
        self.assertEqual(self.b.request(req)["error"], "stale")
        req = self.ask()
        with patch.dict(Bridge.request.__globals__, send_all=unittest.mock.Mock(side_effect=BrokenPipeError)):
            self.assertEqual(self.b.request(req), {"ok": False, "error": "rejected"})
        self.assertFalse(self.b.track_editor_request(b'{"id":0,"result":{}}'))
        self.assertFalse(self.sent)


FAKE = '''#!/usr/bin/python3 -I
import json,sys
print(json.dumps(sys.argv[1:]),flush=True)
ids = iter(["new-dialog", "next-dialog"])
for line in sys.stdin.buffer:
    obj = json.loads(line)
    if obj.get("method") == "turn/steer":
        print(json.dumps({"id":obj["id"],"result":{"turnId":obj["params"]["expectedTurnId"]}}),flush=True)
    elif obj.get("method") == "model/list":
        assert obj["params"] == {"includeHidden": False, "limit": 25, "cursor": None}
        print(json.dumps({"id": obj["id"], "result": ''' + repr(PAGE) + '''}), flush=True)
    elif obj.get("method") == "thread/start":
        p = obj["params"]
        assert p["sandbox"] == "read-only" and p["approvalPolicy"] == "on-request"
        assert p["model"] == "sample" and p["config"] == {"model_reasoning_effort": "high"}
        assert p["allowProviderModelFallback"] is False
        tid = next(ids)
        result = {"thread": {"id": tid, "cwd": p["cwd"]}, "cwd": p["cwd"],
                  "model": "sample", "reasoningEffort": "high",
                  "sandbox": {"type": "readOnly", "networkAccess": False}, "approvalPolicy": "on-request"}
        print(json.dumps({"id": obj["id"], "result": result}), flush=True)
    elif obj.get("method") == "turn/start":
        assert obj["params"]["threadId"] == tid
        assert obj["params"]["model"] == "sample" and obj["params"]["effort"] == "high"
        turn = {"id":"new-turn","status":"inProgress", "items": obj["params"]["input"]}
        print(json.dumps({"id": obj["id"], "result": {"turn":turn}}), flush=True)
    elif obj.get("method") == "turn/interrupt":
        print(json.dumps({"id":obj["id"],"result":{}}),flush=True)
    else:
        sys.stdout.buffer.write(line)
        sys.stdout.flush()
'''


class AdapterTests(unittest.TestCase):
    def setUp(self):
        # Keep the mock socket below the Unix path length limit even in deep checkouts.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.root = home / ".local/state/vscodex-telegram-relay"
        for version in (999, 177):
            folder = home / f".vscode-server/extensions/openai.chatgpt-{version}/bin/linux-x86_64"
            folder.mkdir(parents=True)
            binary = folder / "codex"
            binary.write_text(FAKE if version == 177 else "#!/bin/sh\nexit 99\n")
            binary.chmod(0o700)
        self.env = {"HOME": str(home), "PATH": "/usr/bin:" + str(folder)}

    def test_custom_profile_keeps_editor_without_relay(self):
        env = dict(self.env, CODEX_HOME=str(Path(self.env["HOME"]) / "custom"))
        out = subprocess.run([PROGRAM, *ARGS], input=b'{}\n', capture_output=True,
                             timeout=3, env=env, check=True)
        self.assertEqual(out.stdout.splitlines(), [json.dumps(ARGS).encode(), b"{}"])
        self.assertFalse(self.root.exists())

    def test_passthrough_without_socket(self):
        self.root.mkdir(parents=True)
        (self.root / "bridge").write_text("unavailable")
        for args in (ARGS, ["--version"]):
            out = subprocess.run([PROGRAM, *args], input=b'{}\n', capture_output=True,
                                 timeout=3, env=self.env, check=True)
            self.assertEqual(out.stdout.splitlines(), [json.dumps(args).encode(), b"{}"])

    def test_real_socket_fake_codex(self):
        try:
            with socket.socket(socket.AF_UNIX) as probe:
                probe.bind(str(Path(self.env["HOME"]) / "probe.sock"))
        except PermissionError:
            self.skipTest("Sandbox prohibits Unix sockets")
        proc = subprocess.Popen([PROGRAM, *ARGS], env=self.env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        path = self.root / "bridge" / f"{proc.pid}.sock"

        def rpc(obj):
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(3)
                sock.connect(str(path))
                sock.sendall(json.dumps(obj).encode() + b"\n")
                with sock.makefile("rb") as file:
                    return json.loads(file.readline())

        def echo(data):
            proc.stdin.write(data)
            proc.stdin.flush()
            self.assertEqual(proc.stdout.readline(), data)

        try:
            self.assertEqual(json.loads(proc.stdout.readline()), ARGS)
            for p, mask in ((path, 0o600), (path.parent, 0o700), (self.root, 0o700)):
                self.assertEqual(p.stat().st_mode & 0o777, mask)
            echo(json.dumps(event()).encode() + b"\n")
            self.assertEqual(rpc({"op": "list"}), {"active": {"thread1": "turn1"}, "known": [],
                                                    "canSetModel": True, "canResumeQueue": True,
                                                    "canCheckQueueHead": True, "canAttachments": True})
            self.assertEqual(rpc(STEER), {"ok": True})
            large = {"type": "image", "url": "data:image/png;base64," + "A" * 1_200_000}
            self.assertEqual(rpc({**STEER, "text": "", "attachments": [large]}), {"ok": True})
            self.assertEqual(rpc(STOP), {"ok": True})
            echo(b'{"id":"extension-request:42","result":{}}\r\n')
            echo(b'{"data":"' + b"x"*1_200_000 + b'"}\n')
            echo(json.dumps(event("completed")).encode() + b"\n")
            self.assertEqual(rpc(STEER)["error"], "stale")
            self.assertEqual(rpc(STOP)["error"], "stale")
            echo(json.dumps({"method": "thread/started", "params": {"thread": {
                "id": "thread1", "cwd": CWD}}}).encode() + b"\n")
            self.assertEqual(rpc({"op": "list"}), {"active": {}, "known": ["thread1"],
                                                    "canSetModel": True, "canResumeQueue": True,
                                                    "canCheckQueueHead": True, "canAttachments": True})
            self.assertEqual(rpc(MODELS), {"ok": True, "models": [CATALOG]})
            for extra in ({}, {"attachments": [IMAGE]}):
                self.assertEqual(rpc({**NEW, "model": "x" * 65536, **extra})["error"], "rejected")
            self.assertEqual(rpc({**NEW, "effort": "low"}), {"ok": False, "error": "unavailable"})
            self.assertEqual(rpc(NEW), {"ok": True, "threadId": "new-dialog"})
            self.assertEqual(rpc({**NEW, "attachments": [large]}), {"ok": True, "threadId": "next-dialog"})
            echo(b'{"id":"still-pass-through","result":{}}\n')
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
            finally:
                proc.stdout.close()
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()

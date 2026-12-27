"""Synthetic VS Code events, local in-memory routing, and mocked Telegram/bridge I/O."""
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import bot
from relay import questions as q
from relay.formatting import format_parts
from relay.storage import Store

TID, TURN, TOPIC, MID = "thread-A", "turn-A", 19, 51
OWNER, BOT = 123, 42
SOCK = Path("/mock/window.sock")
BINDING = (SOCK, TURN)
LIVE_ID = "call_example"
FIELDS = [{"title": "Какой вариант?", "options": ["Первый", "Второй"]},
          {"title": "Что проверить?", "options": None}]


def message(topic=TOPIC, user=OWNER, mid=MID, **extra):
    return {"message_id": mid, "message_thread_id": topic, "date": bot.now(),
            "chat": {"type": "private", "id": OWNER}, "from": {"id": user}, **extra}


def request_input():
    return {"key": "opaque-request", "threadId": TID, "turnId": TURN, "isBlocking": True,
            "questions": [
                {"id": "choice", "header": "Выбор", "question": "Как проверить?", "isSecret": False,
                 "isOther": False, "options": [{"label": "Вручную", "description": "Сделайте снимок."}]},
                {"id": "note", "header": "Комментарий", "question": "Что добавить?",
                 "isOther": True, "isSecret": False, "options": None}]}


class Questions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tg, self.codex = AsyncMock(), AsyncMock()
        self.tg.bot_id, self.tg.owner = BOT, OWNER
        self.tg.send.return_value = MID
        self.tg.panel.return_value = MID
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        for tid, topic in ((TID, TOPIC), ("thread-B", 20)):
            self.store.remember(tid, "Диалог", bot.now())
            self.store.db.execute("UPDATE dialogs SET topic=? WHERE tid=?", (topic, tid))
        self.bot = bot.Bot(self.tg, self.codex, self.store)
        self.inbox = self.bot.inbox
        self.turn = {"id": TURN, "startedAt": bot.now(), "status": "inProgress", "items": [
            {"type": "agentMessage", "id": "legacy-history-1", "questions": FIELDS, "text": ""}]}
        self.codex.turns.return_value = {"data": [self.turn]}
        self.sessions = AsyncMock(return_value={TID: BINDING})
        self.rpc = AsyncMock()
        for module in ("bot", "relay.questions", "relay.codex_link"):
            self.enterContext(patch(module + ".active_sessions", self.sessions))
            if module != "bot":
                self.enterContext(patch(module + ".request", self.rpc))
        state = MagicMock()
        (state / "bridge").glob.return_value = [SOCK]
        self.enterContext(patch("relay.questions.STATE", state))
        self.enterContext(patch("relay.codex_link.STATE", state))
        self.enterContext(patch("asyncio.open_unix_connection", side_effect=AssertionError("unexpected IPC")))

    async def observe(self):
        await self.bot.observe(self.store.dialog(TID), False, bot.now())

    def button(self, action):
        card, = self.inbox.cards.values()
        _, rows = card.format()
        return next(key for row in rows for _, key in row if key.endswith(":" + action))

    async def tap(self, data, topic=TOPIC, mid=MID, user=OWNER, author=BOT):
        query = {"id": "query", "from": {"id": user}, "data": data,
                 "message": message(topic=topic, mid=mid, user=author)}
        await self.bot.handle({"callback_query": query})

    async def text(self, value, **extra):
        await self.bot.handle({"message": message(mid=100, text=value, **extra)})

    async def prepare(self):
        await self.observe()
        await self.tap(self.button("1"))
        await self.tap(self.button("text"))
        await self.text('  Сравнить "до"\nи после  ')
        return self.button("send")

    def finish_turn(self):
        self.sessions.return_value = {}
        self.turn["status"] = "completed"
        self.turn["items"].append({"type": "agentMessage", "id": "final",
                                   "phase": "final_answer", "text": "Готово"})

    async def finish_while_typing(self, reply=False):
        await self.observe()
        await self.tap(self.button("1"))
        self.tg.send.return_value = MID + 1
        await self.tap(self.button("text"))
        self.finish_turn()
        self.tg.send.return_value = MID + 2
        await self.observe()
        self.tg.send.return_value = MID + 3
        extra = {"reply_to_message": message(user=BOT, mid=MID + 1)} if reply else {}
        await self.text("Проверить синхронизацию", **extra)
        self.assertFalse(self.bot.drafts)
        card, = self.inbox.cards.values()
        self.assertEqual(card.answers, ["Второй", "Проверить синхронизацию"])
        self.assertRegex(str(card.format()[1]), "очеред|следующ")
        self.codex.enqueue.assert_not_awaited()
        return self.button("send"), card.mid

    async def test_reply_to_separate_prompt_keeps_context_after_completion(self):
        send, mid = await self.finish_while_typing(reply=True)
        with patch("bot.ensure_loaded", return_value="resumed"):
            await self.tap(send, mid=mid)
            await self.tap(send, mid=mid)
        self.codex.enqueue.assert_awaited_once()
        thread, text = self.codex.enqueue.await_args.args
        self.assertEqual(thread, TID)
        for value in (FIELDS[0]["title"], "Второй", FIELDS[1]["title"], "Проверить синхронизацию"):
            self.assertIn(value, text)
        self.assertNotIn(q.OPEN, text)
        self.rpc.assert_not_awaited()

    async def test_plain_late_reply_can_be_cancelled(self):
        send, mid = await self.finish_while_typing()
        await self.tap(self.button("cancel"), mid=mid)
        await self.tap(send, mid=mid)
        self.codex.enqueue.assert_not_awaited()
        self.rpc.assert_not_awaited()

    async def test_expired_custom_prompt_never_becomes_a_queued_task(self):
        await self.observe()
        await self.tap(self.button("1"))
        self.tg.send.return_value = MID + 1
        await self.tap(self.button("text"))
        self.bot.clear_pending()
        self.bot = bot.Bot(self.tg, self.codex, self.store)
        for mid in (MID, MID + 1):
            await self.text("late", reply_to_message=message(user=BOT, mid=mid))
            self.assertIn("не отправлен", self.tg.send.await_args.args[1])
        self.codex.enqueue.assert_not_awaited()
        await self.text("regular", reply_to_message=message(user=BOT, mid=MID + 2))
        self.codex.enqueue.assert_awaited_once_with(TID, "regular")

    async def test_completion_after_review_needs_fresh_confirmation(self):
        original = await self.prepare()
        self.finish_turn()
        await self.tap(original)
        card, = self.inbox.cards.values()
        confirm = self.button("send")
        self.assertNotEqual(confirm, original)
        self.assertRegex(str(card.format()[1]), "очеред|следующ")
        await self.tap(original)
        await self.tap(original, mid=card.mid)
        self.codex.enqueue.assert_not_awaited()
        with patch("bot.ensure_loaded", return_value="resumed"):
            await self.tap(confirm, mid=card.mid)
            await self.tap(confirm, mid=card.mid)
        self.codex.enqueue.assert_awaited_once()
        self.rpc.assert_not_awaited()

    async def test_new_turn_invalidates_late_reply(self):
        send, mid = await self.finish_while_typing()
        self.codex.turns.return_value = {"data": [dict(self.turn, id="next"), self.turn]}
        await self.tap(send, mid=mid)
        self.assertFalse(self.inbox.cards)
        self.codex.enqueue.assert_not_awaited()
        self.rpc.assert_not_awaited()

    async def test_long_options_use_numbers_and_keep_full_answers(self):
        long_text = "Установить библиотеку в окружение проекта без внешних команд"
        options = ["Да", long_text, "Написать [другой] ответ"]
        field = {"title": "Как поступить?", "options": options, "descriptions": {"Да": "Сразу"}}
        card = q.Card(TID, TURN, [field], BINDING)
        await self.inbox.show(card)
        text, rows = card.format()
        rendered = format_parts(text)[0][0]
        for i, option in enumerate(options, 1):
            self.assertIn(f"{i}.  {option}", rendered)
        self.assertIn("Сразу", rendered)
        self.assertEqual([[label for label, key in row] for row in rows[:2]],
                         [["Вариант 1", "Вариант 2"], ["Вариант 3"]])
        self.assertEqual(rows[-1][0][1], self.button("text"))
        await self.tap(rows[0][1][1])
        self.assertEqual(card.answers, [long_text])
        self.assertIn(long_text, self.tg.panel.await_args.args[1])

    def test_short_options_stay_readable_and_wide_options_use_numbers(self):
        for option in ("Первая строка\nВторая строка", "漢" * 12, "🙂" * 12):
            self.assertTrue(q.long_option(option))
        card = q.Card(TID, TURN, [{"title": "Готово?", "options": ["Да", "Нет"]}])
        text, rows = card.format()
        self.assertNotIn("Да", text)
        self.assertEqual([row[0][0] for row in rows[:2]], ["1.  Да", "2.  Нет"])

    async def test_confirmation_and_live_id(self):
        send = await self.prepare()
        await self.observe()
        self.assertEqual(len(self.inbox.cards), 1)
        self.assertIn("Вопрос", self.tg.send.await_args_list[0].args[1])
        self.assertIn("Второй", self.tg.panel.await_args.args[1])
        self.assertIn("Сравнить", self.tg.panel.await_args.args[1])
        self.rpc.assert_not_awaited()
        self.codex.enqueue.assert_not_awaited()

        self.rpc.side_effect = [{"ok": True, "id": LIVE_ID}, {"ok": True}]
        await self.tap(send)
        await self.tap(send)
        self.assertEqual(self.rpc.await_count, 2)
        lookup, action = self.rpc.await_args_list
        self.assertEqual(lookup.args, (SOCK, {"op": "async-id", "threadId": TID, "turnId": TURN,
                                             "questions": FIELDS}))
        path, packet = action.args
        self.assertEqual(path, SOCK)
        self.assertEqual(packet["op"], "steer")
        self.assertEqual((packet["threadId"], packet["turnId"]), (TID, TURN))
        start, payload, end = packet["text"].split("\n")
        self.assertEqual((start, end), ("<send_user_message_question_reply>",
                                        "</send_user_message_question_reply>"))
        self.assertEqual(json.loads(payload), [
            {"questionItemId": '["request_user_input_async","call_example",0]',
             "question": "Какой вариант?", "answer": "Второй"},
            {"questionItemId": '["request_user_input_async","call_example",1]',
             "question": "Что проверить?", "answer": 'Сравнить "до"\nи после'}])
        self.codex.enqueue.assert_not_awaited()

    async def test_stale_and_wrong_bindings(self):
        await self.observe()
        key = self.button("0")
        card, = self.inbox.cards.values()
        for invalid in ({"user": 999}, {"author": 777}, {"topic": 20}, {"mid": MID + 1}):
            await self.tap(key, **invalid)
        await self.inbox.tap({"topic": TOPIC, "tid": "other"}, key, MID)
        self.assertEqual(card.answers, [])
        await self.tap(key)
        await self.tap(key)
        self.assertEqual(card.answers, ["Первый"])
        await self.text("Комментарий", reply_to_message=message(user=BOT))
        send = self.button("send")
        card.expires = 0
        await self.tap(send)
        self.bot.forget(TID, TOPIC)
        self.assertNotIn(card.key, self.inbox.cards)
        await self.tap(send)
        self.rpc.assert_not_awaited()
        self.codex.enqueue.assert_not_awaited()

    async def test_stale_turn_or_editor_never_enqueues(self):
        card = q.Card(TID, TURN, FIELDS, BINDING, answers=["Первый", "Текст"])
        for sessions in ({}, {TID: (SOCK, "next")}, {TID: (Path("/mock/other.sock"), TURN)}):
            self.sessions.return_value = sessions
            self.assertEqual(await card.deliver(self.bot), q.STALE)
        self.sessions.return_value = {TID: BINDING}
        self.codex.turns.return_value = {"data": [dict(self.turn, id="next")]}
        self.assertEqual(await card.deliver(self.bot), q.STALE)
        self.rpc.assert_not_awaited()
        self.codex.enqueue.assert_not_awaited()

    async def test_unavailable_call_id_does_not_send_a_legacy_id(self):
        send = await self.prepare()
        self.rpc.return_value = {"ok": False, "error": "stale"}
        await self.tap(send)
        self.rpc.assert_awaited_once()
        self.assertEqual(self.rpc.await_args.args[1]["op"], "async-id")
        self.assertIn(q.STALE, self.tg.panel.await_args.args[1])
        self.codex.enqueue.assert_not_awaited()

    async def test_unconfirmed_buttons_do_not_consume_a_choice(self):
        await self.observe()
        await self.tap(self.button("0"))
        await self.tap(self.button("reset"))
        await self.tap(self.button("1"))
        await self.text("Черновик", reply_to_message=message(user=BOT))
        send = self.button("send")
        for invalid in ({"topic": 20}, {"user": 999}, {"mid": MID + 1}):
            await self.tap(send, **invalid)
        self.assertEqual(self.button("send"), send)
        await self.tap(self.button("cancel"))
        await self.tap(send)
        self.rpc.assert_not_awaited()
        self.codex.enqueue.assert_not_awaited()

    async def test_no_automatic_fallback_or_replay(self):
        send = await self.prepare()

        async def unconfirmed(path, packet):
            if packet["op"] == "async-id":
                return {"ok": True, "id": LIVE_ID}
            self.finish_turn()
            raise TimeoutError()

        self.rpc.side_effect = unconfirmed
        await self.tap(send)
        self.assertIn(q.UNKNOWN, self.tg.panel.await_args.args[1])
        self.assertFalse(self.inbox.cards)
        await self.tap(send)
        self.assertEqual(self.rpc.await_count, 2)
        self.codex.enqueue.assert_not_awaited()

    async def test_explicit_queue_button_only(self):
        self.sessions.return_value = {}
        self.turn["status"] = "completed"
        send = await self.prepare()
        self.assertIn("очеред", str(self.tg.panel.await_args.args[2]))
        self.codex.enqueue.assert_not_awaited()
        with patch("bot.ensure_loaded", AsyncMock(return_value="resumed")) as load:
            await self.tap(send)
            await self.tap(send)
            load.assert_awaited_once_with(TID)
        self.codex.enqueue.assert_awaited_once()
        thread, text = self.codex.enqueue.await_args.args
        self.assertEqual(thread, TID)
        self.assertIn("Второй", text)
        self.assertIn("Сравнить", text)
        self.rpc.assert_not_awaited()

    async def test_answered_in_editor_before_confirmation(self):
        send = await self.prepare()
        reply = q.structured_reply(LIVE_ID, FIELDS, ["Первый", "Уже проверено"])
        for kind, field in (("userMessage", "content"), ("steeringUserMessage", "input")):
            item = {"type": kind, "status": "accepted", field: [{"type": "text", "text": reply}]}
            self.assertFalse(q.pending(dict(self.turn, items=self.turn["items"] + [item]), FIELDS))
        self.turn["items"].append(item)
        self.finish_turn()
        await self.tap(send)
        self.assertIn(q.STALE, self.tg.panel.await_args.args[1])
        self.assertFalse(self.inbox.cards)
        self.rpc.assert_not_awaited()
        self.codex.enqueue.assert_not_awaited()

    async def test_blocking_question_with_options_and_text(self):
        raw = request_input()
        self.rpc.return_value = {"pending": [raw]}
        await self.inbox.poll()
        await self.inbox.poll()
        self.tg.send.assert_awaited_once()
        self.assertIn("ждёт ответа", self.tg.send.await_args.args[1])
        self.assertIn("Сделайте снимок", self.tg.send.await_args.args[1])
        self.rpc.reset_mock()
        await self.text("Не вариант", reply_to_message=message(user=BOT))
        card, = self.inbox.cards.values()
        self.assertEqual(card.answers, [])
        await self.tap(self.button("0"))
        await self.text("Подробности", reply_to_message=message(user=BOT))
        self.rpc.assert_not_awaited()
        self.rpc.return_value = {"ok": True}
        send = self.button("send")
        await self.tap(send)
        await self.tap(send)
        self.rpc.assert_awaited_once_with(SOCK, {
            "op": "answer", "key": raw["key"], "threadId": TID, "turnId": TURN,
            "answers": {"choice": "Вручную", "note": "Подробности"}})
        self.codex.enqueue.assert_not_awaited()

    async def test_secret_question_suppresses_entire_batch(self):
        raw = request_input()
        raw["questions"][1]["isSecret"] = True
        self.rpc.return_value = {"pending": [raw]}
        await self.inbox.poll()
        del raw["questions"][1]["isSecret"]
        await self.inbox.poll()
        self.assertFalse(self.inbox.cards)
        self.tg.send.assert_not_awaited()
        self.tg.panel.assert_not_awaited()
        self.codex.enqueue.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

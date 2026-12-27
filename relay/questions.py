"""Private question cards. Never turn permissions, credentials or tools into buttons."""
import json
import secrets
import time
import unicodedata
from dataclasses import dataclass, field

from relay.codex_link import STATE, Rejected, active_sessions, live_action, request
from relay.formatting import literal
from relay.i18n import tr
from relay.storage import safe
from relay.ui import CONTROLS, shorten

OPEN = "<send_user_message_question_reply>"
CLOSE = "</send_user_message_question_reply>"
STALE = "Вопрос уже закрыт или задача сменилась. Ответ не отправлен."
UNKNOWN = "Нет подтверждения доставки. Проверьте диалог в VS Code перед повтором."


def stale():
    return tr(STALE, "The question has closed or the task has changed. Your reply wasn’t sent.")


def unknown():
    return tr(UNKNOWN, "Delivery wasn’t confirmed. Check the chat in VS Code before trying again.")


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def long_option(text):
    # Telegram buttons are single-line. Reserve room for the number and padding.
    return (len(text.splitlines()) > 1 or
            sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text) > 22)


def structured_reply(item_id, questions, answers):
    result = [{"questionItemId": encoded(["request_user_input_async", item_id, i]),
               "question": q["title"], "answer": answers[i]} for i, q in enumerate(questions)]
    return OPEN + "\n" + encoded(result) + "\n" + CLOSE


def pending(turn, questions):
    """Legacy history rewrites the IDs. Match the questions and later replies by title."""
    for item in reversed(turn["items"]):
        if item.get("type") == "agentMessage" and item.get("questions") == questions:
            return True
        if item.get("type") not in ("userMessage", "steeringUserMessage"):
            continue
        if (item.get("type") == "steeringUserMessage" and item.get("status") != "accepted"
                and not item.get("steerAcknowledged")):
            continue
        for part in item.get("content") or item.get("input") or []:
            text = part.get("text", "").strip()
            if text.startswith(OPEN) and text.endswith(CLOSE):
                try:
                    data = json.loads(text[len(OPEN):-len(CLOSE)])
                except ValueError:
                    continue
                for r in data if isinstance(data, list) else [data]:
                    if isinstance(r, dict) and any(r.get("question") == q["title"] for q in questions):
                        return False
    return False


@dataclass
class Card:
    tid: str
    turn: str
    questions: list
    binding: tuple | None = None
    rpc: str | None = None
    blocking: bool = False
    key: str = field(default_factory=lambda: secrets.token_hex(8))
    answers: list = field(default_factory=list)
    topic: int = 0
    mid: int = 0
    expires: float = field(default_factory=lambda: time.time() + 3600)
    event: str | None = None
    followup: bool = False

    def format(self):
        step = len(self.answers)
        prefix = f"q:{self.key}:{step}:"
        if step == len(self.questions):
            lines = [tr("**Проверить ответ**", "**Review your reply**")]
            for q, answer in zip(self.questions, self.answers):
                lines.extend(["", literal(shorten(safe(q["title"]), 180)),
                              "> " + literal(shorten(safe(answer), 320))])
            if self.followup:
                button = tr("Отправить в очередь", "Add to queue")
                lines += ["", tr("Задача уже завершилась. Можно отправить вопрос и ваш ответ следующим сообщением в этот диалог.",
                                 "The task has finished. You can send the question and your reply as the next message in this chat.")]
            elif self.binding:
                button = tr("Отправить ответ", "Send reply")
            else:
                button = tr("Отправить в очередь", "Add to queue")
                lines += ["", tr("Нет связи с активной задачей. Ответ пойдёт следующим сообщением.",
                                 "No connection to an active task. Your reply will be queued as the next message.")]
            return "\n".join(lines), [
                [(button, prefix + "send")],
                [(tr("Изменить", "Edit"), prefix + "reset"), (tr("Отмена", "Cancel"), prefix + "cancel")]]
        q = self.questions[step]
        title = (tr("🟠 **Codex ждёт ответа**", "🟠 **Codex is waiting for your reply**") if self.blocking
                 else tr("🟠 **Вопрос от Codex**", "🟠 **Question from Codex**"))
        if len(self.questions) > 1:
            title += f"   ·   {step + 1} {tr('из', 'of')} {len(self.questions)}"
        lines = [title, "", literal(safe(q["title"]))]
        rows = []
        options = [(option, safe(option)) for option in q.get("options") or []]
        numbered = any(long_option(value) for _, value in options)
        for i, (option, value) in enumerate(options):
            desc = (q.get("descriptions") or {}).get(option)
            if desc or numbered:
                lines += ["", f"**{i+1}.**  " + literal(value)]
                if desc:
                    lines.append(literal(safe(desc)))
            if numbered:
                if i % 2 == 0:
                    rows.append([])
                rows[-1].append((tr(f"Вариант {i+1}", f"Option {i+1}"), prefix + str(i)))
            else:
                rows.append([(f"{i+1}.  " + " ".join(value.split()), prefix + str(i))])
        if q.get("free", True):
            rows.append([(tr("✎ Свой ответ", "✎ Write a reply"), prefix + "text")])
        if step:
            rows.append([(tr("‹ Сначала", "‹ Start over"), prefix + "reset")])
        return "\n".join(lines), rows

    async def pending_turn(self, bot):
        turns = (await bot.codex.turns(self.tid))["data"]
        if turns and turns[0]["id"] == self.turn and pending(turns[0], self.questions):
            return turns[0]

    async def can_follow_up(self, bot):
        if self.rpc or self.blocking or not self.binding or self.followup:
            return False
        try:
            turn = await self.pending_turn(bot)
            return (turn is not None and turn.get("status") == "completed"
                    and self.tid not in await active_sessions())
        except (OSError, Rejected, ValueError, KeyError):
            return False

    async def deliver(self, bot):
        codex = bot.codex
        if self.rpc:
            packet = {"op": "answer", "key": self.rpc, "threadId": self.tid, "turnId": self.turn,
                      "answers": {q["id"]: answer for q, answer in zip(self.questions, self.answers)}}
            result = await request(self.binding[0], packet)
            return tr("✓ Ответ передан в Codex.", "✓ Reply sent to Codex.") if result.get("ok") else stale()
        turn = await self.pending_turn(bot)
        if not turn:
            return stale()
        current = (await active_sessions()).get(self.tid)
        if self.followup:
            if current or turn.get("status") != "completed":
                return stale()
        elif current != self.binding or (self.binding and turn.get("status") == "completed"):
            return stale()
        if self.followup or not self.binding:
            # This route is offered only by a separate, explicitly labelled queue button.
            # This text goes to the model. Changing UI language must not change its input.
            text = "\n".join(f"Ответ на вопрос «{q['title']}» — {a}"
                             for q, a in zip(self.questions, self.answers))
            submitted = await codex.enqueue(self.tid, text)
            return tr("✓ Ответ добавлен в очередь. ", "✓ Reply queued. ") + await bot.load_dialog(self.tid, submitted)
        live = await request(self.binding[0], {"op": "async-id", "threadId": self.tid,
                                               "turnId": self.turn, "questions": self.questions})
        if not live.get("ok") or not live.get("id"):
            return stale()
        reply = structured_reply(live["id"], self.questions, self.answers)
        if len(reply) > 4096:
            return tr("Ответ слишком длинный. Ответьте в VS Code.", "Reply too long. Please reply in VS Code.")
        status = await live_action(self.binding, "steer", self.tid, reply)
        return {"ok": tr("✓ Codex принял ответ.", "✓ Codex accepted your reply."),
                "timeout": unknown()}.get(status, stale())


class Inbox:
    def __init__(self, bot):
        self.bot = bot
        self.cards = {}
        self.typing = {}
        self.reopen = set()
        self.reopen_until = 0

    def reset_session(self):
        # Retain only delivery IDs. The next scan must still find a pending question.
        self.reopen.update((c.tid, c.event) for c in self.cards.values() if c.event)
        self.reopen_until = time.time() + 3600
        self.cards.clear()
        self.typing.clear()

    def forget(self, topic):
        self.typing.pop(topic, None)
        self.cards = {k: c for k, c in self.cards.items() if c.topic != topic}

    async def show(self, card, reply=None):
        card.topic, card.mid = await self.bot.post(card.tid, *card.format(), reply=reply)
        self.reopen.discard((card.tid, card.event))
        self.bot.s.mark_form(card.tid, card.topic, card.mid)
        self.cards[card.key] = card
        return card.topic, card.mid, int(time.time()), False

    async def history(self, tid, turn, questions, event, reply=None):
        if not pending(turn, questions):
            return
        binding = (await active_sessions()).get(tid)
        if binding and binding[1] != turn["id"]:
            return
        return await self.show(Card(tid, turn["id"], questions, binding, event=event), reply)

    async def poll(self):
        if self.reopen and time.time() >= self.reopen_until:
            self.reopen.clear()
        for key, card in list(self.cards.items()):
            if card.expires <= time.time():
                self.cards.pop(key, None)
        for topic, (key, deadline, _) in list(self.typing.items()):
            if deadline <= time.time() or key not in self.cards:
                self.typing.pop(topic, None)
        store = self.bot.s
        if not store.get("relay", True):
            return
        for path in (STATE / "bridge").glob("*.sock"):
            try:
                payload = await request(path, {"op": "questions"})
            except (OSError, ValueError):
                continue
            for raw in payload.get("pending", []):
                tid, turn = raw["threadId"], raw["turnId"]
                key = "rpc:" + raw["key"]
                row = store.dialog(tid)
                if (not row or row["muted"] or not raw["questions"]
                        or (store.seen(tid, key) and (tid, key) not in self.reopen)
                        or any(q.get("isSecret") is not False for q in raw["questions"])):
                    continue
                fields = []
                for q in raw["questions"]:
                    choices = q.get("options") or []
                    fields.append({"id": q["id"], "title": q["question"], "free": q["isOther"] or not choices,
                                       "options": [o["label"] for o in choices],
                                       "descriptions": {o["label"]: o["description"] for o in choices}})
                card = Card(tid, turn, fields, (path, turn), raw["key"], raw["isBlocking"], event=key)
                store.mark(tid, key, await self.show(card))

    async def offer_followup(self, card):
        # A double tap on a live reply must never confirm a new task.
        self.cards.pop(card.key, None)
        card.key = secrets.token_hex(8)
        card.followup = True
        self.cards[card.key] = card
        card.mid = await self.bot.tg.panel(card.topic, *card.format())
        self.bot.s.mark_form(card.tid, card.topic, card.mid)

    async def edit(self, card):
        self.typing.pop(card.topic, None)
        if len(card.answers) == len(card.questions) and await card.can_follow_up(self.bot):
            await self.offer_followup(card)
        else:
            card.mid = await self.bot.tg.panel(card.topic, *card.format(), card.mid)
            self.bot.s.mark_form(card.tid, card.topic, card.mid)

    async def tap(self, row, data, mid):
        fields = data.split(":", 3)
        if len(fields) != 4:
            return
        _, key, step, op = fields
        card = self.cards.get(key)
        topic = row["topic"]
        if (not card or card.expires <= time.time() or row["tid"] != card.tid or card.topic != topic
                or card.mid != mid or str(len(card.answers)) != step):
            await self.bot.tg.send(topic, tr("Эта кнопка устарела. Проверьте последний вопрос.",
                                             "This button has expired. Check the latest question."), CONTROLS, True)
            return
        if op == "reset":
            self.cards.pop(key, None)
            card.key = secrets.token_hex(8)
            self.cards[card.key] = card
            card.answers.clear()
        elif op == "cancel":
            self.cards.pop(key, None)
            self.typing.pop(topic, None)
            await self.bot.tg.panel(topic, tr("**Ответ отменён**\n\nМожно ответить в VS Code.",
                                              "**Reply canceled**\n\nYou can reply in VS Code."), CONTROLS, mid)
            return
        elif len(card.answers) == len(card.questions):
            if op != "send":
                return
            self.cards.pop(key, None)
            try:
                result = await card.deliver(self.bot)
            except (OSError, Rejected, ValueError, KeyError):
                result = unknown()
            if result == stale() and await card.can_follow_up(self.bot):
                await self.offer_followup(card)
                return
            summary = "\n\n".join(literal(shorten(safe(q["title"]), 180)) + "\n> " + literal(shorten(safe(a), 320))
                                     for q, a in zip(card.questions, card.answers))
            await self.bot.tg.panel(topic, "**" + result + "**\n\n" + summary, CONTROLS, card.mid)
            return
        else:
            q = card.questions[len(card.answers)]
            opts = q.get("options") or []
            if op == "text" and q.get("free", True):
                prompt = tr("**Свой ответ**\n\nПришлите текст сюда в течение 10 минут. Перед отправкой вы сможете его проверить.",
                            "**Write a reply**\n\nSend your text here within 10 minutes. You can review it before sending.")
                if card.binding and not card.rpc:
                    prompt += tr("\n\nЗадача продолжает выполняться. Если она завершится, можно будет отправить ответ следом.",
                                 "\n\nThe task is still running. If it finishes, you can send your reply as a follow-up.")
                prompt_id = await self.bot.tg.send(topic, prompt, quiet=True)
                self.bot.s.mark_form(card.tid, topic, prompt_id)
                deadline = time.time() + 600
                card.expires = max(card.expires, deadline)
                self.typing[topic] = (key, deadline, prompt_id)
                return
            if not op.isdecimal() or int(op) >= len(opts):
                return
            card.answers.append(opts[int(op)])
        await self.edit(card)

    async def text(self, row, msg):
        topic = row["topic"]
        target = self.typing.get(topic)
        reply = msg.get("reply_to_message") or {}
        card = None
        if reply and reply.get("from", {}).get("id") != self.bot.tg.bot_id:
            return False
        if target and target[1] > time.time() and (not reply or reply.get("message_id") == target[2]):
            card = self.cards.get(target[0])
        elif reply:
            card = next((c for c in self.cards.values() if c.topic == topic and
                         c.mid == reply.get("message_id")), None)
        if not card or card.tid != row["tid"] or card.topic != topic or card.expires <= time.time():
            if reply and self.bot.s.was_form(row["tid"], topic, reply.get("message_id")):
                await self.bot.tg.send(topic, tr("Это приглашение устарело. Ответ не отправлен. Проверьте последний вопрос или начните новый диалог через /new.",
                                                 "This prompt expired. Your reply was not sent. Check the latest question or start a new chat with /new."), quiet=True)
                return True
            return False
        step = len(card.answers)
        if (step >= len(card.questions) or not card.questions[step].get("free", True)
                or msg["date"] < time.time() - 600 or not msg["text"].strip()):
            await self.bot.tg.send(topic, tr("Выберите вариант под вопросом.",
                                             "Choose an option below the question."), quiet=True)
            return True
        card.answers.append(msg["text"].strip())
        await self.edit(card)
        return True

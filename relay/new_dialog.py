"""Model and effort selection, scoped to one private topic and VS Code process."""
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from relay import attachments
from relay.codex_link import Rejected, project_sources, project_window, request
from relay.formatting import literal
from relay.i18n import tr
from relay.storage import name, preview_title, safe
from relay.telegram_api import ApiError
from relay.ui import CONTROLS, label, shorten

PAGE_SIZE = 9
TTL = 600
RESTART = ("Откройте исходный диалог в VS Code. Если вы только что обновили бота, "
           "перезагрузите окно редактора через Developer: Reload Window.")
EXPIRED = "Выбор устарел. Нажмите «Новый диалог» ещё раз."
UNCONFIRMED = "Запуск не подтверждён. Перед повтором проверьте список диалогов в VS Code."
EFFORTS = {
    "none": "Без рассуждения", "minimal": "Минимальный", "low": "Низкий",
    "medium": "Средний", "high": "Высокий", "xhigh": "Очень высокий",
    "max": "Максимальный", "persistent": "Длительный",
}


def restart_hint():
    return tr(RESTART, "Open the original chat in VS Code. If you just updated the bot, "
                       "run Developer: Reload Window in VS Code.")


def expired():
    return tr(EXPIRED, "This selection has expired. Tap “New chat” again.")


def unconfirmed():
    return tr(UNCONFIRMED, "Couldn’t confirm that the chat started. Check your chats in VS Code before retrying.")


def level(value):
    if value == "ultra":
        return "Ultra"
    label = EFFORTS.get(value)
    if not label:
        return value
    english = {"none": "No reasoning", "xhigh": "Extra high", "max": "Maximum"}
    return tr(f"{label} · {value}", english.get(value, value.capitalize()))


@dataclass
class Picker:
    tid: str
    window: Path | None
    models: list
    expires: float = field(default_factory=lambda: time.time() + TTL)
    mid: int | None = None
    model: dict | None = None
    effort: str | None = None
    text: str = ""
    page: int = 0
    actions: dict = field(default_factory=dict)
    projects: dict | None = None
    cwd: str = ""
    saved: dict | None = None
    notice: str = ""
    created_tid: str | None = None
    edit_model: bool = False
    current: str = ""
    files: list = field(default_factory=list, repr=False)

    @property
    def has_input(self):
        return bool(self.text.strip() or self.files)

    def preview_name(self):
        title = preview_title(self.text)
        if not title and self.files:
            title = preview_title(attachments.describe(self.files[0])) or tr("Вложение", "Attachment")
        return title

    def selection(self):
        return f"**{literal(self.model['displayName'])}**   ·   {literal(level(self.effort))}"

    async def render(self, tg, topic):
        # A fresh set per view makes forward, back and double-tap callbacks one-shot.
        nonce = secrets.token_hex(7)
        actions = {}
        scope = "preset" if self.projects is not None else "pick"

        def button(label, op, value=None):
            data = f"{scope}:{nonce}:{op}:{len(actions)}"
            actions[data] = (op, value)
            return label, data

        rows = []
        cancel = tr("Отмена", "Cancel")
        if self.projects is not None and not self.cwd:
            text = tr("**Выберите проект VS Code**", "**Choose a VS Code project**")
            if self.saved:
                summary = " · ".join(self.saved[k] for k in ("cwd", "model", "effort") if self.saved.get(k))
                text += "\n\n" + tr("Сохранено — ", "Saved — ") + literal(safe(summary))
            if not self.projects:
                text += "\n\n" + tr("Откройте диалог нужного проекта в VS Code и нажмите «Обновить».",
                                     "Open a chat in the project in VS Code, then tap Refresh.")
            start = self.page * PAGE_SIZE
            for i, cwd in enumerate(list(self.projects)[start:start+PAGE_SIZE], start + 1):
                text += f"\n\n{i}. " + literal(shorten(safe(cwd), 180))
                rows.append([button(f"{i}. " + shorten(safe(Path(cwd).name or cwd), 30), "project", cwd)])
            nav = []
            if self.page:
                nav.append(button(tr("‹ Назад", "‹ Back"), "page", self.page - 1))
            if start + PAGE_SIZE < len(self.projects):
                nav.append(button(tr("Ещё ›", "More ›"), "page", self.page + 1))
            if nav:
                rows.append(nav)
            rows.append([button(tr("Обновить", "Refresh"), "refresh"), button(cancel, "cancel")])
        elif not self.model:
            text = tr("**Новый диалог**   ·   1 из 3\n\nВыберите модель",
                      "**New chat**   ·   1 of 3\n\nChoose a model")
            start = self.page * PAGE_SIZE
            for m in self.models[start:start+PAGE_SIZE]:
                rows.append([button(shorten(m["displayName"], 48), "model", m)])
            nav = []
            if self.page:
                nav.append(button(tr("‹ Назад", "‹ Back"), "page", self.page - 1))
            if start + PAGE_SIZE < len(self.models):
                nav.append(button(tr("Ещё ›", "More ›"), "page", self.page + 1))
            if nav:
                rows.append(nav)
            rows.append([button(cancel, "cancel")])
        elif not self.effort:
            text = (tr("**Новый диалог**   ·   2 из 3", "**New chat**   ·   2 of 3")
                    + "\n\n" + literal(self.model["displayName"])
                    + "\n" + tr("Выберите силу размышления", "Choose the reasoning effort"))
            for effort in self.model["efforts"]:
                mark = "  ★" if self.model["defaultEffort"] == effort else ""
                rows.append([button(level(effort) + mark, "level", effort)])
            if self.model["defaultEffort"]:
                text += "\n\n★ " + tr("По умолчанию в Codex", "Codex default")
            rows.append([button(tr("‹ Модель", "‹ Model"), "models"), button(cancel, "cancel")])
        else:
            title = (tr("**Подтвердите запуск**", "**Confirm new chat**") if self.has_input
                     else tr("**Новый диалог**   ·   3 из 3", "**New chat**   ·   3 of 3"))
            text = title + "\n\n" + self.selection() + "\n" + tr("Только чтение", "Read-only")
            if self.edit_model:
                text = self.selection() + "\n\n" + tr(
                    "Изменения вступят в силу со следующего запроса, включая ожидающие в очереди. Текущий ответ продолжится.",
                    "Changes take effect on the next request, including queued messages. The current response will continue.")
                rows.append([button(tr("Применить", "Apply"), "apply")])
            elif self.projects is not None and not self.has_input:
                text = tr("**Новые диалоги из «Все»**", "**New chats from All**") + "\n\n" + self.selection()
                text += "\n\n" + tr("Перед запуском можно будет изменить выбор для одного диалога.",
                                    "You can change these defaults for an individual chat before starting it.")
                rows.append([button(tr("Сохранить", "Save"), "save")])
            elif self.has_input:
                if self.text:
                    text += "\n\n> " + literal(shorten(safe(self.text), 320))
                if self.files:
                    text += "\n\n" + "\n".join("📎 " + literal(shorten(safe(attachments.describe(msg)), 80))
                                                for msg in self.files)
                rows.append([button(tr("Создать и запустить", "Create and start"), "run")])
            else:
                text += "\n\n" + tr("Нажмите «Ответить» на это сообщение и пришлите задачу, фото или файл.",
                                  "Tap “Reply” on this message and send a task, photo or file.")
            rows.append([button(tr("Модель", "Model"), "models"), button(tr("Уровень", "Effort"), "levels")])
            rows.append([button(cancel, "cancel")])
        if self.edit_model:
            header = tr("**Модель и уровень**", "**Model and effort**")
            if self.current:
                header += "\n" + tr("Сейчас — ", "Current — ") + literal(self.current)
            text = header + "\n\n" + (text.partition("\n\n")[2] if not self.effort else text)
        if self.projects is not None:
            if self.cwd:
                text += "\n\n" + tr("Локально · ", "Local · ") + literal(safe(self.cwd))
                if self.has_input and not self.saved and self.effort:
                    text += tr("\nПосле запуска эта папка станет основной.", "\nStarting this chat saves this folder as the default.")
                rows.insert(-1, [button(tr("Изменить проект", "Change project"), "projects")])
            if self.saved and not self.has_input:
                rows.insert(-1, [button(tr("Сбросить выбор", "Clear defaults"), "clear")])
            if self.notice:
                text = self.notice + "\n\n" + text
        self.mid = await tg.panel(topic, text, rows, self.mid)
        self.actions = actions

    async def launch(self, inputs=None):
        if self.files and not inputs:
            return expired()
        if await project_window(self.tid) != self.window:
            return tr("Окно проекта сменилось. ", "The project window changed. ") + expired()
        packet = {"op": "new", "threadId": self.tid, "model": self.model["model"],
                  "effort": self.effort, "text": self.text}
        if inputs:
            packet["attachments"] = inputs
            packet["text"] = self.text.strip()
        try:
            result = await request(self.window, packet)
        except (OSError, ValueError):
            return unconfirmed()
        if result.get("ok") and isinstance(result.get("threadId"), str) and result["threadId"]:
            self.created_tid = result["threadId"]
            if self.projects is not None:
                return tr("✓ **Диалог запущен в этой теме**", "✓ **Chat started in this topic**") + "\n\n" + self.selection()
            return (tr("✓ **Диалог запущен**", "✓ **Chat started**") + "\n\n" + self.selection()
                    + "\n" + tr("Ответ появится в отдельной теме.", "The reply will appear in a separate topic."))
        if result.get("error") in ("unavailable", "mismatch", "catalog"):
            return tr("Codex не подтвердил модель и уровень. Задача не отправлена. Обновите выбор.",
                      "Codex couldn’t confirm the model and reasoning effort. Your task wasn’t sent. Choose again.")
        return unconfirmed()


async def show(bot, topic, form):
    await form.render(bot.tg, topic)
    bot.s.mark_form(form.tid, topic, form.mid)


async def available_projects(bot):
    try:
        return await project_sources(bot.codex)
    except (OSError, Rejected, ValueError, KeyError):
        return {}


async def choose_project(form, cwd):
    tid, window = form.projects[cwd]
    try:
        result = await request(window, {"op": "models", "threadId": tid})
    except (OSError, ValueError):
        result = {}
    if not result.get("ok") or not result.get("models"):
        form.notice = tr("Модели недоступны. Проверьте проект и обновите список.",
                         "Models unavailable. Check the project and refresh the list.")
        return
    form.cwd, form.tid, form.window = cwd, tid, window
    form.models, form.page = result["models"], 0
    if form.saved and form.saved.get("model") and form.saved["cwd"] == cwd:
        for model in form.models:
            if model["model"] == form.saved["model"] and form.saved["effort"] in model["efforts"]:
                form.model, form.effort = model, form.saved["effort"]
                break
        else:
            form.notice = tr("Сохранённые параметры недоступны. Выберите модель и уровень.",
                             "The saved settings are unavailable. Choose a model and effort.")
    elif form.has_input and (not form.saved or not form.saved.get("model")):
        for model in form.models:
            if model.get("isDefault") and model.get("defaultEffort") in model["efforts"]:
                form.model, form.effort = model, model["defaultEffort"]
                break


async def render_preset(bot, topic, form):
    await form.render(bot.tg, topic)
    bot.s.mark_form("preset", topic, form.mid)
    bot.presets[topic] = form


async def begin_preset(bot, topic, text="", *, files=None):
    previous = bot.presets.get(topic)
    if previous and previous.has_input and previous.expires > time.time():
        await bot.tg.send(topic, tr("Сначала подтвердите или отмените первый запуск. Новое сообщение не отправлено.",
                                    "Confirm or cancel the pending chat first. The new message was not sent."), quiet=True)
        return
    saved = bot.s.get("topic_preset")
    form = Picker("", None, [], text=text, projects=await available_projects(bot), saved=saved,
                  files=attachments.references(files))
    if saved and saved["cwd"] in form.projects:
        await choose_project(form, saved["cwd"])
    elif saved:
        form.notice = tr("Сохранённый проект недоступен. Откройте его в VS Code или выберите другой.",
                         "The saved project is unavailable. Open it in VS Code or choose another.")
    elif form.has_input and len(form.projects) == 1:
        await choose_project(form, next(iter(form.projects)))
    elif form.has_input:
        form.notice = tr("Тема пока не связана с диалогом. Первое сообщение сохранено на 10 минут.",
                         "No chat is linked to this topic yet. Your first message is held for 10 minutes.")
    await render_preset(bot, topic, form)


async def launch_confirmed(bot, topic, form):
    inputs = None
    if form.files:
        # The confirmation has already been consumed. Never hold the topic
        # lock during a file transfer, or retry a launch on a lost response.
        if (form.text.lstrip().startswith("/") or form.expires <= time.time()
                or (form.projects is not None and not bot.unlinked_topic(topic))):
            return expired()
        if await project_window(form.tid) != form.window:
            return tr("Окно проекта сменилось. ", "The project window changed. ") + expired()
        try:
            if (await request(form.window, {"op": "list"})).get("canAttachments") is not True:
                return tr("Для вложений выполните Developer: Reload Window в VS Code и отправьте файлы ещё раз.",
                          "To use attachments, run Developer: Reload Window in VS Code and resend the files.")
            inputs = await attachments.download(bot.tg, form.files)
        except attachments.AttachmentError as exc:
            return literal(safe(str(exc)))
        except (OSError, ValueError, ApiError):
            return tr("Не удалось подготовить вложения. Диалог не создан.",
                      "Could not prepare the attachments. No chat was created.")
        if form.expires <= time.time():
            return expired()
    if form.projects is not None:
        return await launch_in_topic(bot, topic, form, inputs)
    if form.files:
        bound = bot.s.find(topic=topic)
        if not bound or bound["tid"] != form.tid:
            return expired()
    status = await form.launch(inputs)
    if form.files and form.created_tid and form.created_tid != form.tid:
        bot.s.put("telegram_title:" + form.created_tid, form.preview_name())
    return status


async def launch_in_topic(bot, topic, form, inputs=None):
    # post() reads the binding under the same lock. Even an immediate reply goes to this topic.
    async with bot.topic_lock:
        if (not bot.unlinked_topic(topic) or form.expires <= time.time() or not form.has_input
                or form.text.lstrip().startswith("/")):
            return expired()
        status = await form.launch(inputs)
        tid = form.created_tid
        if not tid:
            return status
        if tid == form.tid:
            return unconfirmed()
        thread = {"id": tid, "cwd": form.cwd}
        provisional = name(thread)
        bot.s.remember(tid, provisional, 0)
        bound = bot.s.db.execute("UPDATE dialogs SET topic=? WHERE tid=? AND topic IS NULL AND muted=0",
                                 (topic, tid))
        if bound.rowcount != 1:
            return unconfirmed()
        fallback = form.preview_name()
        if fallback:
            bot.s.put("telegram_title:" + tid, fallback)
            # A concurrent scan may already have saved a real editor title.
            bot.s.db.execute("UPDATE dialogs SET title=? WHERE tid=? AND title=?",
                             (name(thread, fallback=fallback), tid, provisional))
        if not form.saved and not bot.s.get("topic_preset"):
            bot.s.put("topic_preset", {"cwd": form.cwd})
        bot.s.touch(tid)
        bot.watch[tid] = int(time.time()) + 90
        title = label(bot.s.dialog(tid))
        try:
            await bot.tg.rename(topic, title)
            bot.s.put("label:" + str(topic), title)
        except (ApiError, OSError):
            pass  # The regular name refresh will retry.
        await bot.trim()
        return status


async def preset_tap(bot, topic, data, mid):
    form = bot.presets.get(topic)
    if not form or form.expires <= time.time() or form.mid != mid or data not in form.actions:
        await bot.tg.send(topic, tr("Выбор устарел. Проверьте тему перед повтором.",
                                    "Selection expired. Check the topic before retrying."), quiet=True)
        return
    op, value = form.actions[data]
    form.actions.clear()
    form.notice = ""
    if op in ("cancel", "run", "save", "clear"):
        bot.presets.pop(topic, None)
        if op == "run":
            status = await launch_confirmed(bot, topic, form)
        elif op == "save":
            bot.s.put("topic_preset", {"cwd": form.cwd, "model": form.model["model"], "effort": form.effort})
            status = tr("✓ Настройки новых диалогов сохранены.", "✓ New chat defaults saved.")
        elif op == "clear":
            bot.s.put("topic_preset", None)
            status = tr("Настройки новых диалогов сброшены.", "New chat defaults cleared.")
        else:
            status = tr("Отменено.", "Canceled.")
        bound = bot.s.find(topic=topic)
        created = bound and bound["tid"] == form.created_tid
        rows = bot.quick.rows(form.created_tid) if created else []
        delivered = await bot.tg.panel(topic, status, rows, mid)
        if created:
            bot.quick.attach(form.created_tid, topic, delivered, rows)
        return
    if op in ("refresh", "projects"):
        form.projects = await available_projects(bot)
        form.cwd, form.page, form.model, form.effort = "", 0, None, None
    elif op == "project":
        await choose_project(form, value)
    elif op == "page":
        form.page = value
    elif op in ("models", "model"):
        form.model, form.effort = value, None
    elif op in ("levels", "level"):
        form.effort = value
    await render_preset(bot, topic, form)


def reload_hint():
    return tr("Для смены модели обновите окно VS Code через Developer: Reload Window, затем повторите /model.",
              "Run Developer: Reload Window in VS Code, then retry /model to change the model.")


async def apply_model(form):
    if await project_window(form.tid) != form.window:
        return tr("Окно проекта сменилось. Повторите /model.", "The project window changed. Retry /model.")
    try:
        result = await request(form.window, {"op": "set_model", "threadId": form.tid,
                                             "model": form.model["model"], "effort": form.effort})
    except (OSError, ValueError):
        result = {}
    if result.get("ok") is True:
        return tr("✓ Для следующих сообщений выбрано", "✓ Selected for subsequent messages") + "\n\n" + form.selection()
    if result.get("error") in ("unavailable", "catalog"):
        return tr("Выбранные параметры недоступны. Повторите /model.", "Selection unavailable. Retry /model.")
    if result.get("error") in ("stale", "project", "notLoaded"):
        return tr("Откройте диалог в VS Code и повторите /model.", "Open the chat in VS Code and retry /model.")
    return tr("Смена модели не подтверждена. Проверьте параметры в VS Code.",
              "Model change unconfirmed. Check the settings in VS Code.")


async def begin(bot, row, edit_model=False):
    topic, tid = row["topic"], row["tid"]
    window = await project_window(tid)
    if not window:
        await bot.tg.send(topic, restart_hint(), CONTROLS)
        return
    try:
        if edit_model and (await request(window, {"op": "list"})).get("canSetModel") is not True:
            await bot.tg.send(topic, reload_hint(), CONTROLS)
            return
        result = await request(window, {"op": "models", "threadId": tid})
    except (OSError, ValueError):
        result = {}
    if not result.get("ok") or not result.get("models"):
        await bot.tg.send(topic, tr("Не удалось получить модели. ", "Couldn’t load the models. ") + restart_hint(), CONTROLS)
        return
    form = Picker(tid, window, result["models"], edit_model=edit_model)
    if edit_model:
        try:
            model, effort = await bot.codex.model_settings(tid)
        except (OSError, Rejected, KeyError, ValueError):
            model, effort = None, None
        if model:
            title = next((m["displayName"] for m in form.models if m["model"] == model), model)
            form.current = safe(title) + (" · " + level(effort) if effort else "")
    await show(bot, topic, form)
    bot.new_prompts[topic] = form


async def tap(bot, row, data, mid):
    topic = row["topic"]
    form = bot.new_prompts.get(topic)
    if (not form or form.expires <= time.time() or form.tid != row["tid"]
            or form.mid != mid or data not in form.actions):
        await bot.tg.send(topic, expired(), CONTROLS, True)
        return
    op, value = form.actions[data]
    if op in ("cancel", "run", "apply"):
        bot.new_prompts.pop(topic)
        if form.edit_model:
            status = await apply_model(form) if op == "apply" else tr("Смена модели отменена.", "Model change canceled.")
        else:
            status = (await launch_confirmed(bot, topic, form) if op == "run"
                      else tr("Создание диалога отменено.", "New chat canceled."))
        await bot.tg.panel(topic, status, CONTROLS, mid)
        return
    if op == "page":
        form.page = value
    elif op in ("models", "model"):
        form.model, form.effort = value, None
    elif op in ("levels", "level"):
        form.effort = value
    await show(bot, topic, form)


async def reply(bot, row, msg, *, files=None):
    topic = row["topic"]
    form = bot.new_prompts.get(topic)
    ref = msg.get("reply_to_message") or {}
    if form and form.edit_model:
        return False
    if (form and form.tid == row["tid"] and form.expires > time.time() and form.effort
            and not form.has_input and not ref):
        await bot.tg.send(topic, tr("Ответьте на приглашение «Новый диалог» через «Ответить» или отмените создание диалога. Сообщение не отправлено.",
                                    "Reply directly to the new chat prompt or cancel it first. Your message was not sent."), quiet=True)
        return True
    if (not form or ref.get("message_id") != form.mid or ref.get("message_thread_id") != topic
            or ref.get("from", {}).get("id") != bot.tg.bot_id or form.tid != row["tid"]):
        return False
    if form.expires <= time.time() or msg["date"] < time.time() - TTL:
        bot.new_prompts.pop(topic)
        await bot.tg.send(topic, expired(), CONTROLS)
    elif not form.effort:
        await bot.tg.send(topic, tr("Сначала выберите модель и уровень рассуждения.",
                                    "Choose a model and reasoning effort first."), quiet=True)
    elif files and msg["text"].lstrip().startswith("/"):
        await bot.tg.send(topic, tr("Пришлите вложение без команды в подписи.",
                                    "Send the attachment without a command in the caption."), quiet=True)
    elif (not files and not msg["text"].strip()) or len(msg["text"]) > 4096:
        await bot.tg.send(topic, tr("Пришлите от 1 до 4096 символов.",
                                    "Send between 1 and 4,096 characters."), quiet=True)
    else:
        form.text = msg["text"]
        form.files = attachments.references(files)
        # The confirmation should be visible below the user's reply.
        form.mid = None
        await show(bot, topic, form)
    return True

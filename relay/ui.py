"""Private Telegram views. Callback data uses local IDs, never dialog text."""
from datetime import datetime

from relay import limits
from relay.formatting import literal
from relay.i18n import tr

HOME = []
PANEL = []
CONTROLS = []


def refresh_buttons():
    """Keep references imported by the bot and its handlers valid."""
    dialogs = (tr("Диалоги", "Chats"), "dialogs:0")
    HOME[:] = [[dialogs, (tr("⚡ В работе", "⚡ Active"), "active")],
               [(tr("◫ Лимиты", "◫ Limits"), "limits"), (tr("⚙ Настройки", "⚙ Settings"), "settings")]]
    PANEL[:] = [[dialogs, (tr("⌂ Главная", "⌂ Home"), "menu")]]
    CONTROLS[:] = [[(tr("☰ Управление", "☰ Controls"), "controls"), (tr("История", "History"), "history")]]


refresh_buttons()


def bot_commands(totp_enabled):
    entries = [
        ("menu", tr("Показать главное меню здесь", "Show the main menu here")),
        ("home", tr("Открыть или создать тему управления", "Open or recreate the controls topic")),
        ("dialogs", tr("Открыть список диалогов", "Browse chats")),
        ("new", tr("Новый диалог в текущем проекте", "Start a new chat in this project")),
        ("model", tr("Выбрать модель и силу размышления", "Change the model and effort for this chat")),
        ("active", tr("Показать активные задачи", "Show active tasks")),
        ("stop", tr("Остановить текущую задачу с подтверждением", "Stop the current task after confirmation")),
        ("queue", tr("Посмотреть или изменить очередь диалога", "View or edit this chat's queue")),
        ("limits", tr("Показать остаток лимитов и время сброса", "Check remaining quota and reset times")),
        ("history", tr("История текущего диалога", "Show recent messages in this chat")),
        ("draft", tr("Вернуть кнопки последнего черновика", "Show the latest draft controls")),
        ("settings", tr("Настроить пересылку и уведомления", "Manage forwarding and notifications")),
        ("language", tr("Сменить язык", "Change language")),
    ]
    if totp_enabled:
        entries += [
            ("unlock", tr("Войти по одноразовому коду", "Unlock with a one-time code")),
            ("lock", tr("Закрыть доступ", "Lock access now")),
        ]
    return [{"command": name, "description": text} for name, text in entries]


def shorten(text, width):
    text = " ".join(text.split())
    return text if len(text) <= width else text[:width-1].rstrip() + "…"


def label(row, width=65):
    project, sep, title = row["title"].partition(" · ")
    if not sep:
        return shorten(project, width)
    project = shorten(project, min(16, width // 3))
    return project + sep + shorten(title, width - len(project) - len(sep))


def clock(ts):
    return datetime.fromtimestamp(ts, limits.DISPLAY_TZ).strftime("%H:%M %Z")


def dashboard(s, active):
    topics = s.recent(bound=True)
    lines = ["**Codex**   ·   VS Code  /  WSL", "",
             tr("Темы   **{} из {}**", "Topics   **{} of {}**").format(len(topics), s.max_topics)]
    if active:
        lines[-1] += tr("      В работе   **{}**", "      Active   **{}**").format(len(active))
    if topics:
        lines.append("")
        for row in topics:
            mark = "🟢" if row["tid"] in active else "🔕" if row["muted"] else "▫️"
            lines.append(mark + "  " + literal(label(row, 43)))
    else:
        lines.append(tr("Выберите диалог, чтобы открыть его в Telegram.", "Select a chat to open it in Telegram."))
    if state := s.get("quota"):
        lines += ["", limits.bars(state, compact=True)]
        if ts := s.get("quota_at"):
            lines.append(tr("Обновлено в ", "Updated at ") + clock(ts))
    return "\n".join(lines)


def settings(s):
    def flag(k, default=True):
        return "🟢" if s.get(k, default) else "⚪"
    text = tr(
        "**Настройки**\n\nЕсли «Подтверждать отправку» выключено, текст и вложения в теме диалога сразу попадают в очередь. "
        "Команды с / обрабатывает бот.\n\n"
        "«Мои сообщения» пересылает текст из VS Code во все темы с включёнными уведомлениями. "
        "Текст может содержать личные данные.\n\n"
        "В Telegram остаются **{} последних тем**. "
        "Когда появится следующая, бот удалит самую старую вместе с сообщениями. "
        "Переписка в VS Code сохранится.",
        "**Settings**\n\nWhen “Confirm sending” is off, text and attachments in chat topics go straight to the queue. "
        "The bot handles slash commands locally.\n\n"
        "“My messages” forwards your text from VS Code to all unmuted topics. "
        "It may contain private information.\n\n"
        "Telegram keeps the **{} most recent topics**. When a new topic opens, the bot deletes "
        "the oldest topic and its messages. Your chats stay in VS Code.")
    text += tr(
        "\n\nЧтобы получать только ответы и вопросы, включите «Ответы и ход работы» "
        "и отключите «Сводки рассуждений» и «Ход работы и планы».",
        "\n\nFor replies and questions only, keep “Answers and progress” on "
        "and turn off “Reasoning summaries” and “Progress and plans”.")
    text += tr(
        "\n\n«Изменения лимитов» включает уведомления. Кнопка ниже переключает режим "
        "между отдельными сообщениями и одной карточкой.",
        "\n\nEnable “Limit changes” for notifications. Tap “Limits” to switch between separate messages "
        "and updates to one card.")
    quota_mode = (tr("Лимиты · Одна карточка", "Limits · One card") if s.get("quota_card_mode", False)
                  else tr("Лимиты · Отдельные сообщения", "Limits · Separate messages"))
    return (text.format(s.max_topics),
            [[(flag("relay") + tr(" Ответы и ход работы", " Answers and progress"), "relay")],
             [(flag("my_messages", False) + tr(" Мои сообщения", " My messages"), "my_messages")],
             [(flag("confirm_send", False) + tr(" Подтверждать отправку", " Confirm sending"),
               "confirm_send:off" if s.get("confirm_send", False) else "confirm_send:on")],
             [(tr("＋ Новые диалоги", "＋ New chats"), "defaults")],
             [(flag("alerts") + tr(" Изменения лимитов", " Limit changes"), "alerts")],
             [(quota_mode, "settings:quota_card")],
             [(flag("summaries") + tr(" Сводки рассуждений", " Reasoning summaries"), "settings:summaries")],
             [(flag("progress") + tr(" Ход работы и планы", " Progress and plans"), "settings:progress")],
             [(tr("🌐 Язык", "🌐 Language"), "language")],
             [(tr("‹ Главная", "‹ Home"), "menu")]])


def queue_buttons(key, active):
    buttons = [(tr("Отменить", "Cancel"), "withdraw:" + key)]
    if active:
        buttons.insert(0, (tr("Отправить сейчас", "Send now"), "promote:" + key))
    return [buttons]


def controls(row, active, confirm_send=False, *, resume=None):
    if resume:
        hint = tr("⏸ Очередь на паузе. Можно изменить или удалить сообщения. Для запуска нажмите **Продолжить**.",
                  "⏸ Queue paused. Edit or remove messages, then tap **Resume** to start.")
    elif not confirm_send:
        hint = tr("Текст, фото и файлы JPG, PNG, WebP, MD и TXT сразу попадут в очередь. Пока сообщение ждёт, его можно отменить.",
                  "Text, photos and JPG, PNG, WebP, MD and TXT files go straight to the queue. You can cancel a waiting message.")
        if active:
            hint += tr("\n\n🟢 Чтобы уточнить текущую задачу, нажмите **Отправить сейчас**.",
                       "\n\n🟢 To steer the current task, tap **Send now**.")
    elif active:
        hint = tr("🟢 Задача выполняется\n\nОтправьте уточнение и нажмите **Скорректировать сейчас**.",
                  "🟢 Task in progress\n\nSend a correction and tap **Steer now**.")
    else:
        hint = tr("Пришлите текст, фото или файл и нажмите **В очередь**. Бот загрузит диалог в открытом проекте VS Code. "
                  "Если в очереди уже есть сообщения, загрузка запустит их обработку.",
                  "Send text, a photo or a file and tap **Add to queue**. The bot will load the chat in the open "
                  "VS Code project. Loading the chat starts processing any messages already in the queue.")
    mute = tr("🔔 Включить", "🔔 Unmute") if row["muted"] else tr("🔕 Тишина", "🔕 Mute")
    rows = [[(tr("История", "History"), "history"), (tr("Очередь", "Queue"), "queue")],
            [(tr("＋ Новый диалог", "＋ New chat"), "new"), (mute, "mute")],
            [(tr("Модель и уровень", "Model and effort"), "model")]]
    if resume:
        rows.append([(tr("▶ Продолжить", "▶ Resume"), resume)])
    elif active:
        rows.append([(tr("Остановить задачу", "Stop task"), "stop")])
    else:
        rows.append([(tr("↥ Загрузить в Codex", "↥ Load in Codex"), "load")])
    return "**" + literal(label(row)) + "**\n\n" + hint, rows + PANEL


def destination(row):
    return f"topic:{row['topic']}" if row["topic"] else f"open:{row['idx']}"


def compaction_notice():
    return tr("**⏳ Сжатие контекста**\n\nЭто может занять несколько минут. Повторять запрос не нужно.",
              "**⏳ Compacting context**\n\nThis may take a few minutes. No need to resend your message.")


def load_status(state, waiting=False):
    message = {
        "paused": tr("⏸ Очередь на паузе. Для запуска нажмите «Продолжить».",
                     "⏸ Queue paused. Tap Resume to start."),
        "resumed": tr("Диалог загружен в Codex.", "Chat loaded in Codex."),
        "active": tr("Задача выполняется.", "Task in progress."),
        "idle": tr("Диалог уже загружен в Codex.", "Chat already loaded in Codex."),
        "cold": tr("После запуска адаптер ещё не видит проект. Откройте любой диалог Codex этого проекта в VS Code.",
                   "The bridge hasn't seen this project yet. Open any Codex chat for this project in VS Code."),
        "project": tr("Откройте любой диалог Codex из нужного проекта в VS Code.",
                      "Open any Codex chat for the target project in VS Code."),
        "offline": tr("Нет связи с адаптером. Откройте окно VS Code в WSL с нужным проектом.",
                      "The bridge is offline. Open the project in a VS Code window in WSL."),
        "busy": tr("Адаптер сейчас занят.", "The bridge is busy."),
        "stale": tr("Диалог недоступен. Проверьте его состояние в VS Code.",
                    "Chat unavailable. Check its status in VS Code."),
        "rejected": tr("Адаптер отклонил проверку. После обновления выполните Developer: Reload Window в VS Code.",
                       "The bridge rejected the check. After updating, run Developer: Reload Window in VS Code."),
        "ambiguous": tr("Подходят несколько окон VS Code. Выберите диалог в нужном окне.",
                        "Several VS Code windows match. Select the chat in the correct window."),
    }.get(state, tr("Загрузка не подтверждена. Проверьте очередь перед повторной отправкой.",
                    "Could not confirm loading. Check the queue before resending."))
    if waiting:
        message += tr(
            "\n\nСообщение уже в очереди. В течение 10 минут я проверю подключение и загружу диалог автоматически.",
            "\n\nYour message is already queued. I'll check the connection for 10 minutes and load the chat automatically.")
    return message


_HEADINGS = {
    "**👤 Вы**": "**👤 You**",
    "**💬 Ход работы**": "**💬 Progress**",
    "**✅ Ответ**": "**✅ Answer**",
    "**✍️ Промежуточный ответ**": "**✍️ Partial answer**",
    "🟠 **Вопрос от Codex**": "🟠 **Question from Codex**",
    "**📋 План**": "**📋 Plan**",
    "**💡 Сводка**": "**💡 Summary**",
    "**❓ Вопрос Codex**": "**❓ Question from Codex**",
}


def dialog_message(row, body):
    """Keep the original event fingerprint independent of Telegram presentation."""
    heading, separator, text = body.partition("\n\n")
    if not separator or heading not in _HEADINGS:
        return body
    translated = tr(heading, _HEADINGS[heading])
    if heading in ("**📋 План**", "**💡 Сводка**", "**❓ Вопрос Codex**"):
        return translated + separator + text
    name = row["title"].partition(" · ")[2] or row["title"]
    return f"{translated}\n> {literal(shorten(name, 70))}\n\n{text}"


def history(row, recent, limit=6000):
    """Keep up to three recent messages from each side, in conversation order."""
    messages = []
    counts = {False: 0, True: 0}
    for body in reversed(recent):
        own = body.startswith("**👤 Вы**\n\n")
        if counts[own] >= 3:
            continue
        counts[own] += 1
        message = dialog_message(row, body)
        if len(message) > limit:
            heading, _, text = message.partition("\n\n")
            room = limit - len(heading) - 3
            if room > 0:
                messages.append(heading + "\n\n…" + text[-room:])
            break
        messages.append(message)
        limit -= len(message) + 2
    return "\n\n".join(reversed(messages)) or tr("Ответов пока нет.", "No answers yet.")

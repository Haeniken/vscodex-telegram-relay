#!/usr/bin/python3
"""Pair a private Telegram account or manage its optional authenticator locally."""
import argparse
import asyncio
import base64
import fcntl
import getpass
import os
import secrets
import shutil
import sys
import time
import warnings
from dataclasses import replace

from relay import i18n, settings, totp
from relay.i18n import tr
from relay.settings import SetupError
from relay.storage import Store
from relay.telegram_api import ApiError, BotAPI, authorized


async def pair(api, challenge):
    offset = 0
    async with asyncio.timeout(180):
        while True:
            for update in await api.call("getUpdates", offset=offset, timeout=10):
                offset = update["update_id"] + 1
                msg = update.get("message", {})
                owner = msg.get("from", {}).get("id")
                if (type(owner) is int and owner > 0 and not update.get("callback_query")
                        and authorized(update, owner, api.bot_id)
                        and msg.get("text") == "/start " + challenge):
                    return owner, offset


def save(config, token):
    settings.private_dir(settings.CONFIG)
    settings.private_write(settings.TOKEN, settings.validate_token(token) + "\n")
    settings.save(config)


def hidden(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt).strip()


def confirm(prompt):
    if input(prompt).strip().lower() not in ("y", "yes", "д", "да"):
        raise SetupError(tr("Отменено. Данные не изменены.", "Cancelled. No changes were made."))


def render_qr(uri):
    from relay.vendor.qrcodegen import QrCode
    qr = QrCode.encode_text(uri, QrCode.Ecc.MEDIUM)
    rows = []
    # Out-of-bounds modules are white. Leave four modules clear on each side.
    for y in range(-4, qr.get_size() + 4, 2):
        row = "".join(" ▀▄█"[qr.get_module(x, y) + 2 * qr.get_module(x, y + 1)]
                      for x in range(-4, qr.get_size() + 4))
        rows.append("\x1b[30;107m" + row + "\x1b[0m")
    return "\n".join(rows)


def printable(text):
    try:
        text.encode(sys.stdout.encoding or "utf-8")
        return True
    except UnicodeEncodeError:
        return False


def enrollment_code(bot_id, secret):
    # Standard TOTP defaults (SHA-1, six digits, 30 seconds) keep the QR compact.
    qr = render_qr(f"otpauth://totp/Relay:{bot_id}?secret={secret}&issuer=Relay")
    columns, lines = shutil.get_terminal_size()
    width = len(qr.split("\n", 1)[0]) - len("\x1b[30;107m\x1b[0m")
    term = os.environ.get("TERM", "")
    alternate = term.startswith(("xterm", "screen", "tmux", "rxvt", "alacritty", "foot"))
    try:
        if alternate:
            print("\x1b[?1049h\x1b[H", end="")
        if term != "dumb" and printable(qr) and columns >= width and lines >= qr.count("\n") + 2:
            print(qr, flush=True)
            return hidden(tr("Отсканируйте QR-код и введите 6 цифр: ", "Scan the QR code and enter 6 digits: "))
        print(tr("Добавьте ключ вручную (TOTP, SHA1, 6 цифр, 30 секунд).",
                 "Add this key manually (TOTP, SHA1, 6 digits, 30 seconds)."))
        print(secret, flush=True)
        return hidden(tr("Введите 6 цифр из приложения: ", "Enter the 6 digits from your authenticator: "))
    finally:
        if alternate:
            print("\x1b[0m\x1b[2J\x1b[?1049l", end="", flush=True)


def configure_totp(config, store, action, hours):
    i18n.set_language(store.get("language", "ru") if printable("Я") else "en")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SetupError(tr("Для настройки TOTP откройте интерактивный терминал.",
                            "Open an interactive terminal to configure TOTP."))
    if action == "disable":
        confirm(tr("Отключить TOTP и удалить ключ? [д/Н] ", "Disable TOTP and remove the key? [y/N] "))
        settings.save(replace(config, totp_enabled=False))
        settings.TOTP_SECRET.unlink(missing_ok=True)
        store.put("totp", None)
        print(tr("TOTP отключён.", "TOTP disabled."))
        return

    updated = replace(config, totp_enabled=True,
                      totp_hours=config.totp_hours if hours is None else hours)
    if config.totp_enabled:
        confirm(tr("Заменить текущий ключ TOTP? [д/Н] ", "Replace the existing TOTP key? [y/N] "))
    secret = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
    code = enrollment_code(config.bot_id, secret)
    counter = totp.match(secret, code, int(time.time()))
    if counter is None:
        raise SetupError(tr("Неверный код. Данные не изменены.", "Invalid code. No changes were made."))
    totp.enroll(store, secret, counter)
    settings.save(updated)
    print(tr(f"TOTP включён. Срок доступа в часах — {updated.totp_hours}.",
             f"TOTP enabled for {updated.totp_hours} hours per session."))
    print(tr("Для разблокировки бота дождитесь следующего кода.",
             "Wait for the next code before unlocking the bot."))


def choose_language():
    while True:
        value = input("Language / Язык   [1] English   [2] Русский   [1]: ").strip().lower()
        if value in ("", "1", "en", "english"):
            return "en"
        if value in ("2", "ru", "русский"):
            return "ru"
        print("Enter 1 or 2. Введите 1 или 2.")


async def configure(action=None, hours=None):
    os.umask(0o077)
    if action is None:
        i18n.set_language(choose_language())
    settings.private_dir(settings.STATE)
    with (settings.STATE / "bot.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError(tr("Перед привязкой остановите службу бота.", "Stop the relay service before pairing.")) from None
        old = settings.load() if settings.CONFIG_FILE.exists() else None
        if action is not None:
            if old is None:
                raise SetupError(tr("Сначала привяжите бота через configure.py.",
                                    "Pair the bot with configure.py first."))
            store = Store(old.database)
            try:
                configure_totp(old, store, action, hours)
            finally:
                store.db.close()
            return
        token = settings.validate_token(hidden(tr(
            "Токен от BotFather (скрытый ввод): ", "BotFather token (hidden): ")))
        api = BotAPI(token)
        await api.check()
        if old and old.totp_enabled and old.bot_id != api.bot_id:
            raise SetupError(tr("Перед сменой бота отключите TOTP в терминале.",
                                "Disable TOTP in the terminal before changing bots."))
        challenge = secrets.token_urlsafe(18)
        print(tr(f"Откройте личный чат с @{api.username}. В течение 3 минут отправьте команду",
                 f"Open @{api.username} in a private chat. Send this command within 3 minutes."))
        print("/start " + challenge, flush=True)
        owner, next_update = await pair(api, challenge)
        if old and old.totp_enabled and old.owner_id != owner:
            raise SetupError(tr("Перед сменой владельца отключите TOTP в терминале.",
                                "Disable TOTP in the terminal before changing owners."))
        config = replace(old, owner_id=owner, bot_id=api.bot_id) if old else (
            settings.Settings(owner, api.bot_id))
        print(tr(f"Бот @{api.username} • ID пользователя Telegram {owner}",
                 f"Bot @{api.username} • Telegram user ID {owner}"))
        print(tr("Этот аккаунт сможет управлять задачами VS Code и получать сообщения из всех проектов.",
                 "This account can control your VS Code tasks and receive updates from all projects."))
        confirm(tr("Сохранить привязку? [д/Н] ", "Save this pairing? [y/N] "))
        # Do not replay older commands from the Telegram batch that contained /start.
        store = Store(config.database)
        try:
            totp.revoke(store)
            store.put("offset", next_update)
            store.put("language", i18n.language())
        finally:
            store.db.close()
        save(config, token)
        print(tr("Привязка завершена. Файл настроек", "Pairing complete. Private settings"), settings.CONFIG_FILE)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--totp", choices=("enable", "disable"), help="Manage TOTP for the paired bot")
    parser.add_argument("--hours", type=int, help="Session length for --totp enable (initially 12)")
    args = parser.parse_args()
    if args.hours is not None and args.totp != "enable":
        parser.error("--hours requires --totp enable")
    try:
        asyncio.run(configure(args.totp, args.hours))
    except SetupError as exc:
        sys.exit(str(exc))
    except ApiError as exc:
        sys.exit(tr(f"Ошибка Telegram {exc.code}. Проверьте токен и остановите другие службы получения сообщений.",
                    f"Telegram error {exc.code}. Check the token and stop any other polling client."))
    except (TimeoutError, EOFError, KeyboardInterrupt):
        sys.exit(tr("Время истекло или привязка отменена. Запустите configure.py ещё раз.",
                    "Pairing expired or cancelled. Run configure.py again."))
    except getpass.GetPassWarning:
        sys.exit(tr("Откройте интерактивный терминал для скрытого ввода.",
                    "Open an interactive terminal for hidden input."))
    except Exception as exc:
        message = tr(f"Ошибка привязки ({type(exc).__name__}). Проверьте сеть и права на файлы.",
                     f"Pairing failed ({type(exc).__name__}). Check network access and file permissions.")
        raise SystemExit(message) from exc

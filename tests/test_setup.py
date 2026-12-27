"""Offline install and pairing tests. Never use a personal profile or Telegram account."""
import contextlib
import io
import json
import os
import runpy
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import configure
from relay import i18n, settings
from relay.storage import Store
from relay.telegram_api import BotAPI, Telegram, keyboard
from tests import ROOT


def message(text, user, chat_type="private", **extra):
    return {"update_id": user, "message": {"chat": {"type": chat_type, "id": user},
            "from": {"id": user}, "text": text, "date": 1, **extra}}


class Setup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, i18n.language())
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = self.home / "config"
        self.enterContext(patch.multiple(settings, STATE=self.home / "state", CONFIG=folder,
            TOKEN=folder / "bot.token", CONFIG_FILE=folder / "config.toml"))

    def test_interactive_language_choice(self):
        for value, expected in (("", "en"), ("1", "en"), ("EN", "en"), ("ru", "ru"), ("2", "ru")):
            with patch("builtins.input", side_effect=["invalid", value]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(configure.choose_language(), expected)

    async def test_only_exact_private_challenge(self):
        api = BotAPI(None)
        api.bot_id = 8
        cmd = "/start code"
        api.call = AsyncMock(side_effect=[
            [message(cmd, 1, "group"), message(cmd, 2, forward_origin={"type": "user"}),
             message(cmd, 3, via_bot={"id": 8}), message("/start", 4)],
            [message(cmd, 5)]])
        self.assertEqual(await configure.pair(api, "code"), (5, 6))
        self.assertEqual(api.call.await_args.kwargs["offset"], 5)

    async def test_wizard_hidden_input_and_user_binding(self):
        value = str(10**5) + ":" + secrets.token_urlsafe(4)
        user = 7
        def call(method, **params):
            if method == "getMe":
                return {"id": 8, "username": "bot_8", "is_bot": True, "has_topics_enabled": True}
            if method == "getWebhookInfo":
                return {}
            self.assertEqual(method, "getUpdates")
            return [message("/start code", user)]

        out = io.StringIO()
        with patch("configure.getpass.getpass", return_value=value), patch("builtins.input", side_effect=["en","y"]), \
                patch("configure.secrets.token_urlsafe", return_value="code"), \
                patch.object(BotAPI, "call", AsyncMock(side_effect=call)), contextlib.redirect_stdout(out):
            await configure.configure()
        state = Store(settings.load().database)
        self.addCleanup(state.db.close)
        self.assertEqual(state.get("offset"), user + 1)
        self.assertEqual(state.get("language"), "en")
        self.assertNotIn(value, out.getvalue())
        self.assertEqual(settings.load(), settings.Settings(user, 8))
        self.assertEqual(settings.private_read(settings.TOKEN), value)
        self.assertNotIn(value, settings.CONFIG_FILE.read_text())
        self.assertEqual(settings.CONFIG.stat().st_mode & 0o777, 0o700)
        for f in (settings.CONFIG_FILE, settings.TOKEN):
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        settings.TOKEN.chmod(0o644)
        with self.assertRaises(settings.SetupError):
            settings.private_read(settings.TOKEN)
        link = self.home / "link"
        link.symlink_to(settings.CONFIG_FILE)
        with self.assertRaises(settings.SetupError):
            settings.private_read(link)

    async def test_refuse_unknown_configuration_or_invalid_destination(self):
        settings.private_dir(settings.CONFIG)
        for value in ("owner_id = -1", "owner_id = true", "owner_id = 0", "owner_id = 1\nmax_topics = 0",
                      'owner_id = 1\ntimezone = "../localtime"', "owner_id = 1\nwrong_name = 2"):
            settings.private_write(settings.CONFIG_FILE, value + "\nbot_id = 3\n")
            with self.assertRaises(settings.SetupError):
                settings.load()
        with self.assertRaises(settings.SetupError):
            settings.validate_token("")
        settings.private_write(settings.CONFIG_FILE, 'owner_id=2\nbot_id=5\nmax_topics=4\ntimezone="UTC"')
        config = settings.load()
        self.assertEqual(config.max_topics, 4)
        self.assertNotEqual(config.database, settings.Settings(3,5).database)
        self.assertNotEqual(config.database, settings.Settings(2,6).database)

    async def test_verified_username_webhook_and_topic_mode(self):
        tg = Telegram(None, 1)
        name = "bot_" + secrets.token_hex(4)
        me = {"id": 8, "username": name, "is_bot": True, "has_topics_enabled": True}
        for identity, webhook, expected in ((me, {}, 9), (me, {"url":"set"}, 8),
                                            ({**me, "has_topics_enabled":False}, {}, 8)):
            tg.call = AsyncMock(side_effect=[identity,webhook])
            with self.assertRaises(settings.SetupError):
                await tg.check(expected)
        tg.call = AsyncMock(side_effect=[me,{}])
        await tg.check(8)
        row = [[("Open","topic:2")]]
        tg.output = AsyncMock(return_value={"message_id": 1})
        await tg.send(2, "text", row)
        markup = tg.output.await_args.kwargs["reply_markup"]
        self.assertEqual(markup["inline_keyboard"][0][0]["url"], f"https://t.me/{name}/2")
        with self.assertRaises(settings.SetupError):
            keyboard(row, "invalid/name")

    async def test_pairing_client_cannot_post(self):
        api = BotAPI(None)
        async def local(fn, *args):
            return fn(*args)
        with patch("relay.telegram_api.asyncio.to_thread", local), patch.object(api, "_post", return_value=[]) as post:
            with self.assertRaises(ValueError):
                await api.call("sendMessage", chat_id=1)
            post.assert_not_called()
            await api.call("getUpdates")
            self.assertEqual(post.call_args.args[1]["allowed_updates"], ["message","callback_query"])

    async def test_custom_topic_limit(self):
        import bot
        store = Store(":memory:", max_topics=2)
        self.addCleanup(store.db.close)
        for i in range(3):
            store.remember(str(i), str(i), i)
            store.db.execute("UPDATE dialogs SET topic=? WHERE tid=?", (i+2,str(i)))
        ui = bot.Bot(AsyncMock(), AsyncMock(), store)
        ui.home = 10
        await ui.trim()
        ui.tg.remove_topic.assert_awaited_once_with(2)
        self.assertEqual(len(store.recent(bound=True)), 2)


class Installer(unittest.TestCase):
    def test_installer_reports_unsupported_python(self):
        with (
            patch.object(sys, "version_info", SimpleNamespace(major=3, minor=10)),
            self.assertRaisesRegex(SystemExit, "Python 3.11 or newer"),
        ):
            runpy.run_path(str(ROOT / "install.py"))

    def test_isolated_install_and_upgrade(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))) / "home with spaces"
        home.mkdir()
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
        args = ["/usr/bin/python3", "-B", "install.py"]
        missing = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, check=False)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn(b"Codex extension", missing.stderr)
        cli = home / ".vscode-server/extensions/openai.chatgpt-1-linux-x64/bin/linux-x86_64/codex"
        cli.parent.mkdir(parents=True)
        cli.symlink_to("/usr/bin/false")
        dest = home / ".local/share" / settings.APP
        config = home / ".config" / settings.APP / "config.toml"
        for attempt in range(2):
            proc = subprocess.run(args, cwd=ROOT, env=env, check=True, capture_output=True, text=True)
            self.assertIn(json.dumps(str(dest / "vscode-bridge")), proc.stdout)
            self.assertTrue(os.access(dest / "vscode-bridge", os.X_OK))
            unit = home / ".config/systemd/user" / (settings.APP + ".service")
            self.assertEqual(unit.read_bytes(), (ROOT / "deploy" / unit.name).read_bytes())
            self.assertEqual((dest / "vscode-bridge").read_bytes(), (ROOT / "deploy/vscode-bridge").read_bytes())
            self.assertTrue((dest / "relay/vendor/qrcodegen.py").is_file())
            self.assertFalse(any(dest.glob("test*")))
            self.assertEqual((dest / "LICENSE").read_bytes(), (ROOT / "LICENSE").read_bytes())
            if attempt == 0:
                self.assertFalse(config.exists())
                config.write_text("unchanged")
                # Leftover top-level modules must not shadow the installed relay package.
                (dest / "settings.py").write_text("raise AssertionError('stale module imported')")
                (dest / "vendor").mkdir()
                (dest / "vendor/__init__.py").write_text("raise AssertionError('stale vendor imported')")
        self.assertEqual(config.read_text(), "unchanged")
        smoke_test = (
            "import bot, configure; from relay import codex_link; "
            "codex_link.executable(); configure.render_qr('test')"
        )
        subprocess.run(["/usr/bin/python3", "-B", "-E", "-s", "-c", smoke_test],
                       cwd=dest, env=env, check=True)

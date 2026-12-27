"""Exercise the local authenticator wizard with an isolated home and no network."""
import base64
import contextlib
import fcntl
import io
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, unquote, urlsplit

import configure
from relay import i18n, settings
from relay.storage import Store
from relay.telegram_api import BotAPI


class Enrollment(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, i18n.language())
        self.addCleanup(os.umask, os.umask(0o077))
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = home / "config"
        self.enterContext(patch.multiple(settings, STATE=home / "state", CONFIG=folder,
            TOKEN=folder / "bot.token", CONFIG_FILE=folder / "config.toml",
            TOTP_SECRET=folder / "totp.secret"))
        settings.private_dir(settings.STATE)
        self.config = settings.Settings(7, 8, 3, "Europe/Kaliningrad")
        self.token = "100000:placeholder"
        configure.save(self.config, self.token)
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.tty = self.enterContext(patch.object(self.out, "isatty", return_value=True))
        self.enterContext(patch("configure.sys.stdin.isatty", return_value=True))
        self.api = self.enterContext(patch.object(BotAPI, "call", AsyncMock(side_effect=AssertionError)))
        self.enterContext(patch.dict(os.environ, TERM="xterm-256color"))
        self.size = self.enterContext(patch("configure.shutil.get_terminal_size", return_value=(80, 24)))
        self.confirm = self.enterContext(patch("builtins.input", return_value="no"))
        # RFC 6238, SHA-1 test vector at 59 seconds, truncated to six digits.
        raw = b"12345678901234567890"
        self.secret = base64.b32encode(raw).decode("ascii")
        self.enterContext(patch("configure.secrets.token_bytes", return_value=raw))
        self.enterContext(patch("configure.time.time", return_value=59))
        self.hidden = self.enterContext(patch("configure.getpass.getpass", return_value="287082"))

    async def test_offline_enrollment_uses_qr_and_hidden_input(self):
        store = Store(self.config.database)
        self.addCleanup(store.db.close)
        store.put("language", "en")
        with patch("configure.render_qr", wraps=configure.render_qr) as render:
            await configure.configure("enable")
        self.api.assert_not_awaited()
        self.hidden.assert_called_once()
        self.confirm.assert_not_called()
        self.assertIn("TOTP enabled", self.out.getvalue())
        self.assertIn("\x1b[?1049h", self.out.getvalue())
        self.assertIn("\x1b[?1049l", self.out.getvalue())
        self.assertIn("\x1b[30;107m", self.out.getvalue())
        uri = urlsplit(render.call_args.args[0])
        self.assertEqual((uri.scheme, uri.netloc), ("otpauth", "totp"))
        params = parse_qs(uri.query)
        self.assertEqual(unquote(uri.path), "/" + params["issuer"][0] + ":8")
        self.assertEqual(params["secret"], [self.secret])
        self.assertEqual(settings.load(), replace(self.config, totp_enabled=True, totp_hours=12))
        self.assertEqual(settings.private_read(settings.TOTP_SECRET), self.secret)
        self.assertEqual(settings.private_read(settings.TOKEN), self.token)
        for secret in (self.token, self.secret, "287082"):
            self.assertNotIn(secret, self.out.getvalue())
            self.assertNotIn(secret, settings.CONFIG_FILE.read_text())
            self.assertNotIn(secret.encode(), self.config.database.read_bytes())

    async def test_manual_setup_and_local_recovery(self):
        self.size.return_value = (30, 50)
        await configure.configure("enable", 4)
        self.assertIn(self.secret, self.out.getvalue())
        self.assertIn("вручную", self.out.getvalue())
        self.assertNotIn("287082", self.out.getvalue())
        self.assertEqual(settings.load(), replace(self.config, totp_enabled=True, totp_hours=4))
        self.confirm.return_value = "да"
        await configure.configure("disable")
        self.assertFalse(settings.TOTP_SECRET.exists())
        store = Store(self.config.database)
        self.addCleanup(store.db.close)
        self.assertIsNone(store.get("totp"))
        self.assertEqual(settings.load(), replace(self.config, totp_hours=4))
        self.assertEqual(settings.private_read(settings.TOKEN), self.token)
        self.hidden.assert_called_once()
        self.api.assert_not_awaited()

    async def test_ascii_fallback_and_screen_cleanup_on_interrupt(self):
        terminal = io.TextIOWrapper(io.BytesIO(), encoding="ascii", write_through=True)
        self.addCleanup(terminal.close)
        self.hidden.side_effect = KeyboardInterrupt
        with (contextlib.redirect_stdout(terminal),
              patch.object(terminal, "isatty", return_value=True),
              self.assertRaises(KeyboardInterrupt)):
            await configure.configure("enable")
        output = terminal.buffer.getvalue().decode("ascii")
        self.assertIn(self.secret, output)
        self.assertTrue(output.endswith("\x1b[?1049l"))
        self.assertFalse(settings.TOTP_SECRET.exists())

    def test_qr_modules_and_quiet_zone_fit_standard_terminal(self):
        from relay.vendor.qrcodegen import QrCode
        uri = f"otpauth://totp/Relay:1234567890?secret={self.secret}&issuer=Relay"
        qr = QrCode.encode_text(uri, QrCode.Ecc.MEDIUM)
        rows = configure.render_qr(uri).splitlines()
        self.assertLessEqual(len(rows), 23)
        self.assertEqual(len(rows) * 2, qr.get_size() + 9)
        for y, line in enumerate(rows):
            row = line.removeprefix("\x1b[30;107m").removesuffix("\x1b[0m")
            self.assertEqual(len(row), qr.get_size() + 8)
            for x, cell in enumerate(row):
                self.assertEqual(cell in "▀█", qr.get_module(x - 4, y * 2 - 4))
                self.assertEqual(cell in "▄█", qr.get_module(x - 4, y * 2 - 3))

    async def test_wrong_code_and_cancelled_rotation_leave_previous_state(self):
        self.hidden.return_value = "999999"
        with self.assertRaises(settings.SetupError):
            await configure.configure("enable")
        self.assertFalse(settings.TOTP_SECRET.exists())
        self.assertEqual(settings.load(), self.config)
        old = replace(self.config, totp_enabled=True, totp_hours=2)
        settings.save(old)
        previous = base64.b32encode(bytes(range(20))).decode()
        settings.private_write(settings.TOTP_SECRET, previous)
        for action in ("enable", "disable"):
            with self.assertRaises(settings.SetupError):
                await configure.configure(action)
        self.hidden.assert_called_once()
        self.confirm.return_value = "yes"
        with self.assertRaises(settings.SetupError):
            await configure.configure("enable", 5)
        self.assertNotIn("999999", self.out.getvalue())
        self.assertEqual(settings.load(), old)
        self.assertEqual(settings.private_read(settings.TOTP_SECRET), previous)
        self.hidden.return_value = "287082"
        await configure.configure("enable")
        self.assertEqual(settings.load(), old)
        self.assertEqual(settings.private_read(settings.TOTP_SECRET), self.secret)

    async def test_interactive_terminal_stopped_service_and_pairing_required(self):
        with (settings.STATE / "bot.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(settings.SetupError):
                await configure.configure("enable")
        self.tty.return_value = False
        with self.assertRaises(settings.SetupError):
            await configure.configure("enable")
        self.tty.return_value = True
        for hours in (0, 169):
            with self.assertRaises(settings.SetupError):
                await configure.configure("enable", hours)
        settings.CONFIG_FILE.unlink()
        with self.assertRaises(settings.SetupError):
            await configure.configure("enable")
        self.size.assert_not_called()
        self.hidden.assert_not_called()
        self.assertFalse(settings.TOTP_SECRET.exists())

    async def test_repairing_preserves_factor_and_requires_same_identity(self):
        await configure.configure("enable", 3)
        self.hidden.return_value = "100001:replacement"
        for bot, owner in ((9, 7), (8, 6), (8, 7)):
            self.api.side_effect = [{"id": bot, "username": "bot", "is_bot": True, "has_topics_enabled": True}, {}]
            self.confirm.side_effect = ["en", "y"]
            with patch("configure.pair", return_value=(owner, 12)):
                if (bot, owner) == (8, 7):
                    await configure.configure()
                    self.assertEqual(settings.private_read(settings.TOKEN), self.hidden.return_value)
                else:
                    with self.assertRaises(settings.SetupError):
                        await configure.configure()
                    self.assertEqual(settings.private_read(settings.TOKEN), self.token)
            self.assertEqual(settings.load(), replace(self.config, totp_enabled=True, totp_hours=3))
            self.assertEqual(settings.private_read(settings.TOTP_SECRET), self.secret)

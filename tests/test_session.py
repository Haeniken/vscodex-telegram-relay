"""Restart tests with a disposable database and the public RFC 6238 test key."""
import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relay import settings, totp
from relay.storage import Store

KEY = base64.b32encode(b"12345678901234567890").decode()


class Restart(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(settings, "TOTP_SECRET", root / "totp.secret"))
        self.path = root / "relay.sqlite"
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.db.close())
        self.clock = self.enterContext(patch.object(totp, "time"))
        self.clock.time.return_value = 59
        self.clock.monotonic.return_value = 1000.0
        self.boot = self.enterContext(patch.object(totp, "_boot_id", return_value="boot-1"))
        totp.enroll(self.store, KEY, 0)
        self.session = totp.Session(self.store, 12)

    def restart(self, hours=12):
        self.store.db.close()
        self.store = Store(self.path)
        self.session = totp.Session(self.store, hours)

    def advance(self, seconds):
        self.clock.time.return_value += seconds
        self.clock.monotonic.return_value += seconds

    def test_downtime_consumes_original_grant_across_restarts(self):
        self.assertFalse(self.session.remaining())  # Enrollment and pre-upgrade state.
        self.assertTrue(self.session.verify("287082", 59))
        end = 59 + 43200
        self.advance(3600)
        self.restart(24)
        self.assertEqual(self.session.expires, end)
        self.assertEqual(self.session.remaining(), 39600)
        self.advance(39599)
        self.restart()
        self.assertEqual(self.session.remaining(), 1)
        self.advance(1)
        self.restart()
        self.assertFalse(self.session.remaining())
        self.assertNotIn("grant", self.store.get("totp"))
        self.clock.time.return_value = 59
        self.restart()
        self.assertFalse(self.session.remaining())
        self.assertFalse(self.session.verify("287082", 59))
        for secret in (KEY, "287082"):
            self.assertNotIn(secret.encode(), self.path.read_bytes())

    def test_shorter_session_stays_shortened(self):
        self.assertTrue(self.session.verify("287082", 59))
        self.advance(3600)
        self.restart(2)
        self.assertEqual(self.session.remaining(), 3600)
        self.restart(12)
        self.assertEqual(self.session.remaining(), 3600)
        self.advance(3600)
        self.assertFalse(self.session.remaining())
        self.assertNotIn("grant", self.store.get("totp"))

    def test_wall_clock_rollback_cannot_extend_monotonic_deadline(self):
        self.assertTrue(self.session.verify("287082", 59))
        self.advance(43200 - 10)
        self.clock.time.return_value -= 600
        self.restart()
        self.assertEqual(self.session.remaining(), 10)
        self.advance(10)
        self.restart()
        self.assertFalse(self.session.remaining())

    def test_os_reboot_uses_original_absolute_expiry(self):
        self.assertTrue(self.session.verify("287082", 59))
        self.advance(1800)
        self.boot.return_value = "boot-2"
        self.clock.monotonic.return_value = 120.0
        self.restart()
        self.assertEqual(self.session.remaining(), 43200 - 1800)
        self.assertEqual(self.session.expires, 59 + 43200)
        self.clock.time.return_value = 58
        self.restart()
        self.assertFalse(self.session.remaining())

    def test_lock_repair_and_enrollment_revoke_grant_without_replaying(self):
        for action in ("lock", "pair", "enroll"):
            with self.subTest(action=action):
                totp.enroll(self.store, KEY, 0)
                self.restart()
                self.assertTrue(self.session.verify("287082", 59))
                if action == "lock":
                    self.session.lock()
                elif action == "pair":
                    totp.revoke(self.store)
                else:
                    totp.enroll(self.store, KEY, 1)
                self.restart()
                self.assertFalse(self.session.remaining())
                self.assertFalse(self.session.verify("287082", 59))

    def test_partial_grant_is_not_enough_to_restore_access(self):
        state = self.store.get("totp")
        state["grant"] = {"expires": 500}
        self.store.put("totp", state)
        self.restart()
        self.assertFalse(self.session.remaining())
        self.assertNotIn("grant", self.store.get("totp"))

    def test_detect_delayed_duplicates_by_message_time_without_consuming_codes(self):
        self.assertTrue(self.session.verify("287082", 59))
        self.advance(600)
        self.restart()
        state = self.store.get("totp")
        self.assertTrue(self.session.is_code("287082", 59))
        self.assertTrue(self.session.is_code("287082", 60))
        self.assertFalse(self.session.is_code("287082", 659))
        self.assertFalse(self.session.is_code("123456", 59))
        self.assertFalse(self.session.is_code("287082", -1))
        self.assertEqual(self.store.get("totp"), state)
        self.assertEqual(self.session.remaining(), 43200 - 600)

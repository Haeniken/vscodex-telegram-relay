"""Optional RFC 6238 authenticator for the single paired Telegram account."""
import asyncio
import base64
import hmac
import math
import re
import time
from pathlib import Path

from relay import settings

MAX_FAILURES = 5


def match(secret, code, timestamp):
    """Return the matching 30-second counter, allowing one step of clock drift."""
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    key = base64.b32decode(secret)
    current = timestamp // 30
    found = None
    for counter in range(max(0, current - 1), current + 2):
        digest = hmac.digest(key, counter.to_bytes(8, "big"), "sha1")
        offset = digest[-1] & 15
        value = int.from_bytes(digest[offset:offset+4], "big") & 0x7fffffff
        if hmac.compare_digest(code, f"{value % 1_000_000:06d}"):
            found = counter
    return found


def enroll(store, secret, counter):
    # The setup code is already spent. No OTP or key goes into SQLite.
    store.put("totp", {"last": counter, "failures": 0, "retry": 0})
    settings.private_write(settings.TOTP_SECRET, secret + "\n")


def revoke(store):
    """Keep replay protection and failed attempts across a lock or re-pairing."""
    state = store.get("totp")
    if state and "grant" in state:
        del state["grant"]
        store.put("totp", state)


def _boot_id():
    # A monotonic timestamp is comparable across processes only within one boot.
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None


class Session:
    """Keep the original expiry across service restarts in this bot/owner database."""
    def __init__(self, store, hours):
        self.store = store
        self.hours = hours
        self.secret = settings.private_read(settings.TOTP_SECRET)
        state = store.get("totp")
        if not re.fullmatch(r"[A-Z2-7]{32}", self.secret) or not state:
            raise settings.SetupError("TOTP needs local setup. Run configure.py --totp enable.")
        self.expires = self.deadline = 0
        self.operations = set()
        if "grant" in state:
            self._restore(state)

    def _restore(self, state):
        grant = state["grant"]
        now = time.time()
        if (not isinstance(grant, dict) or type(grant.get("issued")) is not int
                or type(grant.get("expires")) is not int
                or type(grant.get("deadline")) not in (int, float)
                or not math.isfinite(grant["deadline"])
                or not grant["issued"] <= now < grant["expires"]
                or state["failures"] or state["retry"]):
            revoke(self.store)
            return
        # A shorter setting can cut the grant short, a longer one cannot renew it.
        expires = min(grant["expires"], grant["issued"] + self.hours * 3600)
        boot = _boot_id()
        deadline = time.monotonic() + (expires - now)
        if boot and grant.get("boot") == boot:
            deadline = min(deadline, grant["deadline"] - (grant["expires"] - expires))
        self.expires, self.deadline = expires, deadline
        if self.remaining():
            grant.update(expires=expires, deadline=deadline, boot=boot)
            self.store.put("totp", state)

    def attempts(self):
        """Return attempts left and the absolute retry time, or zero when allowed."""
        state = self.store.get("totp")
        if state["retry"] > time.time():
            return 0, state["retry"]
        return MAX_FAILURES - state["failures"], 0

    def remaining(self):
        if not self.expires:
            return 0
        left = min(self.expires - time.time(), self.deadline - time.monotonic())
        if left <= 0:
            self.expires = self.deadline = 0
            revoke(self.store)
            return 0
        return left

    def lock(self):
        self.expires = self.deadline = 0
        revoke(self.store)
        # Interrupt suspended operations, including rate-limited Telegram sends.
        for timeout in self.operations:
            if not timeout.expired():
                timeout.reschedule(0)

    def is_code(self, code, sent_at):
        """Recognize even a spent code in a delayed message without touching the grant."""
        return (type(sent_at) is int and 0 <= sent_at < 2**63
                and match(self.secret, code, sent_at) is not None)

    def verify(self, code, sent_at):
        if self.remaining():
            return False
        now = int(time.time())
        state = self.store.get("totp")
        if state["retry"] > now:
            return False
        counter = match(self.secret, code, now)
        if counter is None or counter <= state["last"] or not now - 60 <= sent_at <= now + 30:
            state["failures"] += 1
            if state["failures"] >= MAX_FAILURES:
                state.update(failures=0, retry=now + 300)
            self.store.put("totp", state)
            return False
        expires = now + self.hours * 3600
        deadline = time.monotonic() + self.hours * 3600
        grant = {"issued": now, "expires": expires, "deadline": deadline, "boot": _boot_id()}
        self.store.put("totp", {"last": counter, "failures": 0, "retry": 0, "grant": grant})
        self.expires, self.deadline = expires, deadline
        return True

    async def run(self, operation, *args):
        """Bound each foreground or background operation by this session's deadline."""
        left = self.remaining()
        if not left:
            return
        timeout = asyncio.timeout(left)
        try:
            async with timeout:
                self.operations.add(timeout)
                return await operation(*args)
        except TimeoutError:
            if not timeout.expired():
                raise
        finally:
            self.operations.discard(timeout)

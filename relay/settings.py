"""Private per-user configuration. This module never reads secrets at import time."""
import json
import os
import re
import stat
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

APP = "vscodex-telegram-relay"
CONFIG = Path.home() / ".config" / APP
STATE = Path.home() / ".local/state" / APP
TOKEN = CONFIG / "bot.token"
TOTP_SECRET = CONFIG / "totp.secret"
CONFIG_FILE = CONFIG / "config.toml"


class SetupError(Exception):
    """Only fixed, non-sensitive diagnostic text belongs in this exception."""


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise SetupError(f"Expected a private directory (0700): {path}")


def private_read(path):
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise SetupError(f"Expected an owner-only file (0600): {path.name}")
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise SetupError(f"Cannot read {path.name}. Run configure.py.") from None


def private_write(path, data):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(data)
    os.replace(out.name, path)


def validate_token(value):
    if not re.fullmatch(r"[0-9]{5,}:[a-zA-Z0-9_-]+", value):
        raise SetupError("Invalid Telegram credential. Use the bot token from BotFather.")
    return value


@dataclass(frozen=True)
class Settings:
    owner_id: int
    bot_id: int
    max_topics: int = 10
    timezone: str = "UTC"
    totp_enabled: bool = False
    totp_hours: int = 12

    def __post_init__(self):
        if any(type(n) is not int or not 0 < n < 2**53 for n in (self.owner_id, self.bot_id)):
            raise SetupError("owner_id and bot_id must be positive Telegram IDs.")
        if type(self.max_topics) is not int or not 1 <= self.max_topics <= 50:
            raise SetupError("max_topics must be an integer from 1 to 50.")
        if type(self.totp_enabled) is not bool:
            raise SetupError("totp_enabled must be true or false.")
        if type(self.totp_hours) is not int or not 1 <= self.totp_hours <= 168:
            raise SetupError("totp_hours must be an integer from 1 to 168.")
        try:
            ZoneInfo(self.timezone)
        except (ValueError, TypeError, ZoneInfoNotFoundError):
            raise SetupError("Invalid timezone. Use an IANA zone from tzdata.") from None

    @property
    def database(self):
        return STATE / f"relay-{self.bot_id}-{self.owner_id}.sqlite"


def save(config):
    private_dir(CONFIG)
    private_write(CONFIG_FILE,
        f"owner_id = {config.owner_id}\nbot_id = {config.bot_id}\n"
        f"max_topics = {config.max_topics}\ntimezone = {json.dumps(config.timezone)}\n"
        f"totp_enabled = {json.dumps(config.totp_enabled)}\ntotp_hours = {config.totp_hours}\n")


def load():
    private_dir(CONFIG)
    try:
        return Settings(**tomllib.loads(private_read(CONFIG_FILE)))
    except (tomllib.TOMLDecodeError, TypeError):
        raise SetupError("Invalid config.toml. Check the fields against config.example.toml.") from None

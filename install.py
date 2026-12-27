#!/usr/bin/python3
"""Offline, user-local installer. Never changes VS Code settings or starts a service."""
import json
import os
import platform
import sys
import tempfile
from pathlib import Path

# Report an unsupported interpreter before importing modules that require Python 3.11.
if (sys.version_info.major, sys.version_info.minor) < (3, 11):
    sys.exit("Python 3.11 or newer is required.")

import settings
from codex_link import executable

ROOT = Path(__file__).resolve().parent
DEST = Path.home() / ".local/share" / settings.APP
UNIT = settings.APP + ".service"
SYSTEMD = Path.home() / ".config/systemd/user"
FILES = ("LICENSE", "bot.py", "codex_link.py", "configure.py", "i18n.py", "formatting.py", "limits.py",
         "new_dialog.py", "questions.py", "queue_editor.py", "queue_ops.py", "chat_controls.py",
         "settings.py", "storage.py", "telegram_api.py", "attachments.py", "uploads.py",
         "totp.py", "ui.py", "vscode-bridge", "vendor/__init__.py", "vendor/qrcodegen.py")


def copy(name, directory):
    src = ROOT / name
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
        os.fchmod(out.fileno(), 0o700 if name == "vscode-bridge" else 0o600)
        out.write(src.read_bytes())
    os.replace(out.name, directory / name)


def install():
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise settings.SetupError("Use a Linux x86_64 environment in WSL.")
    if sys.executable != "/usr/bin/python3" and Path(sys.executable).resolve() != Path("/usr/bin/python3").resolve():
        raise settings.SetupError("Run /usr/bin/python3 install.py to use the service interpreter.")
    print("Bundled Codex:", executable())
    if len(os.fsencode(settings.STATE / "bridge/9999999.sock")) >= 108:
        raise settings.SetupError("The home path is too long for the Unix socket.")
    if ROOT == DEST:
        raise settings.SetupError("Run install.py from a separate checkout.")
    os.umask(0o077)
    settings.private_dir(DEST)
    settings.private_dir(DEST / "vendor")
    settings.private_dir(settings.CONFIG)
    settings.private_dir(settings.STATE)
    SYSTEMD.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        copy(name, DEST)
    copy(UNIT, SYSTEMD)
    print("Installed in", DEST)
    print("Merge this entry into VS Code User Settings (JSON):")
    print(json.dumps({"chatgpt.cliExecutable": str(DEST / "vscode-bridge")}, indent=2))
    print("For first setup run /usr/bin/python3 configure.py. See README for service commands.")


if __name__ == "__main__":
    try:
        install()
    except (OSError, settings.SetupError) as exc:
        sys.exit(str(exc))

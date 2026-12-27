"""One private Telegram owner per process. Only translate application copy."""
_language = "ru"


def set_language(value):
    if value not in ("ru", "en"):
        raise ValueError("Unsupported language")
    global _language
    _language = value


def language():
    return _language


def tr(ru, en):
    return en if _language == "en" else ru

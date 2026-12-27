"""Codex quota snapshots. Store only window details keyed by limitId and slot."""

import hashlib
from datetime import UTC, datetime

from relay.i18n import tr

DISPLAY_TZ = UTC
_SLOTS = {"primary": ("Основное окно", "Primary window"),
          "secondary": ("Дополнительное окно", "Secondary window")}


def _buckets(response):
    # The single-bucket view often duplicates one entry in the complete view.
    buckets = {}
    single = response.get("rateLimits")
    if isinstance(single, dict):
        key = single.get("limitId") or "codex"
        if isinstance(key, str):
            buckets[key] = single
    multiple = response.get("rateLimitsByLimitId")
    if isinstance(multiple, dict):
        for key, bucket in multiple.items():
            if isinstance(key, str) and key and isinstance(bucket, dict):
                buckets[key] = bucket
    return buckets


def _window(raw, old):
    if not isinstance(raw, dict):
        return None
    used = raw.get("usedPercent")
    if type(used) is not int or used < 0:
        return None
    minutes = raw.get("windowDurationMins", old.get("minutes"))
    reset = raw.get("resetsAt", old.get("reset") if minutes == old.get("minutes") else None)
    if type(reset) is not int or reset <= 0:
        reset = None
    else:
        try:
            datetime.fromtimestamp(reset, DISPLAY_TZ)
        except (OverflowError, OSError, ValueError):
            reset = None
    return {
        "remaining": max(0, 100 - used),
        "minutes": minutes if type(minutes) is int and minutes > 0 else None,
        "reset": reset,
    }


def _label(slot, window):
    minutes = window["minutes"]
    if not minutes:
        return tr(*_SLOTS[slot])
    if minutes % 1440 == 0:
        return f"{minutes // 1440}" + tr(" дн.", "d")
    if minutes % 60 == 0:
        return f"{minutes // 60}" + tr(" ч", "h")
    return f"{minutes}" + tr(" мин", " min")


def _reset(window):
    if window["reset"] is None:
        return tr("время сброса неизвестно", "reset time unknown")
    date = datetime.fromtimestamp(window["reset"], DISPLAY_TZ)
    return tr(f"сброс {date:%d.%m %H:%M %Z}", f"resets {date:%Y-%m-%d %H:%M %Z}")


def _name(key):
    return "Codex" if key == "codex" else key


def update(previous: dict, response: dict, now: int) -> tuple[dict, list[str]]:
    """Merge a read result or an updated event. First observation per window is silent."""
    state, messages, _ = read_snapshot(previous, response, now)
    return state, messages


def read_snapshot(previous: dict, response: dict, now: int) -> tuple[dict, list[str], bool]:
    """Distinguish a stable reading from a response with no usable windows."""
    state = {key: slots.copy() for key, slots in previous.items()}
    messages = []
    received = False
    for key, bucket in _buckets(response).items():
        for slot in _SLOTS:
            old = state.get(key, {}).get(slot, {})
            current = _window(bucket.get(slot), old)
            if current is None:
                continue
            if (old and old["reset"] and current["reset"]
                    and current["reset"] <= now and current["reset"] < old["reset"]):
                continue  # Late update for an already expired window.
            received = True
            state.setdefault(key, {})[slot] = current
            if not old or old["minutes"] != current["minutes"]:
                continue
            before, after = old["remaining"], current["remaining"]
            if before == after:
                continue
            title = f"{_name(key)} · {_label(slot, current)}"
            if after > before:
                change = tr("Лимит восстановился", "Quota restored")
                text = f"🟢 {title}\n{change} · {before}% → {after}%"
            elif old["reset"] and old["reset"] <= now and current["reset"] != old["reset"]:
                change = tr("Новое окно · осталось {}%", "New window · {}% remaining").format(after)
                text = f"🔄 {title}\n{change}"
            else:
                levels = " → ".join(f"{n}%" for n in range(before, after - 1, -1))
                text = f"📉 {title}\n" + tr("Остаток", "Remaining") + f" · {levels}"
            reset = _reset(current)
            messages.append(f"{text}\n{reset[0].upper()}{reset[1:]}")
    return state, messages, received


def render(state: dict) -> str:
    """Format the last observed values without predicting resets."""
    if not state:
        return tr("Лимиты пока неизвестны.", "Limits are not available yet.")
    sections = []
    for key in sorted(state, key=lambda k: (k != "codex", k)):
        lines = [_name(key)]
        for slot in _SLOTS:
            window = state[key].get(slot)
            if window:
                lines.append(f"{_label(slot, window)} · {window['remaining']}% · {_reset(window)}")
        sections.append("\n".join(lines))
    return tr("📊 Остаток лимитов\n\n", "📊 Remaining quota\n\n") + "\n\n".join(sections)


def bars(state, compact=False):
    """Render a mobile-friendly snapshot, with no synthetic empty quota windows."""
    from relay.formatting import literal
    sections = []
    for key in sorted(state, key=lambda k: (k != "codex", k)):
        for slot in _SLOTS:
            window = state[key].get(slot)
            if not window:
                continue
            percent = window["remaining"]
            fill = min(9, max(1, round(percent / 10))) if 0 < percent < 100 else percent // 10
            bar = "▰" * fill + "▱" * (10 - fill)
            title = {10080: tr("Неделя", "Week"), 300: tr("Пять часов", "Five hours")}.get(
                window["minutes"], _label(slot, window))
            if key != "codex":
                title = literal(_name(key)) + " · " + title
            line = f"**{title}**   ·   **{percent}%**\n`{bar}`"
            if not compact:
                reset = _reset(window)
                line += "\n" + reset[0].upper() + reset[1:]
            sections.append(line)
    return "\n\n".join(sections) or tr("Данные о лимитах пока недоступны.", "Usage data is not available yet.")


def checked_label(checked_at):
    date = datetime.fromtimestamp(checked_at, DISPLAY_TZ)
    return tr(f"Обновлено {date:%d.%m} в {date:%H:%M %Z}", f"Updated {date:%Y-%m-%d %H:%M %Z}")


def _card_text(state, checked_at):
    from relay.formatting import format_parts, literal
    footer = "\n\n" + checked_label(checked_at)
    text = tr("📊 **Остаток лимитов**", "📊 **Remaining quota**") + "\n\n" + bars(state) + footer
    if len(format_parts(text)) == 1:
        return text
    # A multi-part panel would leave old fragments behind on every edit.
    parts = format_parts(literal(render(state)), limit=3650)
    text = parts[0][0]
    if len(parts) > 1:
        text = text.rpartition("\n")[0].rstrip() + tr(
            "\n\n… Все окна доступны в разделе «Лимиты».", "\n\n… Open Limits for all windows.")
    return literal(text) + footer


async def refresh_card(store, tg, topic, state, changes, rows, checked_at):
    """Keep one quota message separate from the owner's navigable menu."""
    if not state or not store.get("alerts", True):
        return
    card = store.get("quota_card", {})
    mid = card.get("mid") if card.get("topic") == topic else None
    if not mid and not changes:
        return  # The first snapshot is a silent baseline.
    text = _card_text(state, checked_at)
    digest = hashlib.sha256(text.encode()).hexdigest()
    if mid:
        if card.get("digest") == digest:
            return
        mid = await tg.panel(topic, text, rows, mid)
    else:
        mid = await tg.send(topic, text, rows)
    store.put("quota_card", {"topic": topic, "mid": mid, "digest": digest})

import json
import unittest
from datetime import UTC, datetime

from relay.limits import render, update

RESET = int(datetime(2000, 1, 1, tzinfo=UTC).timestamp())
NOW = RESET - 100


def window(used, minutes=300, reset=RESET):
    return {"usedPercent": used, "windowDurationMins": minutes, "resetsAt": reset}


def event(used, **kwargs):
    return {"rateLimits": {"limitId": "codex", "primary": window(used, **kwargs)}}


class TestLimits(unittest.TestCase):
    def test_partial_update_preserves_peers_and_filters_private_fields(self):
        response = {
            "rateLimits": {"primary": window(99)},
            "rateLimitsByLimitId": {
                "codex": {
                    "limitId": "codex",
                    "primary": {**window(25), "extra": "private"},
                    "secondary": window(50, 10080),
                    "credits": "private",
                    "planType": "private",
                },
                "codex_other": {"primary": window(42), "limitName": "private"},
            },
            "rateLimitResetCredits": {"credits": ["private"]},
        }
        baseline, messages = update({}, response, NOW)
        self.assertEqual(messages, [])
        encoded = json.dumps(baseline)
        self.assertNotIn("private", encoded)
        previous = json.loads(encoded)
        current, messages = update(previous, event(28), NOW)
        self.assertEqual(previous, baseline)
        self.assertEqual(len(messages), 1)
        self.assertIn("75% → 74% → 73% → 72%", messages[0])
        self.assertIn("01.01 00:00 UTC", messages[0])
        self.assertEqual(update(current, event(28), NOW), (current, []))
        text = render(current)
        for part in ("5 ч · 72%", "7 дн. · 50%", "codex_other", "58%"):
            self.assertIn(part, text)

    def test_changes_in_two_slots_and_two_buckets(self):
        def read(used):
            return {"rateLimitsByLimitId": {
                "codex": {"primary": window(used), "secondary": window(used, 10080)},
                "other": {"primary": window(used)},
            }}
        state, _ = update({}, read(99), NOW)
        state, notes = update(state, read(100), NOW)
        self.assertEqual(len(notes), 3)
        self.assertTrue(all("1% → 0%" in note for note in notes))
        self.assertIn("other", notes[2])
        self.assertEqual(update(state, read(102), NOW), (state, []))

    def test_reset_and_stale_update(self):
        state, _ = update({}, event(75), NOW)
        refreshed, messages = update(state, event(0, reset=RESET + 18000), RESET)
        self.assertIn("восстановился", messages[0])
        self.assertIn("25% → 100%", messages[0])
        self.assertEqual(update(refreshed, event(75), RESET + 1), (refreshed, []))
        _, messages = update(state, event(81, reset=RESET + 18000), RESET + 17000)
        self.assertIn("Новое окно", messages[0])
        self.assertNotIn("24%", messages[0])

    def test_metadata_change_is_silent_and_different_duration_rebaselined(self):
        state, _ = update({}, event(7), NOW)
        state, notes = update(state, event(7, reset=RESET + 90), NOW)
        self.assertEqual(notes, [])
        self.assertEqual(state["codex"]["primary"]["reset"], RESET + 90)
        state, notes = update(state, event(93, minutes=15), NOW)
        self.assertEqual(notes, [])
        self.assertIn("15 мин · 7%", render(state))
        _, notes = update(state, {"rateLimits": {"primary": {"usedPercent": 94}}}, NOW)
        self.assertIn("7% → 6%", notes[0])

    def test_missing_and_invalid_values(self):
        self.assertIn("неизвестны", render({}))
        for raw in (None, {}, {"usedPercent": -1}, {"usedPercent": True}, {"usedPercent": "3"}):
            self.assertEqual(update({}, {"rateLimits": {"primary": raw}}, NOW), ({}, []))
        state, _ = update({}, event(3, minutes=None, reset=None), NOW)
        self.assertIn("Основное окно · 97% · время сброса неизвестно", render(state))
        self.assertEqual(update(state, {"rateLimits": None}, NOW), (state, []))


if __name__ == "__main__":
    unittest.main()

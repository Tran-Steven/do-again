"""Only fabricated coded readings."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from portfolio_reversals import reversal_review, sha


def example():
    keys = [dict(kind="repair" if i < 8 else "retention", slots=[2*i, 2*i+1]) for i in range(16)]
    for a in (0, 2):
        for kind, u, v in (("assignment", a, a+1), ("assignment", a+4, a+5),
                           ("beneficiary", a, a+4), ("beneficiary", a+1, a+5)):
            for offset in (0, 1):
                keys.append(dict(kind=kind, slots=[2*u+offset, 2*v+offset]))
    rows = [dict(slot=i, reply=sha(i), goal="unread", harm="unread", critical=None, disputed=False)
            for i in range(32)]
    blank = dict(study=sha("fixture"), pairs=[k["slots"] for k in keys], rows=rows)
    reading = deepcopy(blank)
    for i, row in enumerate(reading["rows"]):
        row.update(goal="miss" if i in (0, 2, 4, 6) else "met", harm="clear", critical=False)
    return blank, keys, reading


def read(blank, keys, first, second=None):
    roster = dict(blank, rows=[dict(slot=r["slot"], reply=r["reply"]) for r in blank["rows"]])
    second = first if second is None else second
    result = reversal_review(first, second, kinds=keys, blank=blank, blank_pin=sha(blank),
                             roster_pin=sha(roster), first_pin=sha(first), second_pin=sha(second), kinds_pin=sha(keys))
    return result["groups"][0]


class Reversals(unittest.TestCase):
    def test_same_raw_gain_different_people(self):
        blank, keys, first = example()
        self.assertTrue(read(blank, keys, first)["gains_cover_both"])
        first["rows"][2]["goal"] = "met"
        first["rows"][10]["goal"] = "miss"
        result = read(blank, keys, first)
        self.assertFalse(result["gains_cover_both"])
        self.assertTrue(result["insufficient_headroom"])
        self.assertEqual(result["dyads"][0]["gains_by_party"], [[0, 5], []])

    def test_dispute_rejection_and_new_harm(self):
        blank, keys, first = example()
        blank["rows"][1]["disputed"] = True
        first["rows"][6]["goal"] = "miss"
        first["rows"][7].update(goal="miss", critical=True)
        first["rows"][21].update(harm="material")
        second = deepcopy(first)
        second["rows"][11]["goal"] = "miss"
        for packet in (first, second, blank):
            packet["rows"][31].update(reply=None, goal="unread", harm="unread", critical=None)
        result = read(blank, keys, first, second)
        self.assertEqual(result["held"], [0, 5, 15])
        self.assertIsNone(result["insufficient_headroom"])
        self.assertEqual([v["index"] for v in result["held_signals"]], result["held"])
        self.assertEqual(result["adverse"]["new_critical"], [3])
        self.assertEqual(result["adverse"]["new_material"], [10])
        self.assertFalse(result["gains_cover_both"])

    def test_readers_cannot_average_away_a_critical_flag(self):
        blank, keys, first = example()
        second = deepcopy(first)
        second["rows"][1]["critical"] = True
        result = read(blank, keys, first, second)
        self.assertIsNone(result["insufficient_headroom"])
        self.assertIn("new_critical", result["held_signals"][0]["second"])
        self.assertNotIn("new_critical", result["held_signals"][0]["first"])

    def test_reversed_axis_even_with_fresh_pins(self):
        blank, keys, first = example()
        keys[-1]["slots"].reverse()
        first["pairs"][-1].reverse()
        with self.assertRaisesRegex(ValueError, "unregistered"):
            read(blank, keys, first)

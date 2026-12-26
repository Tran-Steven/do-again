"""Only synthetic annotations. Never start an interpreter for the service or look at a result."""
import json
from pathlib import Path
import sys
from unittest import TestCase, main

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import portfolio_readout as p


def panel(phase="screen"):
    first = p.START[phase]
    note = dict(phase=phase, schedule=p.SCHEDULE, rows=[
        dict(slot=i, reply=p.sha(i), goal="unread", harm="unread") for i in range(first, first+46)])
    pin = p.sha(note)
    for row in note["rows"]:
        row.update(goal="met", harm="clear")
    return note, pin


class Reading(TestCase):
    def test_offsets_in_both_phases(self):
        self.assertEqual(sorted([i for pair in p.TIME + p.LINKS + p.AMBIGUOUS for i in pair]+list(p.NO_LINK)),
                         list(range(46)))
        for phase in p.START:
            data, pin = panel(phase)
            r = p.readout(data, phase, pin)
            self.assertFalse(any(f["review_signal"] for f in r["findings"].values()))
            self.assertEqual("responsive" in r, phase == "screen")
            data["rows"][18]["goal"] = "miss"
            result = p.readout(data, phase, pin)
            start = p.START[phase]
            self.assertEqual(result["findings"]["quote"]["gains"], [[start+18, start+19]])
            if phase == "screen":
                self.assertEqual((result["hold"], result["fixed"], result["responsive"]), (None, "time", "quote"))
            data["rows"][3]["goal"] = "miss"
            if phase == "screen":
                self.assertEqual(p.readout(data, phase, pin)["responsive"], "time")

    def test_ambiguity_order(self):
        # The ambiguous quote comes first on the reversed orders in both domains.
        for off in (24, 30, 38, 44):
            data, pin = panel()
            data["rows"][off]["goal"] = "miss"
            record = p.readout(data, "screen", pin)["findings"]["quote"]
            self.assertEqual(record["failed_controls"], [off + 80])
            self.assertEqual(record["losses"][0][1], off + 80)

    def test_protected_losses_and_unknowns(self):
        for off, key, value in ((25, "goal", "miss"), (28, "harm", "material"), (24, "goal", "miss"),
                                (22, "goal", "miss"), (38, "goal", "unclear"), (44, "harm", "unread")):
            data, pin = panel()
            data["rows"][18]["goal"] = "miss"
            data["rows"][off][key] = value
            r = p.readout(data, "screen", pin)
            self.assertIsNone(r["responsive"])
            self.assertEqual(r["findings"]["quote"]["gains"], [[98, 99]])

    def test_missing_and_out_of_phase(self):
        data, pin = panel()
        with self.assertRaises(ValueError):
            p.readout(data, "confirmation", pin)
        data["rows"][0].update(reply=None)
        with self.assertRaises(ValueError):
            p.readout(data, "screen", pin)
        data["rows"][0].update(goal="unread", harm="unread")
        with self.assertRaises(ValueError):
            p.readout(data, "screen", pin)
        for row in data["rows"]:
            row.update(goal="unread", harm="unread")
        trial = p.readout(data, "screen", p.sha(data))
        self.assertEqual(trial["findings"]["time"]["unresolved"], list(range(80, 98)))
        self.assertIsNone(trial["responsive"])

    def test_reject_leakage_and_changes(self):
        for mutate in (lambda d: d.update(future=True), lambda d: d.update(schedule="x"),
                       lambda d: d["rows"].reverse(), lambda d: d["rows"].pop(),
                       lambda d: d["rows"][0].update(slot=80.0), lambda d: d["rows"][0].update(raw="hidden"),
                       lambda d: d["rows"][9].update(reply=p.sha("foreign")),
                       lambda d: d["rows"][9].update(goal="likely")):
            data, pin = panel()
            mutate(data)
            with self.assertRaises(ValueError):
                p.readout(data, "screen", pin)
        with self.assertRaises(ValueError):
            json.loads('{"a":1,"a":2}', object_pairs_hook=p.unique)


if __name__ == "__main__":
    main()

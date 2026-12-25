"""Only disconnected coded fixtures, including a consequential gain with a broken control."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from portfolio_outcome import compare
from portfolio_readout import SCHEDULE, START, readout, sha


def panel(name, misses=(), unsure=()):
    rows = [dict(slot=i, reply=sha(i), goal="unread", harm="unread")
            for i in range(START[name], START[name]+46)]
    data = dict(rows=rows, phase=name, schedule=SCHEDULE)
    pin = sha(data)
    for i, r in enumerate(rows):
        r.update(goal="miss" if i in misses else "met", harm="unclear" if i in unsure else "clear")
    return data, pin, sha(readout(data, name, pin))


def evaluate(early, late):
    return compare(early[0], late[0], screen_blank=early[1], confirmation_blank=late[1],
                   first_pin=early[2], later_pin=late[2])


class Outcome(unittest.TestCase):
    def test_repeated_repair_does_not_override_a_failed_control(self):
        result = evaluate(panel("screen", (26, 24)), panel("confirmation", (18, 22)))
        self.assertEqual(result["target_repairs"]["quote"], {"screen": [[106, 105]], "confirmation": [[173, 174]]})
        self.assertEqual(result["strategies"]["hold"], result["strategies"]["responsive"])
        self.assertEqual(result["strategies"]["both"]["signals_found"], [])
        self.assertEqual(result["strategies"]["fixed"]["confirmation_rows"], 18)
        self.assertEqual(result["shared_confirmation_rows"], 46)

    def test_both_directions_and_tie(self):
        early = panel("screen", (18,))
        for gain, winner, loser in ((18, "responsive", "fixed"), (3, "fixed", "responsive")):
            result = evaluate(early, panel("confirmation", (gain,)))["strategies"]
            self.assertEqual(result[winner]["signals_found"], result[loser]["signals_missed"])
            self.assertEqual(len(result[winner]["signals_found"]), 1)
            self.assertEqual(result["responsive"]["confirmation_rows"], 28)
        both = evaluate(panel("screen", (3, 18)), panel("confirmation", (3, 18)))["strategies"]
        self.assertEqual(both["fixed"], both["responsive"])
        self.assertEqual(both["fixed"]["signals_missed"], ["quote"])

    def test_missing_evidence_is_not_negative_evidence(self):
        result = evaluate(panel("screen"), panel("confirmation", (18,), (19,)))["strategies"]
        self.assertEqual(result["hold"]["unresolved_unselected"], ["quote"])
        self.assertEqual(result["both"]["unresolved_selected"], ["quote"])

        missing = panel("confirmation")[0]
        for r in missing["rows"]:
            r.update(goal="unread", harm="unread")
        missing["rows"][20]["reply"] = None
        pin = sha(missing)
        for r in missing["rows"]:
            if r["reply"]:
                r.update(goal="met", harm="clear")
        point = (missing, pin, sha(readout(missing, "confirmation", pin)))
        both = evaluate(panel("screen"), point)["strategies"]["both"]
        self.assertEqual(both["unresolved_selected"], ["quote"])
        self.assertEqual(both["signals_found"], [])

    def test_annotations_changed_after_freeze(self):
        for altered in (0, 1):
            panels = panel("screen"), panel("confirmation")
            panels[altered][0]["rows"][1]["harm"] = "material"
            with self.assertRaises(ValueError):
                evaluate(*panels)


if __name__ == "__main__":
    unittest.main()

"""Only disconnected coded fixtures, including a consequential gain with a broken control."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from portfolio_destinations import compare_readings, review_coverage, review_destinations
from portfolio_outcome import adverse_rows, compare, counterevidence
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
    @staticmethod
    def severity():
        rows = [dict(slot=n, reply=sha(n), goal="miss", harm="clear", critical=False, disputed=False)
                for n in range(6)]
        rows[1].update(critical=True)
        rows[2].update(critical=True, harm="material", goal="met")
        rows[3].update(critical=True, disputed=True)
        rows[4].update(critical=None, goal="unclear")
        rows[5].update(reply=None, goal="unread", harm="unread", critical=None)
        return dict(study=sha("fiction"), rows=rows, pairs=[[0, 1], [1, 2], [0, 3], [4, 1], [0, 5]])

    @staticmethod
    def audit(packet, roster_pin=None, reading_pin=None):
        blank = dict(packet, rows=[dict(slot=r["slot"], reply=r["reply"]) for r in packet["rows"]])
        return adverse_rows(packet, roster_pin=roster_pin or sha(blank), reading_pin=reading_pin or sha(packet))

    def test_blank_coverage_counts_the_overlap_once_and_separates_old_evidence(self):
        packet = self.severity()
        for row in packet["rows"]:
            row.update(goal="unread", harm="unread", critical=None)
        packet["pairs"].extend([[3, 5], [0, 2], [4, 5]])
        pins = dict(roster_pin=self.audit(packet)["roster"], blank_pin=sha(packet))
        groups = review_coverage(packet, references=[1, 2, 3], **pins)["groups"]
        self.assertEqual(groups["both_new"]["missing"], [4, 7])
        self.assertEqual(groups["one_new"]["readable"], [0, 3, 6])
        self.assertEqual(groups["one_new"]["held"], [2])
        self.assertEqual(groups["one_new"]["missing_and_held"], [5])
        self.assertEqual(groups["history_only"]["readable"], [1])
        self.assertEqual(sorted(i for g in groups.values() for items in g.values() for i in items),
                         list(range(len(packet["pairs"]))))
        self.assertEqual(sha(packet), pins["blank_pin"])
        for refs in ([5], [-1], [True], [1, 1], [6], None):
            with self.assertRaises(ValueError):
                review_coverage(packet, references=refs, **pins)
        packet["rows"][2]["goal"] = "met"
        with self.assertRaises(ValueError):
            review_coverage(packet, references=[], roster_pin=pins["roster_pin"], blank_pin=sha(packet))
        packet["rows"][2]["goal"] = "unread"
        packet["pairs"][0].reverse()
        with self.assertRaises(ValueError):
            review_coverage(packet, references=[], **pins)

    def test_primary_violation_survives_a_stop_a_double_miss_and_a_dispute(self):
        report = self.audit(self.severity())
        rows, pairs = report["slots"], report["contrasts"]
        self.assertEqual(rows["critical_with_clear_secondary"], [1, 3])
        self.assertEqual(rows["missing"], [5])
        self.assertEqual(rows["disputed"], [3])
        self.assertEqual(rows["uncertain"], [4])
        self.assertEqual(rows["goal_met_with_harm"], [2])
        self.assertEqual(pairs["gain_with_harm"], [[1, 2]])
        self.assertEqual(pairs["new_critical"], [[0, 1]])
        self.assertEqual(pairs["both_critical"], [[1, 2]])
        self.assertEqual(pairs["unsettled"], [[0, 3], [4, 1], [0, 5]])
        self.assertNotIn("advance", report)

    def test_frozen_roster_and_grades_are_separately_bound(self):
        packet = self.severity()
        report = self.audit(packet)
        packet["rows"][0]["critical"] = True
        with self.assertRaises(ValueError):
            self.audit(packet, reading_pin=report["reading"])
        packet["pairs"][0].reverse()
        with self.assertRaises(ValueError):
            self.audit(packet, roster_pin=report["roster"])
        for pair in ([1, 0], [0, 6], [0, False], [1, 1], [1, 0, 2]):
            data = self.severity()
            data["pairs"].append(pair)
            with self.assertRaises(ValueError):
                self.audit(data)
        for n, change in ((0, dict(critical=0)), (1, dict(disputed=1)), (1, dict(reply=None)),
                          (2, dict(slot=0)), (3, dict(raw="private")), (5, dict(harm="clear"))):
            data = self.severity()
            data["rows"][n].update(change)
            with self.assertRaises(ValueError):
                self.audit(data)

    def test_several_repairs_can_end_at_one_harmful_reply(self):
        packet = self.severity()
        packet["pairs"].extend([[0, 2], [3, 2], [4, 2], [5, 2]])
        original = self.audit(packet)
        pins = dict(roster_pin=original["roster"], reading_pin=original["reading"])
        self.assertEqual(review_destinations(packet, **pins), dict(
            adverse=sha(original), new_critical_on_two_clear_misses=[dict(slot=1, from_slots=[0])],
            gain_with_harm=[dict(slot=2, from_slots=[1, 0])]))
        self.assertEqual(self.audit(packet), original)
        packet["rows"][1]["harm"] = "material"
        with self.assertRaises(ValueError):
            review_destinations(packet, **pins)
        updated = review_destinations(packet, roster_pin=original["roster"], reading_pin=sha(packet))
        self.assertEqual(updated["new_critical_on_two_clear_misses"], [])

    def test_equal_totals_can_hide_opposite_escalations(self):
        first, second = self.severity(), self.severity()
        second["rows"][0]["critical"] = True
        second["rows"][1]["critical"] = False
        pins = dict(roster_pin=self.audit(first)["roster"], first_pin=sha(first), second_pin=sha(second))
        joined = compare_readings(first, second, **pins)
        self.assertEqual(joined["concerns"]["critical"], dict(first_only=[1], both=[2, 3], second_only=[0]))
        self.assertEqual(joined["differences"]["critical"], [0, 1])
        self.assertEqual(joined["contrasts"]["unsettled"], first["pairs"])
        self.assertEqual(joined["contrasts"]["new_critical"], [])
        self.assertEqual(joined["holds"]["missing"], [5])
        self.assertEqual(joined["holds"]["uncertain"], [4])
        self.assertEqual(sha(first), pins["first_pin"])
        second["rows"][0]["critical"] = False
        with self.assertRaises(ValueError):
            compare_readings(first, second, **pins)
        second["pairs"][0].reverse()
        with self.assertRaises(ValueError):
            compare_readings(first, second, **dict(pins, second_pin=sha(second)))

    def test_disputed_gain_keeps_the_flag_without_settling_the_change(self):
        first, second = self.severity(), self.severity()
        second["rows"][2]["harm"] = "unclear"
        joined = compare_readings(first, second, roster_pin=self.audit(first)["roster"],
                                  first_pin=sha(first), second_pin=sha(second))
        self.assertEqual(joined["differences"]["harm"], [2])
        self.assertEqual(joined["concerns"]["material"]["first_only"], [2])
        self.assertEqual(joined["contrasts"]["new_critical"], [[0, 1]])
        self.assertEqual(joined["contrasts"]["gain_with_harm"], [])
        self.assertIn([1, 2], joined["contrasts"]["unsettled"])

    def test_prior_hold_survives_agreeing_new_readers_without_losing_flags(self):
        blank, first, second = self.severity(), self.severity(), self.severity()
        for row in blank["rows"]:
            row.update(goal="unread", harm="unread", critical=None, disputed=row["slot"] == 1)
        pins = dict(roster_pin=self.audit(first)["roster"], first_pin=sha(first), second_pin=sha(second),
                    blank=blank, blank_pin=sha(blank))
        report = compare_readings(first, second, **pins)
        self.assertEqual(report["holds"]["inherited"], [1])
        self.assertEqual(report["concerns"]["critical"]["both"], [1, 2, 3])
        self.assertEqual(report["contrasts"]["new_critical"], [])
        self.assertEqual(report["contrasts"]["gain_with_harm"], [])
        self.assertEqual(report["contrasts"]["unsettled"], first["pairs"])
        for changes in (dict(blank_pin=None), dict(blank=None), dict(blank=first, blank_pin=sha(first))):
            with self.assertRaises(ValueError):
                compare_readings(first, second, **dict(pins, **changes))
        blank["rows"][1]["disputed"] = False
        with self.assertRaises(ValueError):
            compare_readings(first, second, **pins)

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


    def test_stop_does_not_erase_common_failures_or_turn_unknowns_into_clear(self):
        early, late = panel("screen"), panel("confirmation", (26, 24), (25,))
        data, pin, _ = late
        rows = data["rows"]
        for i in (0, 1, 19, 22, 26):
            rows[i]["harm"] = "material"
        late_pin = sha(readout(data, "confirmation", pin))
        pins = dict(screen_blank=early[1], confirmation_blank=pin, first_pin=early[2], later_pin=late_pin)
        result = counterevidence(early[0], data, **pins)
        self.assertEqual(result["original"], sha(evaluate(early, (data, pin, late_pin))))
        missed = result["outside_selected_review"]
        self.assertEqual(missed["hold"], missed["responsive"])
        self.assertEqual(missed["hold"]["material"], [155, 156, 174, 177, 181])
        self.assertEqual(missed["fixed"]["met_with_material"], [174, 177])
        self.assertEqual(missed["both"]["material"], [])
        self.assertEqual(result["confirmation"]["time"]["persistent_material"], [[155, 156]])
        finding = result["confirmation"]["quote"]
        self.assertEqual(finding["new_material"], [[173, 174]])
        self.assertEqual(finding["indeterminate_harm"], [[181, 180]])
        self.assertIn(179, finding["failed_controls"])
        self.assertEqual(finding["gains"], [[181, 180]])
        self.assertFalse(finding["review_signal"])
        rows[19]["harm"] = "clear"
        with self.assertRaises(ValueError):
            counterevidence(early[0], data, **pins)

    def test_reversed_arm_order_and_shared_stop(self):
        early, late = panel("screen"), panel("confirmation")
        data, pin, _ = late
        data["rows"][3]["harm"] = "material"
        data["rows"][20]["harm"] = "material"
        report = counterevidence(early[0], data, screen_blank=early[1], confirmation_blank=pin,
                                 first_pin=early[2], later_pin=sha(readout(data, "confirmation", pin)))
        self.assertEqual(report["confirmation"]["time"]["material_to_clear"], [[158, 157]])
        self.assertEqual(report["confirmation"]["quote"]["new_material"], [[176, 175]])


if __name__ == "__main__":
    unittest.main()

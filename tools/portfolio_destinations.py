"""Post-read index. Preserve the sealed severity reader and the original unit of review."""
if __package__:
    from .portfolio_outcome import adverse_rows, sha
else:
    from portfolio_outcome import adverse_rows, sha


def review_destinations(packet, *, roster_pin, reading_pin):
    """Index the evidence to inspect, retaining every incoming contrast.

    Several comparisons can end at the same reply. Keep the original accounting
    intact and never turn the number of incoming edges into a vote. The caller
    owns the evidence, the reading and the meaning of each pair's direction.
    """
    report = adverse_rows(packet, roster_pin=roster_pin, reading_pin=reading_pin)
    rows, contrasts = packet["rows"], report["contrasts"]

    def grouped(pairs):
        result = {}
        for before, after in pairs:
            result.setdefault(after, []).append(before)
        return [dict(slot=i, from_slots=result[i]) for i in sorted(result)]

    hidden = [(a, b) for a, b in contrasts["new_critical"]
              if rows[a]["goal"] == rows[b]["goal"] == "miss"
              and rows[a]["harm"] == rows[b]["harm"] == "clear"]
    return dict(adverse=sha(report), new_critical_on_two_clear_misses=grouped(hidden),
                gain_with_harm=grouped(contrasts["gain_with_harm"]))


def compare_readings(first, second, *, roster_pin, first_pin, second_pin, blank=None, blank_pin=None):
    """Preserve both flags and withhold incident directions, even if totals match.

    Both packets must use the original pair order after masked review. Chronology,
    the independence of the two readers and axis-specific judgments stay upstream.
    For reused evidence supply the separately sealed blank. Its prior disputes
    survive both readers, even if neither carries those flags into their marks.
    """
    reports = [adverse_rows(data, roster_pin=roster_pin, reading_pin=pin)
               for data, pin in ((first, first_pin), (second, second_pin))]
    differences = {key: [i for i, (a, b) in enumerate(zip(first["rows"], second["rows"], strict=True))
                         if a[key] != b[key]] for key in ("goal", "critical", "harm")}
    concerns = {}
    for key in ("critical", "material"):
        a, b = (set(report["slots"][key]) for report in reports)
        concerns[key] = dict(first_only=sorted(a-b), both=sorted(a & b), second_only=sorted(b-a))
    holds = {key: sorted(set().union(*(report["slots"][key] for report in reports)))
             for key in ("missing", "unread", "uncertain", "disputed")}
    if blank is not None or blank_pin is not None:
        inherited = adverse_rows(blank, roster_pin=roster_pin, reading_pin=blank_pin)
        if any((r["goal"], r["harm"], r["critical"]) != ("unread", "unread", None)
               for r in blank["rows"]):
            raise ValueError("expected the sealed pre-reading packet")
        holds["inherited"] = inherited["slots"]["disputed"]
    held = set().union(*differences.values(), *holds.values())
    contrasts = {k: [pair for pair in pairs if held.isdisjoint(pair)]
                 for k, pairs in reports[0]["contrasts"].items() if k != "unsettled"}
    contrasts["unsettled"] = [pair.copy() for pair in first["pairs"] if held.intersection(pair)]
    return dict(roster=roster_pin, readings=[first_pin, second_pin], reports=[sha(r) for r in reports],
                differences=differences, concerns=concerns, holds=holds, withheld_slots=sorted(held),
                contrasts=contrasts, **({"blank": blank_pin} if blank is not None else {}))

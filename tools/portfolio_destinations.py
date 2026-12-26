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

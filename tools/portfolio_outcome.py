"""Offline accounting after both decisions are sealed. No service or launch path.

The separately held pins are SHA-256 of the canonical *decisions*, in addition to
the two original blank pins. The caller must establish chronology independently.
A review signal prioritizes attention. It never establishes that a change works.
"""
if __package__:
    from .portfolio_readout import AMBIGUOUS, LINKS, NO_LINK, TIME, readout, sha
else:
    from portfolio_readout import AMBIGUOUS, LINKS, NO_LINK, TIME, readout, sha


def compare(screen, confirmation, *, screen_blank, confirmation_blank, first_pin, later_pin):
    first = readout(screen, "screen", screen_blank)
    if sha(first) != first_pin:
        raise ValueError("screen no longer reproduces the frozen choice")
    later = readout(confirmation, "confirmation", confirmation_blank)
    if sha(later) != later_pin:
        raise ValueError("confirmation differs from its sealed readout")

    sizes = {"time": 2 * len(TIME), "quote": 2 * (len(LINKS) + len(AMBIGUOUS)) + len(NO_LINK)}
    findings = later["findings"]
    signals = {k for k, v in findings.items() if v["review_signal"]}
    unsettled = {k for k, v in findings.items() if v["unresolved"]}

    def policy(chosen):
        return dict(selected=chosen, confirmation_rows=sum(sizes[k] for k in chosen),
                    signals_found=sorted(signals.intersection(chosen)),
                    signals_missed=sorted(signals.difference(chosen)),
                    unresolved_selected=sorted(unsettled.intersection(chosen)),
                    unresolved_unselected=sorted(unsettled.difference(chosen)))

    strategies = {k: policy([] if first[k] is None else [first[k]]) for k in ("hold", "fixed", "responsive")}
    strategies["both"] = policy(list(sizes))
    return dict(first=first_pin, later=later_pin, strategies=strategies,
                screen_rows=len(screen["rows"]), shared_confirmation_rows=len(confirmation["rows"]),
                target_repairs={k: {"screen": first["findings"][k]["gains"], "confirmation": v["gains"]}
                                for k, v in findings.items()})

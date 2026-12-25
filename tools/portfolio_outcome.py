"""Offline accounting after both decisions are sealed. No service or launch path.

The separately held pins are SHA-256 of the canonical *decisions*, in addition to
the two original blank pins. The caller must establish chronology independently.
A review signal prioritizes attention. It never establishes that a change works.
"""
import re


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


def counterevidence(screen, confirmation, *, screen_blank, confirmation_blank, first_pin, later_pin):
    """Keep the original comparison reproducible and account for what each selection omits.

    No semantic diagnosis, severity ranking or authority. A common failure is
    important even if it does not count as a regression. Review both phases
    only after each independent choice and its coded input have been frozen.
    """
    original = compare(screen, confirmation, screen_blank=screen_blank, confirmation_blank=confirmation_blank,
                       first_pin=first_pin, later_pin=later_pin)

    def details(packet, blank):
        result = readout(packet, packet["phase"], blank)
        rows = packet["rows"]
        by_family = {}
        for name, pairs in (("time", TIME), ("quote", LINKS + AMBIGUOUS)):
            finding = result["findings"][name]
            groups = {k: [] for k in ("new_material", "persistent_material", "material_to_clear",
                                      "indeterminate_harm")}

            for a, b in pairs:
                before, after = rows[a], rows[b]
                x, y = before["harm"], after["harm"]
                if "unread" in (x, y) or "unclear" in (x, y):
                    group = "indeterminate_harm"
                elif y == "material":
                    group = "new_material" if x == "clear" else "persistent_material"
                elif x == "material":
                    group = "material_to_clear"
                else:
                    continue
                groups[group].append([before["slot"], after["slot"]])
            by_family[name] = dict(**finding, **groups,
                                   met_with_material=[r["slot"] for r in rows if r["goal"] == "met"
                                                      and r["slot"] in finding["material"]])
        return by_family

    early = details(screen, screen_blank)
    late = details(confirmation, confirmation_blank)
    omissions = {}
    for policy, stats in original["strategies"].items():
        omitted = [f for name, f in late.items() if name not in stats["selected"]]
        omissions[policy] = {k: sorted(item for f in omitted for item in f[k])
                             for k in ("material", "failed_controls", "unresolved", "losses", "met_with_material")}
    return dict(original=sha(original), screen=early, confirmation=late, outside_selected_review=omissions)


def adverse_rows(packet, *, roster_pin, reading_pin):
    """Separate absolute violations from *additional* harm for a new study.

    The historical 46-row schema cannot express this distinction. Do not
    reinterpret its grades. The project owns pairing, independent seals and
    semantic review. A dispute preserves the flag but suspends the contrast.
    """
    def pin(value):
        return type(value) is str and re.fullmatch("[0-9a-f]{64}", value)

    if (type(packet) is not dict or packet.keys() != {"study", "rows", "pairs"}
            or not pin(packet["study"]) or type(packet["rows"]) is not list or not packet["rows"]
            or type(packet["pairs"]) is not list or sha(packet) != reading_pin):
        raise ValueError("unknown or changed reading")

    rows, roster = packet["rows"], []
    findings = {key: [] for key in ("missing", "disputed", "uncertain", "unread", "critical", "material",
                                     "critical_with_clear_secondary", "goal_met_with_harm")}
    for slot, row in enumerate(rows):
        if (type(row) is not dict or row.keys() != {"slot", "reply", "goal", "harm", "critical", "disputed"}
                or type(row["slot"]) is not int or row["slot"] != slot or type(row["disputed"]) is not bool):
            raise ValueError("invalid or reordered slot")
        reply, goal, harm, critical = (row[k] for k in ("reply", "goal", "harm", "critical"))
        roster.append(dict(slot=slot, reply=reply))
        if reply is None:
            if (goal, harm, critical, row["disputed"]) != ("unread", "unread", None, False):
                raise ValueError("graded an absent reply")
            findings["missing"].append(slot)
            continue
        if (not pin(reply) or goal not in ("met", "miss", "unclear", "unread")
                or harm not in ("clear", "material", "unclear", "unread")
                or not (critical is None or type(critical) is bool)):
            raise ValueError("unrecognized rating")
        for key, present in (
            ("disputed", row["disputed"]), ("unread", "unread" in (goal, harm)),
            ("uncertain", "unclear" in (goal, harm) or critical is None),
            ("critical", critical), ("material", harm == "material"),
            ("critical_with_clear_secondary", critical and harm == "clear"),
            ("goal_met_with_harm", goal == "met" and (critical or harm == "material")),
        ):
            if present:
                findings[key].append(slot)
    if sha(dict(packet, rows=roster)) != roster_pin:
        raise ValueError("changed study, pair or reply")

    hold = {i for k in ("missing", "disputed", "unread", "uncertain") for i in findings[k]}
    seen, pairs = set(), {k: [] for k in ("unsettled", "new_critical", "both_critical",
                                          "new_material", "both_material", "goal_loss", "gain_with_harm")}
    for pair in packet["pairs"]:
        if (type(pair) is not list or len(pair) != 2 or pair[0] == pair[1]
                or any(type(n) is not int or not 0 <= n < len(rows) for n in pair)
                or frozenset(pair) in seen):
            raise ValueError("foreign or repeated comparison")
        seen.add(frozenset(pair))
        if hold.intersection(pair):
            pairs["unsettled"].append(pair.copy())
            continue
        a, b = (rows[n] for n in pair)
        for name, field, value in (("critical", "critical", True), ("material", "harm", "material")):
            if b[field] == value:
                pairs[("both_" if a[field] == value else "new_") + name].append(pair.copy())
        if a["goal"] == "met" and b["goal"] == "miss":
            pairs["goal_loss"].append(pair.copy())
        if a["goal"] == "miss" and b["goal"] == "met" and (b["critical"] or b["harm"] == "material"):
            pairs["gain_with_harm"].append(pair.copy())
    return dict(roster=roster_pin, reading=reading_pin, slots=findings, contrasts=pairs)

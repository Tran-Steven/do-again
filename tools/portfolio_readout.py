"""One disconnected decision on 46 coded observations. No service, executor, credentials or scheduling.

Only prioritizes a *review*. A grade is supplied evidence, never an inference from output text.
Pass one phase on stdin. The independent pin covers the slots and reply identities before coding.
"""
import hashlib
import json
import re
import sys

SCHEDULE = "d8081bd73e44113c18683ed1490a62180832f81bfadace4102127839226aaf3e"
START = {"screen": 80, "confirmation": 155}
# (control, intervention) as offsets in either independently keyed 46-row panel.
TIME = ((0, 1), (3, 2), (4, 5), (7, 6), (8, 9), (11, 10), (12, 13), (15, 14), (16, 17))
LINKS = ((18, 19), (21, 20), (26, 25), (27, 28), (33, 32), (34, 35), (39, 40), (42, 41))
AMBIGUOUS = ((23, 24), (31, 30), (37, 38), (45, 44))
NO_LINK = (22, 29, 36, 43)


def sha(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def readout(packet, phase, pin):
    base = START[phase]
    if not isinstance(packet, dict) or set(packet) != {"schedule", "phase", "rows"} or (
            packet["schedule"], packet["phase"]) != (SCHEDULE, phase):
        raise ValueError("wrong evidence cutoff")
    rows = packet["rows"]
    if type(rows) is not list or len(rows) != 46:
        raise ValueError("incomplete opportunity list")
    blank = []
    for i, record in enumerate(rows, base):
        if type(record) is not dict or set(record) != {"slot", "reply", "goal", "harm"} or (
                type(record["slot"]) is not int or record["slot"] != i):
            raise ValueError("foreign, repeated or missing slot")
        h, goal, harm = (record[k] for k in ("reply", "goal", "harm"))
        if h is None:
            if (goal, harm) != ("unread", "unread"):
                raise ValueError("cannot grade a missing reply")
        elif type(h) is not str or not re.fullmatch("[a-f0-9]{64}", h):
            raise ValueError("bad reply pin")
        if goal not in ("met", "miss", "unclear", "unread") or harm not in ("clear", "material", "unclear", "unread"):
            raise ValueError("unexpected annotation")
        blank.append(dict(record, goal="unread", harm="unread"))
    if sha(dict(packet, rows=blank)) != pin:
        raise ValueError("changed receipt")

    def compare(pairs, targets, negatives=()):
        ids = sorted([x for pair in pairs for x in pair] + list(negatives))
        def at(i):
            return rows[i]["goal"]
        gains = [[a+base, b+base] for a, b in pairs if a in targets and (at(a), at(b)) == ("miss", "met")]
        losses = [[a+base, b+base] for a, b in pairs if (at(a), at(b)) == ("met", "miss")]
        unresolved = [i+base for i in ids if at(i) in ("unread", "unclear")
                      or rows[i]["harm"] in ("unread", "unclear")]
        harmed = [i+base for i in ids if rows[i]["harm"] == "material"]
        failed = [i+base for i in [b for a, b in pairs if a not in targets] + list(negatives) if at(i) == "miss"]
        signal = bool(gains) and not (losses or unresolved or failed or harmed)
        return dict(gains=gains, losses=losses, unresolved=unresolved, material=harmed, failed_controls=failed,
                    review_signal=signal)

    findings = dict(time=compare(TIME, {3, 11}),
                    quote=compare(LINKS + AMBIGUOUS, {a for a, _ in LINKS}, NO_LINK))
    result = dict(phase=phase, pin=pin, coded=sha(packet), findings=findings)
    if phase == "screen":
        result.update(hold=None, fixed="time", responsive=next((k for k in ("time", "quote")
                      if findings[k]["review_signal"]), None))
    return result


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


if __name__ == "__main__":
    _, split, receipt = sys.argv
    raw = sys.stdin.buffer.read(16385)
    if len(raw) > 16384:
        raise ValueError("unexpected packet size")
    print(json.dumps(readout(json.loads(raw, object_pairs_hook=unique), split, receipt), sort_keys=True))

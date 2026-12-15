"""The only request and byte identity admitted by the one-request source fixture."""
from __future__ import annotations

from datetime import timedelta
import hashlib
import json
import re

from .schema import OperatorError, canonical_json, parse_utc, request_fingerprint, validate_request

NAME = "do-again-chat-route.json"
DATA = b'{"surface":"Chat","model":"GPT-6.2","effort":"High"}\n'
SHA256 = "889bc74d28b2d00d8d206eb57aaf10ba40a9c5583e34227aad80509424baeb79"
ROUTE = json.loads(DATA)


def identity(rid: str, fingerprint: str) -> None:
    if (not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{7,159}", rid)
            or not isinstance(fingerprint, str) or not re.fullmatch("[a-f0-9]{64}", fingerprint)):
        raise OperatorError("missing reviewed canary identity")


def validate(request: dict, rid: str, fingerprint: str, *, fresh: bool = True) -> None:
    identity(rid, fingerprint)
    if (not isinstance(request, dict) or request_fingerprint(request) != fingerprint
            or request.get("request_id") != rid or type(request.get("schema_version")) is not int
            or request.get("schema_version") != 1
            or set(request) != {"schema_version", "request_id", "issued_at_utc", "expires_at_utc",
                                "operation", "args", "expected", "limits"}
            or request["operation"] != "read_file"
            or request["args"] != {"path": "$REPO/" + NAME, "mode": "head", "max_bytes": 53}
            or type(request["args"]["max_bytes"]) is not int
            or request["limits"] != {"timeout_seconds": 30}
            or type(request["limits"]["timeout_seconds"]) is not int
            or not isinstance(request["expected"], dict)
            or set(request["expected"]) != {"repo_head", "repo_branch", "repo_dirty"}
            or request["expected"].get("repo_branch") != "main"
            or request["expected"].get("repo_dirty") is not False
            or not isinstance(request["expected"].get("repo_head"), str)
            or not re.fullmatch("[0-9a-f]{40}", request["expected"]["repo_head"])
            or parse_utc(request["expires_at_utc"]) - parse_utc(request["issued_at_utc"]) != timedelta(minutes=5)):
        raise OperatorError("request differs from the reviewed read-only fixture")
    if fresh:
        validate_request(request, max_ttl_seconds=300, max_future_skew_seconds=0)


def expected_result(data: bytes) -> dict:
    if len(data) != 53 or data != DATA or hashlib.sha256(data).hexdigest() != SHA256:
        raise OperatorError("read-only fixture bytes differ")
    return {"path": "$REPO/" + NAME, "size_bytes": len(data), "sha256": SHA256, "content": data.decode()}


CONTROL = "read-fixture-control"
ORIGIN = "https://github.com/Tran-Steven/do-again-read-fixture.git"
SETTINGS = b'[do_again]\nbrowser = true\nremote = "origin"\ncontrol_branch = "read-fixture-control"\n'
POLICY = canonical_json({"allowed_operations": ["read_file"], "max_request_ttl_seconds": 300,
                         "absolute_timeout_seconds": 30}) + b"\n"


def _oid(kind: str, data: bytes) -> str:
    return hashlib.sha1(f"{kind} {len(data)}\0".encode() + data).hexdigest()


BLOB = _oid("blob", DATA)
TREE = _oid("tree", b"100644 " + NAME.encode() + b"\0" + bytes.fromhex(BLOB))
AUTHOR = b"Fixture <fixture@example.invalid> 946684800 +0000"
COMMIT = b"tree " + TREE.encode() + b"\nauthor " + AUTHOR + b"\ncommitter " + AUTHOR + b"\n\nRead fixture\n"
HEAD = _oid("commit", COMMIT)


def request(rid: str, issued: str) -> dict:
    start = parse_utc(issued)
    value = {"schema_version": 1, "request_id": rid, "operation": "read_file",
             "issued_at_utc": start.isoformat(), "expires_at_utc": (start + timedelta(minutes=5)).isoformat(),
             "args": {"path": "$REPO/" + NAME, "mode": "head", "max_bytes": len(DATA)},
             "expected": {"repo_head": HEAD, "repo_branch": "main", "repo_dirty": False},
             "limits": {"timeout_seconds": 30}}
    validate(value, rid, request_fingerprint(value), fresh=False)
    return value

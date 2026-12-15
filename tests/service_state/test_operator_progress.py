from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from do_again.core.schema import OperatorError, request_fingerprint, validate_request


class OperatorProgressSchemaTests(unittest.TestCase):
    def base_request(self) -> dict:
        return {
            "schema_version": 1,
            "request_id": "next-step",
            "operation": "scratch_script",
            "issued_at_utc": "2099-01-01T00:00:00+00:00",
            "expires_at_utc": "2099-01-01T00:10:00+00:00",
            "args": {},
            "expected": {},
            "limits": {},
        }

    @patch("do_again.core.schema.utc_now")
    def test_continuation_is_normalized_and_fingerprinted(self, now_mock) -> None:
        from datetime import datetime, timezone

        now_mock.return_value = datetime(2099, 1, 1, tzinfo=timezone.utc)
        request = self.base_request()
        request["continuation"] = {
            "acknowledged_receipts": ["prior-001", "prior-002"],
            "goal_state": "in_progress",
            "goal_id": "goal-alpha",
            "summary": " verified first slice ",
        }
        normalized = validate_request(
            request,
            max_ttl_seconds=3600,
            max_future_skew_seconds=300,
        )
        self.assertEqual(
            normalized["continuation"],
            {
                "acknowledged_receipts": ["prior-001", "prior-002"],
                "goal_state": "in_progress",
                "goal_id": "goal-alpha",
                "summary": "verified first slice",
            },
        )
        without = dict(normalized)
        without.pop("continuation")
        self.assertNotEqual(request_fingerprint(normalized), request_fingerprint(without))

    @patch("do_again.core.schema.utc_now")
    def test_optional_feedback_carries_only_uncertain_references(self, now_mock):
        from datetime import datetime, timezone

        now_mock.return_value = datetime(2099, 1, 1, tzinfo=timezone.utc)
        note = dict(protocol="optional-review-notice-1", origin="human_diagnostic", scope="development_only",
                      status="unresolved", certainty="unverified", basis="recollection",
                      case_sha256="1"*64, revision_sha256="2"*64)
        request = self.base_request()

        def check(**changes):
            request["continuation"] = dict({"goal_id": "goal-alpha", "review_notice": note}, **changes)
            return validate_request(request, max_ttl_seconds=3600)

        first = check()
        self.assertEqual(first["continuation"]["review_notice"], note)
        self.assertNotEqual(request_fingerprint(first),
                            request_fingerprint(check(review_notice=dict(note, revision_sha256="3"*64))))
        for update in (dict(summary="a new requirement"), dict(goal_state="validated_complete"),
                       dict(review_notice=dict(note, note="private")), dict(review_notice=dict(note, status="confirmed")),
                       dict(review_notice=dict(note, certainty="certain")), dict(goal_id=None)):
            with self.assertRaises(OperatorError):
                check(**update)
        for payload in (note, {"protocol": "optional-review-pool-1"},
                        {"review_references": []}, {"nested": json.dumps({"review_references": []})}):
            request["continuation"] = dict(goal_id="goal-alpha", summary=json.dumps(payload))
            with self.subTest(payload=payload), self.assertRaises(OperatorError):
                validate_request(request, max_ttl_seconds=3600)

    @patch("do_again.core.schema.utc_now")
    def test_duplicate_acknowledgements_are_rejected(self, now_mock) -> None:
        from datetime import datetime, timezone

        now_mock.return_value = datetime(2099, 1, 1, tzinfo=timezone.utc)
        request = self.base_request()
        request["continuation"] = {
            "acknowledged_receipts": ["prior-001", "prior-001"],
        }
        with self.assertRaises(OperatorError):
            validate_request(request, max_ttl_seconds=3600)


if __name__ == "__main__":
    unittest.main()

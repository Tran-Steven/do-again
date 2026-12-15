from do_again.core.schema import request_fingerprint


def completed_status(request: dict) -> dict:
    authority = {"repo_head": "a" * 40, "repo_branch": "main"}
    snapshot = dict(operator_intent="active", production_ready=True, enforcement_verified=True,
                    authority=authority, epoch=1)
    return dict(operation="status", request_fingerprint=request_fingerprint(request),
                authority_before=authority, authority_after=authority, result=snapshot)

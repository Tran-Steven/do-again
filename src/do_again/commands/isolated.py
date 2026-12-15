"""Arguments and command dispatch for the isolated patch workflow."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

from ..browser.errors import BrowserError
from ..core.control import read_journal
from ..core.schema import OperatorError
from ..service.isolated_cycle import FIXED_TEST_SUITES


_ISOLATED_SERVICES = (
    "isolated-install", "isolated-start", "isolated-stop",
    "isolated-service-status", "isolated-service-run",
)
_ISOLATED_LOCAL_ERRORS = (OperatorError, OSError, ValueError, subprocess.SubprocessError)
_ISOLATED_DONE = {"completed_bounded_cycles", "model_declared_complete"}


def add_isolated_commands(sub) -> None:
    def workspace(name, description, *, source=False):
        parser = sub.add_parser(name, help=description)
        parser.add_argument("--source" if source else "--repo", type=Path, required=True)
        parser.add_argument("--control-worktree", type=Path, required=True)
        parser.add_argument("--state-dir", type=Path, required=True)
        parser.add_argument("--branch", required=True)
        parser.add_argument("--image", required=True)
        return parser

    def goal(parser, *, file_help=None):
        parser.add_argument("--goal", required=True)
        parser.add_argument("--file", action="append", required=True, help=file_help)
        parser.add_argument("--test-suite", choices=tuple(FIXED_TEST_SUITES), required=True)

    def default_source(parser):
        parser.add_argument("--source", type=Path, default=Path("."))

    cycle = sub.add_parser("isolated-cycle", help="Explicit offline patch+test experiment (not autonomous planning)")
    cycle.add_argument("manifest", type=Path)
    cycle.add_argument("--repo", type=Path, default=Path("."))
    cycle.add_argument("--image", required=True, help="Preinstalled container image pinned to @sha256 digest")
    cycle.add_argument("--output", type=Path, required=True)

    worker = workspace("isolated-worker", "Run isolated patch-only requests from a dedicated Git control branch")
    worker.add_argument("--once", action="store_true", help="Run one queue scan and exit (default: keep polling)")

    plan = workspace("isolated-plan", "Plan one fenced patch in the existing ChatGPT project conversation")
    goal(plan, file_help="Explicit approved source path (1-5)")

    report = workspace("isolated-report", "Deliver one verified Git execution receipt to its bound ChatGPT conversation")
    report.add_argument("--request-id", required=True)

    once = workspace("isolated-once", "Run one bounded ChatGPT plan, isolated execution, and receipt acknowledgment")
    goal(once)

    sandbox = sub.add_parser(
        "isolated-sandbox", help="Create a private isolated source snapshot without changing the original",
    )
    sandbox.add_argument("--source", type=Path, required=True)
    sandbox.add_argument("--state-dir", type=Path, required=True)

    advance = workspace("isolated-advance", "Commit an acknowledged tested patch only into the private snapshot")
    advance.add_argument("--request-id", required=True)

    auto = workspace("isolated-auto", "Run 1-10 bounded autonomous coding cycles in a private source snapshot", source=True)
    goal(auto)
    auto.add_argument("--cycles", type=int, default=3)

    enroll = sub.add_parser(
        "isolated-enroll", help="Prepare a separate, restricted Git control branch and private project config",
    )
    default_source(enroll)
    enroll.add_argument("--image", required=True)
    goal(enroll)
    enroll.add_argument("--cycles", type=int, default=10)

    default_source(sub.add_parser(
        "isolated-run-enrolled", help="Run the bounded isolated coding workflow from private enrollment",
    ))
    default_source(sub.add_parser(
        "isolated-enrollment-status", help="Inspect private isolated enrollment without sending ChatGPT messages",
    ))
    for command in _ISOLATED_SERVICES:
        default_source(sub.add_parser(command))


def _isolated_json(label, operation, /, *values, completed=None,
                   errors=_ISOLATED_LOCAL_ERRORS + (BrowserError,), **options) -> int:
    try:
        result = operation(*values, **options)
    except errors as exc:
        print(f"do-again: isolated {label} blocked: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if completed is None or result["state"] in completed else 2


def run_isolated(args: argparse.Namespace) -> int:
    def workspace():
        return dict(control_worktree=args.control_worktree, state_dir=args.state_dir,
                    branch=args.branch, image=args.image)

    def selection():
        return dict(goal=args.goal, files=args.file, test_command=list(FIXED_TEST_SUITES[args.test_suite]))

    if args.command == "isolated-cycle":
        from ..service.isolated_cycle import run_isolated_cycle

        def cycle():
            manifest = read_journal(args.manifest, "isolated patch manifest")
            return run_isolated_cycle(args.repo, manifest, image=args.image, output_dir=args.output)

        return _isolated_json("cycle", cycle, errors=_ISOLATED_LOCAL_ERRORS)
    if args.command == "isolated-worker":
        from ..service.isolated_worker import create_isolated_worker
        try:
            agent = create_isolated_worker(repo=args.repo, **workspace())
            return agent.run(once=args.once)
        except _ISOLATED_LOCAL_ERRORS as exc:
            print(f"do-again: isolated worker blocked: {exc}", file=sys.stderr)
            return 1
    if args.command == "isolated-plan":
        from ..service.isolated_planner import plan_isolated_request
        return _isolated_json("plan", plan_isolated_request, repo=args.repo, **workspace(), **selection())
    if args.command == "isolated-report":
        from ..service.isolated_receipts import report_isolated_receipt
        return _isolated_json("receipt", report_isolated_receipt, repo=args.repo, **workspace(),
                              request_id=args.request_id)
    if args.command == "isolated-once":
        from ..service.isolated_flow import run_isolated_once
        return _isolated_json("cycle", run_isolated_once, repo=args.repo, **workspace(), **selection(),
                              completed=("completed",))
    if args.command == "isolated-sandbox":
        from ..service.isolated_sandbox import create_isolated_sandbox
        return _isolated_json("sandbox", create_isolated_sandbox, source_repo=args.source,
                              state_dir=args.state_dir, errors=_ISOLATED_LOCAL_ERRORS)
    if args.command == "isolated-advance":
        from ..service.isolated_worker import create_isolated_worker
        from ..service.isolated_sandbox import advance_isolated_sandbox

        def advance():
            agent = create_isolated_worker(repo=args.repo, **workspace())
            return advance_isolated_sandbox(agent, request_id=args.request_id)

        return _isolated_json("advance", advance, errors=_ISOLATED_LOCAL_ERRORS)
    if args.command == "isolated-auto":
        from ..service.isolated_auto import run_isolated_auto
        return _isolated_json("auto", run_isolated_auto, source_repo=args.source, **workspace(), **selection(),
                              cycles=args.cycles, completed=_ISOLATED_DONE)
    if args.command == "isolated-enroll":
        from ..service.isolated_enrollment import enroll_isolated_project
        return _isolated_json("enrollment", enroll_isolated_project, source_repo=args.source, image=args.image,
                              goal=args.goal, files=args.file, test_suite=args.test_suite, cycles=args.cycles)
    if args.command == "isolated-run-enrolled":
        from ..service.isolated_enrollment import run_enrolled_isolated
        return _isolated_json("run", run_enrolled_isolated, args.source, completed=_ISOLATED_DONE)
    if args.command == "isolated-enrollment-status":
        from ..service.isolated_enrollment import enrolled_config

        def status():
            layout, config = enrolled_config(args.source)
            state = {
                "state": "configured",
                "source_repo": str(layout["source_repo"]),
                "branch": config["branch"],
                "control_worktree": config["control_worktree"],
                "state_dir": config["state_dir"],
                "cycles": config["cycles"],
                "automatic_merge": False,
                "production_deployed": False,
            }
            progress = layout["state_dir"] / "isolated-auto.json"
            if progress.exists() or progress.is_symlink():
                state["progress"] = read_journal(progress, "isolated progress")
            return state

        return _isolated_json("status", status, errors=(OperatorError, OSError, ValueError))
    if args.command in _ISOLATED_SERVICES:
        from ..service.isolated_launchd import (
            install_isolated_service, start_isolated_service, stop_isolated_service,
            isolated_service_status, serve_isolated_enrollment,
        )
        functions = {
            "isolated-install": install_isolated_service,
            "isolated-start": start_isolated_service,
            "isolated-stop": stop_isolated_service,
            "isolated-service-status": isolated_service_status,
            "isolated-service-run": serve_isolated_enrollment,
        }
        return _isolated_json("service", functions[args.command], args.source)
    return 2

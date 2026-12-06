#!/usr/bin/env python3
"""graceful-shutdown: take a VM out of service cleanly before it is stopped or patched.

Python rewrite of an inherited Bash shutdown hook (run by the cloud platform when a VM shuts down).
The steps are the same as the original:

    1. only act if the OS is really going down (a shutdown/reboot/halt/poweroff job is queued in systemd);
    2. drain the server from the load balancer;
    3. stop the application;
    4. confirm the application is stopped;
    5. ship the application logs to shared storage (the VM may be recreated, so local logs would be lost).

What the rewrite fixes, and why:
  * Every step reports its own result and the exit code is the worst of them. The original reset its
    global return code inside the final status check, so a failed drain could still end in "success".
  * The lock is an fcntl.flock on an open file. The kernel releases it when the process exits, even if it
    is killed, so a crash can never leave a stale lock that silently skips the drain on every later shutdown.
  * One overall time budget (--deadline) instead of fixed sleeps. Shutdown hooks only get limited time, so
    the script polls for "stopped" and gives up cleanly rather than being killed halfway.
  * A per-step limit (--step-timeout) inside that budget. Found in a real GCE test: a slow load-balancer
    drain used up the whole budget, so the app was never stopped and its logs were never shipped. Now a slow
    step fails on its own and the later steps still run.
  * Progress is printed as it happens, and flushed. Also found in the GCE test: when the platform killed a hook
    that ran too long, the report (printed only at the end) was lost with it. Now each step prints a "run" line
    before it starts and its result as soon as it finishes, so a killed hook still shows how far it got.
  * Log shipping runs last (after the app is confirmed stopped, so files are complete) and its failures are
    reported instead of being sent to /dev/null.
  * Commands are passed in as options, so the same tool works with any load balancer or process manager,
    and tests replace them with fakes.

Exit codes: 0 = all steps succeeded, or nothing to do (not shutting down / another run holds the lock);
            1 = at least one step failed.

Standard library only.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

SHUTDOWN_JOB = re.compile(r"\b(shutdown|reboot|halt|poweroff)\.target\s+start\b")

# A runner takes (argv, timeout_seconds) and returns (exit_code, combined_output).
Runner = Callable[[list[str], float], tuple[int, str]]


@dataclass
class Step:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class Report:
    action: str  # "completed", "not-shutting-down", "locked"
    ok: bool
    steps: list[Step] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1


def run_command(argv: list[str], timeout: float) -> tuple[int, str]:
    """Run one command with a timeout. Never raises: failures become a non-zero code and a message."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=max(timeout, 0.1))
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout:.0f}s"
    except OSError as exc:  # command not found, permission denied ...
        return 127, str(exc)


def is_shutting_down(list_jobs_output: str) -> bool:
    """True if `systemctl list-jobs` shows a shutdown, reboot, halt or poweroff target being started."""
    return any(SHUTDOWN_JOB.search(line) for line in list_jobs_output.splitlines())


class Deadline:
    """One time budget shared by all steps."""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._end = clock() + seconds

    def remaining(self) -> float:
        return max(0.0, self._end - self._clock())


def run_step(name: str, cmd: str, runner: Runner, deadline: Deadline, step_timeout: float) -> Step:
    if deadline.remaining() <= 0:
        return Step(name, False, "skipped: time budget used up")
    code, out = runner(shlex.split(cmd), min(step_timeout, deadline.remaining()))
    if code == 0:
        return Step(name, True, out[:200])
    return Step(name, False, f"exit {code}: {out[:200]}")


def wait_until_stopped(status_cmd: str, stopped_text: str, runner: Runner, deadline: Deadline,
                       poll: float, sleep: Callable[[float], None] = time.sleep) -> Step:
    """Poll the status command until its output contains stopped_text, or the budget runs out."""
    last = ""
    while deadline.remaining() > 0:
        code, out = runner(shlex.split(status_cmd), deadline.remaining())
        last = out
        if stopped_text in out:
            return Step("verify-stopped", True, "application reports stopped")
        sleep(min(poll, deadline.remaining()))
    return Step("verify-stopped", False, f"still not stopped when time ran out; last status: {last[:200]}")


def format_step(step: Step) -> str:
    return f"{'OK  ' if step.ok else 'FAIL'}  {step.name:<15} {step.detail}"


def graceful_shutdown(args: argparse.Namespace, runner: Runner | None = None,
                      clock: Callable[[], float] = time.monotonic,
                      sleep: Callable[[float], None] = time.sleep,
                      progress: Callable[[str], None] | None = None) -> Report:
    """Run the steps. progress(line) is called before each step starts and as soon as it finishes."""
    runner = runner or run_command  # looked up at call time, so tests can replace it
    deadline = Deadline(args.deadline, clock)
    say = progress or (lambda line: None)

    if not args.force:
        code, jobs = runner(["systemctl", "list-jobs", "--no-legend"], deadline.remaining())
        if code != 0 or not is_shutting_down(jobs):
            # Not an error: the hook can also run when no shutdown is queued.
            return Report("not-shutting-down", True)

    steps: list[Step] = []

    def record(name: str, do: Callable[[], Step]) -> None:
        say(f"RUN   {name:<15} ({deadline.remaining():.0f}s of budget left)")
        step = do()
        steps.append(step)
        say(format_step(step))

    say(f"START shutdown detected; budget {args.deadline:.0f}s, step limit {args.step_timeout:.0f}s")
    # Keep going after a failure: a stopped app with a failed drain is still better than a running one.
    record("drain", lambda: run_step("drain", args.drain_cmd, runner, deadline, args.step_timeout))
    record("stop", lambda: run_step("stop", args.stop_cmd, runner, deadline, args.step_timeout))
    record("verify-stopped",
           lambda: wait_until_stopped(args.status_cmd, args.stopped_text, runner, deadline, args.poll, sleep))
    for i, cmd in enumerate(args.log_cmd, start=1):
        record(f"ship-logs-{i}", lambda cmd=cmd, i=i: run_step(f"ship-logs-{i}", cmd, runner, deadline,
                                                               args.step_timeout))

    return Report("completed", all(s.ok for s in steps), steps)


def with_lock(lock_path: str, work: Callable[[], Report]) -> Report:
    """Run work() only if no other run holds the lock. The kernel drops the lock when we exit."""
    with open(lock_path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return Report("locked", True)
        return work()


def render(report: Report) -> str:
    if report.action == "not-shutting-down":
        return "No shutdown, reboot, halt or poweroff job queued: nothing to do."
    if report.action == "locked":
        return "Another graceful-shutdown run holds the lock: nothing to do."
    lines = [format_step(s) for s in report.steps]
    lines.append("RESULT: " + ("all steps succeeded" if report.ok else "at least one step FAILED"))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--drain-cmd", required=True, help="command that removes this server from the load balancer")
    ap.add_argument("--stop-cmd", required=True, help="command that stops the application")
    ap.add_argument("--status-cmd", required=True, help="command that prints the application status")
    ap.add_argument("--stopped-text", required=True, help="text in the status output that means 'stopped'")
    ap.add_argument("--log-cmd", action="append", default=[], help="log-shipping command (repeat for several)")
    ap.add_argument("--lock-file", default="/run/graceful-shutdown.lock")
    ap.add_argument("--deadline", type=float, default=60.0, help="total seconds for all steps (default 60)")
    ap.add_argument("--step-timeout", type=float, default=20.0,
                    help="most seconds any one command may take, inside --deadline (default 20)")
    ap.add_argument("--poll", type=float, default=2.0, help="seconds between status checks (default 2)")
    ap.add_argument("--force", action="store_true", help="run even if no shutdown job is queued (for testing)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.json:
        report = with_lock(args.lock_file, lambda: graceful_shutdown(args))
        print(json.dumps({"action": report.action, "ok": report.ok, "steps": [asdict(s) for s in report.steps]}))
        return report.exit_code

    # Text mode: stream each line and flush it. Output to a pipe (as in a shutdown hook) is block-buffered,
    # so without flush=True a hook killed by the platform would lose even the lines already "printed".
    def say(line: str) -> None:
        print(line, flush=True)

    report = with_lock(args.lock_file, lambda: graceful_shutdown(args, progress=say))
    if report.action == "completed":
        say("RESULT: " + ("all steps succeeded" if report.ok else "at least one step FAILED"))
    else:
        say(render(report))
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())

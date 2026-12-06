"""Tests for graceful-shutdown. No real load balancer, app or systemd: every command is faked."""
from __future__ import annotations

import fcntl
import pathlib
import signal
import subprocess
import sys
import time

import graceful_shutdown as gs

SHUTDOWN_JOBS = "1234 poweroff.target start waiting\n1235 shutdown.target start waiting\n"


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeRunner:
    """Answers commands by their first word. A list of answers is used in order; the last one repeats.

    durations: seconds a command takes; if that is more than the timeout it is given, it "times out"
    like run_command does (exit 124) after using the whole timeout.
    """

    def __init__(self, answers: dict[str, object], clock: FakeClock | None = None, cost: float = 0.0,
                 durations: dict[str, float] | None = None):
        self.answers = {k: (v if isinstance(v, list) else [v]) for k, v in answers.items()}
        self.calls: list[str] = []
        self.timeouts: dict[str, float] = {}
        self.clock, self.cost, self.durations = clock, cost, durations or {}

    def __call__(self, argv: list[str], timeout: float) -> tuple[int, str]:
        key = argv[0]
        self.calls.append(key)
        self.timeouts[key] = timeout
        took = self.durations.get(key, self.cost)
        if self.clock:
            self.clock.now += min(took, timeout)
        if took > timeout:
            return 124, f"timed out after {timeout:.0f}s"
        queue = self.answers[key]
        return queue.pop(0) if len(queue) > 1 else queue[0]


def make_args(argv: list[str] | None = None):
    base = ["--drain-cmd", "drain disable", "--stop-cmd", "stopapp", "--status-cmd", "statusapp",
            "--stopped-text", "stopped", "--log-cmd", "shiplogs-a", "--log-cmd", "shiplogs-b", "--poll", "1"]
    return gs.build_parser().parse_args(base + (argv or []))


def happy_answers(**overrides):
    answers = {
        "systemctl": (0, SHUTDOWN_JOBS),
        "drain": (0, "pool member disabled"),
        "stopapp": (0, "stopping"),
        "statusapp": (0, "app: stopped"),
        "shiplogs-a": (0, ""),
        "shiplogs-b": (0, ""),
    }
    answers.update(overrides)
    return answers


def run(answers, argv=None, clock=None, cost=0.0, durations=None):
    clock = clock or FakeClock()
    runner = FakeRunner(answers, clock, cost, durations)
    report = gs.graceful_shutdown(make_args(argv), runner=runner, clock=clock, sleep=clock.sleep)
    return report, runner


# --- detecting a real shutdown -------------------------------------------------------------

def test_detects_shutdown_jobs():
    assert gs.is_shutting_down("12 reboot.target start waiting")
    assert gs.is_shutting_down("7 halt.target start running")
    assert not gs.is_shutting_down("")
    assert not gs.is_shutting_down("15 apt-daily.service start running")
    assert not gs.is_shutting_down("16 reboot.target stop waiting")


def test_not_shutting_down_runs_nothing():
    report, runner = run(happy_answers(systemctl=(0, "")))
    assert report.action == "not-shutting-down" and report.exit_code == 0
    assert runner.calls == ["systemctl"]  # no drain, no stop


def test_force_skips_the_systemd_check():
    report, runner = run(happy_answers(systemctl=(0, "")), ["--force"])
    assert report.action == "completed" and report.ok
    assert "systemctl" not in runner.calls


# --- the main path ---------------------------------------------------------------------------

def test_happy_path_runs_steps_in_order():
    report, runner = run(happy_answers())
    assert report.exit_code == 0
    assert [s.name for s in report.steps] == ["drain", "stop", "verify-stopped", "ship-logs-1", "ship-logs-2"]
    assert runner.calls == ["systemctl", "drain", "stopapp", "statusapp", "shiplogs-a", "shiplogs-b"]


def test_failed_drain_is_not_hidden_by_a_good_status_check():
    """Regression test for the Bash original: its final status check reset RC=0, masking a failed drain."""
    report, runner = run(happy_answers(drain=(1, "load balancer API error")))
    assert report.exit_code == 1
    assert [s.name for s in report.steps if not s.ok] == ["drain"]
    assert "stopapp" in runner.calls  # still stops the app after a failed drain


def test_failed_stop_is_reported():
    report, _ = run(happy_answers(stopapp=(1, "process manager error"), statusapp=(0, "running")))
    failed = [s.name for s in report.steps if not s.ok]
    # the app never stops, so verify uses up the budget and log shipping is skipped
    assert report.exit_code == 1 and failed[:2] == ["stop", "verify-stopped"]


def test_waits_until_the_app_reports_stopped():
    clock = FakeClock()
    report, runner = run(happy_answers(statusapp=[(0, "running"), (0, "running"), (0, "app: stopped")]), clock=clock)
    assert report.ok
    assert runner.calls.count("statusapp") == 3
    assert clock.now == 2  # slept twice with --poll 1, not a fixed sleep


def test_gives_up_when_the_time_budget_runs_out():
    report, _ = run(happy_answers(statusapp=(0, "running")), ["--deadline", "5"])
    verify = next(s for s in report.steps if s.name == "verify-stopped")
    assert not verify.ok and "time ran out" in verify.detail
    # log shipping is skipped, not run past the budget
    assert all(not s.ok and "skipped" in s.detail for s in report.steps if s.name.startswith("ship-logs"))
    assert report.exit_code == 1


def test_slow_drain_cannot_starve_the_later_steps():
    """Found in the GCE lab: a 100 s drain used the whole 60 s budget, so the app was never stopped."""
    report, runner = run(happy_answers(), ["--deadline", "60", "--step-timeout", "20"], durations={"drain": 100})
    status = {s.name: s.ok for s in report.steps}
    assert status == {"drain": False, "stop": True, "verify-stopped": True, "ship-logs-1": True, "ship-logs-2": True}
    assert "timed out after 20s" in report.steps[0].detail
    assert report.exit_code == 1


def test_step_timeout_never_exceeds_what_is_left_of_the_budget():
    _, runner = run(happy_answers(), ["--deadline", "25", "--step-timeout", "20"], durations={"drain": 15})
    assert runner.timeouts["drain"] == 20
    assert runner.timeouts["stopapp"] == 10  # only 10 s of the 25 s budget left


def test_log_shipping_failure_is_reported_not_swallowed():
    report, _ = run(happy_answers(**{"shiplogs-b": (1, "NAS not mounted")}))
    assert report.exit_code == 1
    assert [s.name for s in report.steps if not s.ok] == ["ship-logs-2"]


# --- the lock ---------------------------------------------------------------------------------

def test_second_run_is_skipped_while_the_lock_is_held(tmp_path):
    lock = tmp_path / "gs.lock"
    with open(lock, "a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = gs.with_lock(str(lock), lambda: (_ for _ in ()).throw(AssertionError("must not run")))
    assert report.action == "locked" and report.exit_code == 0


def test_leftover_lock_file_does_not_block_the_next_run(tmp_path):
    """The Bash original treated a non-empty lock file as 'busy' forever after a crash. A file with no flock is free."""
    lock = tmp_path / "gs.lock"
    lock.write_text("left behind by a killed run\n")
    report = gs.with_lock(str(lock), lambda: gs.Report("completed", True))
    assert report.action == "completed"


# --- command runner and output -------------------------------------------------------------------

def test_run_command_handles_missing_binary_and_timeout():
    code, out = gs.run_command(["/definitely/not/here"], 5)
    assert code == 127
    code, out = gs.run_command(["sleep", "5"], 0.2)
    assert code == 124 and "timed out" in out


def test_main_prints_json_and_returns_exit_code(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(gs, "run_command", FakeRunner(happy_answers(drain=(1, "boom"))))
    argv = ["--drain-cmd", "drain", "--stop-cmd", "stopapp", "--status-cmd", "statusapp", "--stopped-text",
            "stopped", "--lock-file", str(tmp_path / "l"), "--json"]
    assert gs.main(argv) == 1
    assert '"ok": false' in capsys.readouterr().out


# --- progress output (found in the GCE lab: a killed hook lost its whole report) ------------------------

def test_each_step_is_reported_as_soon_as_it_finishes():
    """If the process dies during 'stop', the drain result must already be out."""
    lines: list[str] = []

    class Killed(Exception):
        pass

    def runner(argv, timeout):
        if argv[0] == "stopapp":
            raise Killed  # stands in for the platform killing the hook mid-step
        return {"systemctl": (0, SHUTDOWN_JOBS), "drain": (0, "pool member disabled")}[argv[0]]

    try:
        gs.graceful_shutdown(make_args(), runner=runner, clock=FakeClock(), sleep=lambda s: None,
                             progress=lines.append)
    except Killed:
        pass
    assert lines[0].startswith("START")
    assert [line.split()[0:2] for line in lines[1:]] == [["RUN", "drain"], ["OK", "drain"], ["RUN", "stop"]]


def test_text_output_streams_steps_then_one_result_line(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(gs, "run_command", FakeRunner(happy_answers(drain=(1, "load balancer API error"))))
    argv = ["--drain-cmd", "drain", "--stop-cmd", "stopapp", "--status-cmd", "statusapp", "--stopped-text",
            "stopped", "--lock-file", str(tmp_path / "l")]
    assert gs.main(argv) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("START")
    assert [line for line in out if line.startswith(("OK", "FAIL"))] == [
        line for line in out if line.split()[0] in ("OK", "FAIL")]  # each result once
    assert sum(line.startswith("FAIL  drain") for line in out) == 1
    assert out[-1] == "RESULT: at least one step FAILED"


def test_killed_process_still_leaves_finished_steps_in_a_pipe(tmp_path):
    """Real process, output to a pipe (block-buffered), killed while 'stop' hangs: lines must be flushed."""
    script = pathlib.Path(gs.__file__)
    proc = subprocess.Popen(
        [sys.executable, str(script), "--force", "--drain-cmd", "true", "--stop-cmd", "sleep 30",
         "--status-cmd", "echo app: stopped", "--stopped-text", "stopped",
         "--lock-file", str(tmp_path / "l"), "--deadline", "60", "--step-timeout", "40"],
        stdout=subprocess.PIPE, text=True)
    time.sleep(3)          # long enough to start, finish the drain and hang in 'stop'
    proc.send_signal(signal.SIGKILL)
    out, _ = proc.communicate(timeout=10)
    assert "OK    drain" in out
    assert "RUN   stop" in out
    assert "RESULT" not in out  # it really was killed mid-run

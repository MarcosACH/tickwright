"""The ``/verify-tickwright`` helper's recorded verdicts (issue #346).

The helper is agent tooling under ``.claude/skills/``, not engine code, but it is
what turns a verification run into a verdict a human files a bug from. These
tests hold the verbs that produce that verdict: ``check`` records, ``report``
summarises, ``runs`` indexes, ``issue-draft`` drafts. They never spawn the
engine: a run directory is built by hand, the way a finished life leaves it.

``VERIFY_HOME`` redirects the run tree to ``tmp_path`` so no test touches
``.agents/verify/`` in the checkout.
"""

import importlib.util
import json
import shutil
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from types import ModuleType

import pytest

_HELPER = Path(__file__).resolve().parents[1] / ".claude/skills/verify-tickwright/scripts/verify.py"


@pytest.fixture
def helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("VERIFY_HOME", str(tmp_path / "verify"))
    spec = importlib.util.spec_from_file_location("verify_helper", _HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def run(
    helper: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Callable[..., tuple[int, str]]:
    """Call the helper as the shell would: ``run("init", "r1")`` -> (exit code, output).

    Output is stdout then stderr, so a refusal's reason is readable too.
    """

    def _run(*argv: str) -> tuple[int, str]:
        monkeypatch.setattr(sys, "argv", ["verify", *argv])
        try:
            code = helper.main()
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 1
            if isinstance(exc.code, str):
                print(exc.code, file=sys.stderr)
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return _run


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A ``PATH`` holding only ``git``. Add a fake ``docker`` to it, or leave it missing."""
    path = tmp_path / "bin"
    path.mkdir()
    git = shutil.which("git")
    assert git is not None
    (path / "git").symlink_to(git)
    monkeypatch.setenv("PATH", str(path))
    return path


def _fake_docker(bin_dir: Path, *, running: bool) -> None:
    """A ``docker`` that says a compose service is running, or not, and accepts the rest."""
    script = bin_dir / "docker"
    answer = "echo abc123" if running else ":"
    script.write_text(f'#!/bin/sh\ncase "$*" in\n  *"ps -q --status running"*) {answer};;\nesac\n')
    script.chmod(0o755)


def _recording_docker(bin_dir: Path) -> Path:
    """A ``docker`` that writes its arguments to a file and exits 0. Returns the file."""
    argv_file = bin_dir / "docker.argv"
    script = bin_dir / "docker"
    script.write_text(f'#!/bin/sh\necho "$@" >> {argv_file}\n')
    script.chmod(0o755)
    return argv_file


def _docker_that_fails_stop(bin_dir: Path, message: str) -> None:
    """A ``docker`` whose ``stop`` prints ``message`` and exits 1, and accepts the rest."""
    script = bin_dir / "docker"
    script.write_text(f'#!/bin/sh\ncase "$1" in\n  stop) echo "{message}" >&2; exit 1;;\nesac\n')
    script.chmod(0o755)


def _finished_life(
    helper: ModuleType,
    run_id: str,
    life: str,
    *,
    exit_code: int,
    events: list[dict],
    orders: list[tuple[str, str]],
    venue_oids: dict[str, str] | None = None,
) -> None:
    """Leave behind what one life leaves: a log, an exit file, a SQLite store."""
    evidence = helper.evidence(run_id)
    scratch = helper.scratch(run_id)
    (evidence / f"{life}.stderr.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    (evidence / f"{life}.exit").write_text(f"{exit_code}\n")
    (scratch / ".env").write_text("TICKWRIGHT_SQLITE__PATH=store.db\n")
    with closing(sqlite3.connect(scratch / "store.db")) as conn:
        conn.execute(
            "create table if not exists orders (cloid text primary key, state text, venue_oid text)"
        )
        conn.executemany(
            "insert or replace into orders values (?, ?, ?)",
            [(cloid, state, (venue_oids or {}).get(cloid)) for cloid, state in orders],
        )
        conn.execute(
            "create table if not exists positions (strategy_id text, symbol text, signed_size text)"
        )
        conn.execute("insert into positions values ('shooter', 'BTC', '0.500')")
        conn.commit()


class TestCheck:
    def test_a_passing_sql_check_records_pass_with_both_values(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(helper, "r1", "first", exit_code=0, events=[], orders=[("0xabc", "filled")])

        code, out = run(
            "check",
            "r1",
            "first",
            "paper-fill",
            "--sql",
            "select state from orders where cloid='0xabc'",
            "--expect",
            "filled",
        )

        assert code == 0
        assert (
            helper.evidence("r1") / "checks.txt"
        ).read_text() == "PASS paper-fill first expected=filled got=filled\n"

    def test_a_failing_sql_check_records_fail_and_exits_one(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(helper, "r1", "second", exit_code=0, events=[], orders=[])

        code, _ = run(
            "check",
            "r1",
            "second",
            "crash-converge",
            "--sql",
            "select signed_size from positions",
            "--expect",
            "1.000",
        )

        assert code == 1
        assert (
            helper.evidence("r1") / "checks.txt"
        ).read_text() == "FAIL crash-converge second expected=1.000 got=0.500\n"

    def test_a_numeric_check_passes_on_equal_value_with_different_decimals(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        # The store keeps a size at the instrument's decimals, and those can change
        # between engine versions. A flat position is flat at 0.000 and at 0.00000.
        run("init", "r1")
        _finished_life(helper, "r1", "rt", exit_code=0, events=[], orders=[])
        with closing(sqlite3.connect(helper.scratch("r1") / "store.db")) as conn:
            conn.execute("update positions set signed_size = '0.00000'")
            conn.commit()

        code, _ = run(
            "check",
            "r1",
            "rt",
            "tn-round-trip",
            "--sql",
            "select signed_size from positions",
            "--expect",
            "0.000",
        )

        assert code == 0
        assert (
            helper.evidence("r1") / "checks.txt"
        ).read_text() == "PASS tn-round-trip rt expected=0.000 got=0.00000\n"

    def test_a_non_numeric_check_still_compares_the_text(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(helper, "r1", "first", exit_code=0, events=[], orders=[("0xabc", "live")])

        code, _ = run(
            "check",
            "r1",
            "first",
            "paper-fill",
            "--sql",
            "select state from orders where cloid='0xabc'",
            "--expect",
            "filled",
        )

        assert code == 1

    def test_an_exit_check_reads_the_exit_file(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(helper, "r1", "first", exit_code=1, events=[], orders=[])

        code, _ = run("check", "r1", "first", "refuse-genesis", "--exit", "--expect", "1")

        assert code == 0
        assert (
            "PASS refuse-genesis first expected=1 got=1"
            in (helper.evidence("r1") / "checks.txt").read_text()
        )

    def test_an_event_check_counts_occurrences(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(
            helper,
            "r1",
            "first",
            exit_code=0,
            events=[{"event": "order.placed"}, {"event": "order.placed"}],
            orders=[],
        )

        code, _ = run(
            "check", "r1", "first", "paper-restart", "--event", "order.placed", "--expect", "0"
        )

        assert code == 1
        assert (
            "FAIL paper-restart first expected=0 got=2"
            in (helper.evidence("r1") / "checks.txt").read_text()
        )

    def test_an_event_check_with_a_level_counts_only_that_level(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        # A feature that claims an event logs at warning must be able to prove
        # it. A count alone passes while the line is still at info (#656).
        run("init", "r1")
        _finished_life(
            helper,
            "r1",
            "external",
            exit_code=0,
            events=[
                {"event": "reconcile.external_order", "level": "info"},
                {"event": "reconcile.external_order", "level": "warning"},
            ],
            orders=[],
        )

        code, _ = run(
            "check",
            "r1",
            "external",
            "se-external",
            "--event",
            "reconcile.external_order",
            "--level",
            "warning",
            "--expect",
            "1",
        )

        assert code == 0
        assert (
            "PASS se-external external expected=1 got=1"
            in (helper.evidence("r1") / "checks.txt").read_text()
        )

    def test_checks_accumulate_in_order(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(helper, "r1", "first", exit_code=0, events=[], orders=[])
        run("check", "r1", "first", "a", "--exit", "--expect", "0")
        run("check", "r1", "first", "b", "--exit", "--expect", "9")

        lines = (helper.evidence("r1") / "checks.txt").read_text().splitlines()

        assert [line.split()[0:2] for line in lines] == [["PASS", "a"], ["FAIL", "b"]]


def _run_with_one_fail(helper: ModuleType, run: Callable[..., tuple[int, str]]) -> None:
    """A crash-recovery run the way the map leaves it today: one PASS, one FAIL."""
    run("init", "r1", "--feature", "crash-recovery")
    _finished_life(
        helper,
        "r1",
        "first",
        exit_code=-9,
        events=[{"event": "order.filled"}, {"event": "engine.faulted", "error": "Boom()"}],
        orders=[("0xabc", "filled")],
    )
    run("check", "r1", "first", "crash-durable", "--exit", "--expect", "-9")
    run(
        "check",
        "r1",
        "first",
        "crash-converge",
        "--sql",
        "select signed_size from positions",
        "--expect",
        "1.000",
    )


class TestReport:
    def test_init_records_the_feature(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1", "--feature", "crash-recovery")

        assert helper.read_run_json("r1")["feature"] == "crash-recovery"

    def test_report_opens_with_the_verdict_and_lists_only_the_fails(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        _run_with_one_fail(helper, run)

        code, out = run("report", "r1")
        text = (helper.evidence("r1") / "REPORT.md").read_text()
        failed_section = text.split("## Failed checks")[1].split("##")[0]

        assert code == 1
        assert text.startswith("# r1: crash-recovery FAIL (1 of 2 checks failed)")
        assert "FAIL crash-converge first expected=1.000 got=0.500" in failed_section
        assert "crash-durable" not in failed_section
        assert text == out

    def test_report_names_alarm_events_and_exit_codes(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        _run_with_one_fail(helper, run)

        run("report", "r1")
        text = (helper.evidence("r1") / "REPORT.md").read_text()
        alarms = text.split("## Alarm events")[1].split("##")[0]

        assert "engine.faulted" in alarms
        assert "order.filled" not in alarms
        assert "first: -9" in text.split("## Exit codes")[1]

    def test_report_names_a_boot_on_a_tripped_kill_switch(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        # Issue #639: a halted engine whose strategy never places logs no
        # order.denied. The boot warning is then the only sign it is halted.
        run("init", "r1", "--feature", "kill-switch")
        _finished_life(
            helper,
            "r1",
            "halted",
            exit_code=0,
            events=[{"event": "guard.kill_switch_restored", "reason": "flatten"}],
            orders=[],
        )

        run("report", "r1")
        text = (helper.evidence("r1") / "REPORT.md").read_text()

        assert "guard.kill_switch_restored" in text.split("## Alarm events")[1].split("##")[0]

    def test_report_with_no_checks_says_so(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(helper, "r1", "first", exit_code=0, events=[], orders=[])

        code, out = run("report", "r1")

        assert code == 1
        assert out.startswith("# r1: (no feature) NO CHECKS")


class TestRuns:
    def test_runs_lists_every_run_with_its_verdict(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        _run_with_one_fail(helper, run)
        run("init", "r2", "--feature", "kill-switch")
        _finished_life(helper, "r2", "arm", exit_code=0, events=[], orders=[])
        run("check", "r2", "arm", "ks-trip", "--exit", "--expect", "0")
        run("init", "r3")

        _, out = run("runs")
        rows = {line.split()[0]: line for line in out.splitlines() if line.startswith("r")}

        assert "crash-recovery" in rows["r1"] and "FAIL 1/2" in rows["r1"]
        assert "kill-switch" in rows["r2"] and "PASS 0/1" in rows["r2"]
        assert "NO CHECKS" in rows["r3"]

    def test_prune_keeps_the_newest_n_runs_per_feature(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        for run_id, started in (
            ("a1", "2026-01-01T00:00:00+00:00"),
            ("a2", "2026-01-02T00:00:00+00:00"),
            ("a3", "2026-01-03T00:00:00+00:00"),
        ):
            run("init", run_id, "--feature", "kill-switch")
            data = helper.read_run_json(run_id)
            data["started_at"] = started
            helper.write_run_json(run_id, data)
        run("init", "b1", "--feature", "ghost-reconcile")

        run("prune", "--keep", "2")
        left = sorted(p.name for p in helper.VERIFY_HOME.iterdir())

        assert left == ["a2", "a3", "b1"]


class TestIssueDraft:
    def test_draft_follows_the_bug_template_and_names_the_evidence(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        _run_with_one_fail(helper, run)

        code, out = run("issue-draft", "r1")

        assert code == 0
        assert out.startswith("## What happens")
        assert "crash-converge" in out and "expected=1.000 got=0.500" in out
        assert "## What should happen" in out and "## Reproduction" in out
        assert "features/crash-recovery.md" in out
        assert "## Environment" in out and "Commit / branch:" in out
        # The paths a reader chases, relative to the repo.
        assert ".agents/verify/r1/evidence/REPORT.md" in out
        assert ".agents/verify/r1/evidence/first.stderr.jsonl" in out
        # Never files it, and says so. The command it hands over files a complete issue.
        assert "Not filed" in out
        assert ".agents/tools/file-issue.py --title" in out
        assert "--body-file .agents/verify/r1/evidence/ISSUE.md" in out
        assert "gh issue create" not in out
        assert (helper.evidence("r1") / "ISSUE.md").read_text() == out

    def test_draft_on_a_passing_run_says_there_is_nothing_to_file(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r2", "--feature", "kill-switch")
        _finished_life(helper, "r2", "arm", exit_code=0, events=[], orders=[])
        run("check", "r2", "arm", "ks-trip", "--exit", "--expect", "0")

        code, out = run("issue-draft", "r2")

        assert code == 1
        assert "nothing to file" in out


class TestCheckFile:
    def test_a_file_check_compares_the_files_content(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(helper, "r1", "first", exit_code=0, events=[], orders=[])
        (helper.evidence("r1") / "first.offsets.txt").write_text("verify.kafka:0:9\n")

        code, _ = run(
            "check",
            "r1",
            "first",
            "kafka-topic",
            "--file",
            "first.offsets.txt",
            "--expect",
            "verify.kafka:0:9",
        )

        assert code == 0
        assert (
            "PASS kafka-topic first expected=verify.kafka:0:9 got=verify.kafka:0:9"
            in (helper.evidence("r1") / "checks.txt").read_text()
        )


class TestAwait:
    def test_a_sql_await_without_expect_is_refused(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(helper, "r1", "first", exit_code=0, events=[], orders=[])

        code, out = run(
            "await", "r1", "first", "--sql", "select state from orders", "--timeout", "0"
        )

        assert code == 1
        assert "needs --expect" in out

    def test_a_sql_await_does_not_match_an_empty_expect_on_no_rows(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(helper, "r1", "first", exit_code=0, events=[], orders=[])

        code, out = run(
            "await",
            "r1",
            "first",
            "--sql",
            "select state from orders",
            "--expect",
            "",
            "--timeout",
            "0",
        )

        assert code == 1
        assert "TIMEOUT" in out

    def test_a_numeric_sql_await_matches_on_equal_value_with_different_decimals(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        # Same rule as check: a store column that gained decimals must not
        # turn a correct await into a timeout.
        run("init", "r1")
        _finished_life(helper, "r1", "rt", exit_code=0, events=[], orders=[])
        with closing(sqlite3.connect(helper.scratch("r1") / "store.db")) as conn:
            conn.execute("update positions set signed_size = '0.00000'")
            conn.commit()

        code, out = run(
            "await",
            "r1",
            "rt",
            "--sql",
            "select signed_size from positions",
            "--expect",
            "0.000",
            "--timeout",
            "0",
        )

        assert code == 0
        assert "query returned '0.000'" in out


class TestStart:
    def test_a_duplicate_life_is_refused_before_its_evidence_is_touched(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(helper, "r1", "first", exit_code=0, events=[], orders=[])

        code, out = run("start", "r1", "first", "--preset", "paper-replay")

        assert code == 1
        assert "already exists" in out
        assert not (helper.evidence("r1") / "first.env.txt").exists()

    def test_params_are_recorded_in_the_evidence_env_only(self, helper: ModuleType) -> None:
        scratch_text, evidence_text = helper.life_env(
            "paper-replay", ["TICKWRIGHT_STRATEGIES=[]"], ["HOLD_TICKS=3"]
        )

        assert "TICKWRIGHT_STRATEGIES=[]\n" in scratch_text
        assert "VERIFY_" not in scratch_text
        assert evidence_text.startswith(scratch_text)
        assert "# VERIFY_HOLD_TICKS=3\n" in evidence_text

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
    def test_a_venv_life_imports_a_strategy_from_the_strategies_directory(
        self,
        helper: ModuleType,
        run: Callable[..., tuple[int, str]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The engine is the process boundary. A stand-in that only imports the
        # strategy shows what the CLI's loader would see on its path.
        monkeypatch.setattr(helper, "ENGINE_CMD", [sys.executable, "-c", "import rest_and_hold"])
        run("init", "r1")

        code, _ = run("start", "r1", "first", "--preset", "paper-replay")
        run("await", "r1", "first", "--exit", "--timeout", "10")

        assert code == 0
        assert (helper.evidence("r1") / "first.exit").read_text().strip() == "0"


class TestDocker:
    def test_doctor_reports_a_missing_docker_binary(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]], bin_dir: Path
    ) -> None:
        code, out = run("doctor")

        assert code == 0
        assert "docker    missing" in out

    def test_infra_up_without_docker_is_refused(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]], bin_dir: Path
    ) -> None:
        run("init", "r1")

        code, out = run("infra", "r1", "up", "kafka")

        assert code == 1
        assert "docker" in out and "missing" in out
        assert helper.read_run_json("r1")["infra"] == []

    def test_infra_up_on_a_running_service_is_not_owned(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]], bin_dir: Path
    ) -> None:
        _fake_docker(bin_dir, running=True)
        run("init", "r1")

        code, out = run("infra", "r1", "up", "kafka")

        assert code == 0
        assert "already running" in out
        assert helper.read_run_json("r1")["infra"] == []

    def test_infra_up_on_a_stopped_service_is_owned(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]], bin_dir: Path
    ) -> None:
        _fake_docker(bin_dir, running=False)
        run("init", "r1")

        code, _ = run("infra", "r1", "up", "kafka")

        assert code == 0
        assert helper.read_run_json("r1")["infra"] == ["kafka"]

    # The supervisor is detached on purpose and may still be exiting when the test ends.
    @pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
    def test_an_image_life_runs_the_engine_in_a_container_on_the_run_scratch(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]], bin_dir: Path
    ) -> None:
        argv_file = _recording_docker(bin_dir)
        run("init", "r1")

        code, _ = run("start", "r1", "first", "--preset", "paper-replay", "--image", "img:sha-1")
        run("await", "r1", "first", "--exit", "--timeout", "10")

        scratch = str(helper.scratch("r1"))
        argv = argv_file.read_text().split()
        assert code == 0
        assert argv[0] == "run" and argv[-1] == "img:sha-1"
        # The same path inside, so the scratch .env and its relative paths work unchanged.
        assert f"{scratch}:{scratch}" in argv
        assert argv[argv.index("-w") + 1] == scratch
        assert f"{helper.SCRIPTS.parent / 'strategies'}:/strategies:ro" in argv

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
    def test_a_signal_to_an_image_life_goes_to_its_container(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]], bin_dir: Path
    ) -> None:
        # A KILL to the `docker run` client would leave the engine running in the container.
        argv_file = _recording_docker(bin_dir)
        run("init", "r1")
        run("start", "r1", "first", "--preset", "paper-replay", "--image", "img:sha-1")
        run("await", "r1", "first", "--exit", "--timeout", "10")

        code, _ = run("signal", "r1", "first", "KILL")

        run_argv, kill_argv = (line.split() for line in argv_file.read_text().splitlines())
        container = run_argv[run_argv.index("--name") + 1]
        assert code == 0
        assert kill_argv == ["kill", "--signal", "KILL", container]

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
    def test_cleanup_stops_the_container_of_an_image_life(
        self,
        helper: ModuleType,
        run: Callable[..., tuple[int, str]],
        bin_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A KILL to the `docker run` client leaves the container running. The client
        # may also be gone while the container runs on. So cleanup stops it by name.
        argv_file = _recording_docker(bin_dir)
        run("init", "r1")
        run("start", "r1", "first", "--preset", "paper-replay", "--image", "img:sha-1")
        run("await", "r1", "first", "--exit", "--timeout", "10")
        # The secrets scan reads the repo .env. Point it at a directory with none.
        monkeypatch.setattr(helper, "ROOT", tmp_path)

        code, _ = run("cleanup", "r1")

        lines = [line.split() for line in argv_file.read_text().splitlines()]
        container = lines[0][lines[0].index("--name") + 1]
        assert code == 0
        assert lines[1:] == [["stop", "--timeout", "15", container]]

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
    def test_cleanup_keeps_the_scratch_when_docker_cannot_stop_the_container(
        self,
        helper: ModuleType,
        run: Callable[..., tuple[int, str]],
        bin_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The engine may still be running. Keeping the scratch lets cleanup run again.
        _docker_that_fails_stop(bin_dir, "Cannot connect to the Docker daemon")
        run("init", "r1")
        run("start", "r1", "first", "--preset", "paper-replay", "--image", "img:sha-1")
        run("await", "r1", "first", "--exit", "--timeout", "10")
        monkeypatch.setattr(helper, "ROOT", tmp_path)

        code, out = run("cleanup", "r1")

        assert code == 1
        assert "could not stop container verify-r1-first" in out
        assert helper.scratch("r1").exists()

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
    def test_cleanup_passes_over_a_container_that_is_already_gone(
        self,
        helper: ModuleType,
        run: Callable[..., tuple[int, str]],
        bin_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The life runs with --rm, so a life that exited took its container with it.
        _docker_that_fails_stop(
            bin_dir, "Error response from daemon: No such container: verify-r1-first"
        )
        run("init", "r1")
        run("start", "r1", "first", "--preset", "paper-replay", "--image", "img:sha-1")
        run("await", "r1", "first", "--exit", "--timeout", "10")
        monkeypatch.setattr(helper, "ROOT", tmp_path)

        code, _ = run("cleanup", "r1")

        assert code == 0
        assert not helper.scratch("r1").exists()

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
    def test_an_image_life_joins_the_network_it_is_given(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]], bin_dir: Path
    ) -> None:
        # The broker advertises localhost:9092, so the engine has to share its network.
        argv_file = _recording_docker(bin_dir)
        run("init", "r1")

        code, _ = run(
            "start", "r1", "first", "--preset", "paper-replay",
            "--image", "img:sha-1", "--network", "container:kafka-1",
        )  # fmt: skip
        run("await", "r1", "first", "--exit", "--timeout", "10")

        argv = argv_file.read_text().split()
        assert code == 0
        assert argv[argv.index("--network") + 1] == "container:kafka-1"

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
    def test_a_container_env_reaches_the_container_and_not_the_helper(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]], bin_dir: Path
    ) -> None:
        # Inside the broker's network the store is postgres:5432. The helper still
        # reads it from the host at localhost:5432, through the scratch .env.
        argv_file = _recording_docker(bin_dir)
        run("init", "r1")
        dsn = "TICKWRIGHT_POSTGRES__DSN=postgresql://u:p@postgres:5432/db"

        code, _ = run(
            "start", "r1", "first", "--preset", "paper-replay",
            "--image", "img:sha-1", "--container-env", dsn,
        )  # fmt: skip
        run("await", "r1", "first", "--exit", "--timeout", "10")

        argv = argv_file.read_text().split()
        assert code == 0
        assert argv[argv.index("-e") + 1] == dsn
        assert "TICKWRIGHT_POSTGRES__DSN" not in (helper.scratch("r1") / ".env").read_text()
        assert dsn in (helper.evidence("r1") / "first.env.txt").read_text()

    def test_a_container_env_never_takes_the_signing_key(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]], bin_dir: Path
    ) -> None:
        # Every container variable is written to the evidence, so a key there would leak.
        _recording_docker(bin_dir)
        run("init", "r1")

        code, out = run(
            "start", "r1", "first", "--preset", "paper-replay", "--image", "img:sha-1",
            "--container-env", "TICKWRIGHT_HYPERLIQUID__SIGNING_KEY=0xabc",
        )  # fmt: skip

        assert code == 1
        assert "never pass the signing key through --container-env" in out
        assert not (helper.evidence("r1") / "first.env.txt").exists()

    def test_an_image_life_refuses_to_forward_the_key(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]], bin_dir: Path
    ) -> None:
        # The key would reach the `docker run` client, never the engine in the container.
        _recording_docker(bin_dir)
        run("init", "r1")

        code, out = run(
            "start", "r1", "first", "--preset", "paper-replay", "--image", "img:sha-1",
            "--forward-key",
        )  # fmt: skip

        assert code == 1
        assert "--forward-key does not reach a container" in out
        assert not (helper.evidence("r1") / "first.env.txt").exists()

    @pytest.mark.parametrize(
        "flag", [["--network", "container:kafka-1"], ["--container-env", "A=1"]]
    )
    def test_a_container_flag_without_an_image_is_refused(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]], flag: list[str]
    ) -> None:
        # A venv life would drop it without a word.
        run("init", "r1")

        code, out = run("start", "r1", "first", "--preset", "paper-replay", *flag)

        assert code == 1
        assert f"{flag[0]} needs --image" in out
        assert not (helper.evidence("r1") / "first.env.txt").exists()


def _testnet_life(
    helper: ModuleType,
    run_id: str,
    life: str,
    *,
    orders: dict[str, str],
    testnet: bool = True,
) -> None:
    """What a testnet life leaves: a materialised log, an env copy, and its orders.

    ``orders`` maps each cloid to the venue oid the ack gave it."""
    _finished_life(
        helper,
        run_id,
        life,
        exit_code=0,
        events=[],
        orders=[(c, "filled") for c in orders],
        venue_oids=orders,
    )
    evidence = helper.evidence(run_id)
    events = [
        {"event": "engine.starting", "timestamp": "2026-09-17T18:19:13.773000Z"},
        {
            "event": "account.materialised",
            "account_id": "hyperliquid-testnet-0xAbC0000000000000000000000000000000000001",
            "timestamp": "2026-09-17T18:19:13.773000Z",
        },
    ]
    (evidence / f"{life}.stderr.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    (evidence / f"{life}.env.txt").write_text(
        f"TICKWRIGHT_HYPERLIQUID__TESTNET={'true' if testnet else 'false'}\n"
    )


class TestVenueFills:
    """``venue-fills`` sums the venue's fee over every fill this life's orders produced.

    The venue splits one order into partial fills at will, so "the two fills"
    is not a number a recipe can count on. The cut is the venue oid: a fill
    belongs to this life when its oid is an ``orders`` row's ``venue_oid``.
    Time is not the cut, so a laptop clock ahead of the venue's cannot drop the
    first fill. The cloid is not the cut either, because every run derives the
    same cloid from the same signal id, so a past run's fill carries it too.
    """

    def test_sums_every_partial_fill_of_this_lifes_orders(
        self,
        helper: ModuleType,
        run: Callable[..., tuple[int, str]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        run("init", "r1")
        _testnet_life(helper, "r1", "rt", orders={"0xbuy": "71", "0xsell": "72"})
        start_ms = 1789669153773
        venue = [
            {"time": start_ms + 90_000, "fee": "0.018", "oid": 72, "cloid": "0xsell"},
            {"time": start_ms + 90_000, "fee": "0.016614", "oid": 72, "cloid": "0xsell"},
            {"time": start_ms + 2_000, "fee": "0.017999", "oid": 71, "cloid": "0xbuy"},
            {"time": start_ms + 2_000, "fee": "0.014539", "oid": 71, "cloid": "0xbuy"},
            # The venue clock behind the laptop's: this fill is stamped before
            # the life's first log line and still belongs to it.
            {"time": start_ms - 2_000, "fee": "0.002076", "oid": 71, "cloid": "0xbuy"},
            # A past run placed the same cloid, so the cloid alone would adopt
            # this fill. Its oid is another placement's.
            {"time": start_ms - 600_000, "fee": "0.5", "oid": 50, "cloid": "0xbuy"},
            {"time": start_ms + 5_000, "fee": "0.5", "oid": 73},
        ]
        seen: dict[str, str] = {}

        def fake_fetch(api_url: str, address: str) -> list[dict]:
            seen.update(api_url=api_url, address=address)
            return venue

        monkeypatch.setattr(helper, "fetch_user_fills", fake_fetch)

        code, out = run("venue-fills", "r1", "rt")

        assert code == 0
        assert out.splitlines()[0] == "0.069228"
        assert seen == {
            "api_url": "https://api.hyperliquid-testnet.xyz",
            "address": "0xAbC0000000000000000000000000000000000001",
        }
        written = json.loads((helper.evidence("r1") / "rt.venue-fills.json").read_text())
        assert written["fee_sum"] == "0.069228"
        assert written["venue_oids"] == ["71", "72"]
        assert [f["oid"] for f in written["fills"]] == [72, 72, 71, 71, 71]

    def test_no_fill_for_this_lifes_orders_is_a_failure(
        self,
        helper: ModuleType,
        run: Callable[..., tuple[int, str]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        run("init", "r1")
        _testnet_life(helper, "r1", "rt", orders={"0xbuy": "71"})
        monkeypatch.setattr(helper, "fetch_user_fills", lambda *_: [{"fee": "1", "oid": 50}])

        code, out = run("venue-fills", "r1", "rt")

        assert code == 1
        assert "no venue fill for" in out

    def test_refuses_a_life_that_never_materialised(
        self, helper: ModuleType, run: Callable[..., tuple[int, str]]
    ) -> None:
        run("init", "r1")
        _finished_life(helper, "r1", "rt", exit_code=0, events=[], orders=[])

        code, out = run("venue-fills", "r1", "rt")

        assert code == 1
        assert "account.materialised" in out

    def test_refuses_a_life_that_did_not_run_on_testnet(
        self,
        helper: ModuleType,
        run: Callable[..., tuple[int, str]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        run("init", "r1")
        _testnet_life(helper, "r1", "rt", orders={"0xbuy": "71"}, testnet=False)
        calls: list[str] = []

        def fake_fetch(api_url: str, address: str) -> list[dict]:
            calls.append(address)
            return []

        monkeypatch.setattr(helper, "fetch_user_fills", fake_fetch)

        code, out = run("venue-fills", "r1", "rt")

        assert code == 1
        assert "testnet venue only" in out
        assert calls == []

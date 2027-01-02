"""``scripts/flaky_report.py`` lists the tests whose answer changed between runs.

The nightly workflow runs the suite three times in random order and hands the
three junit reports to this script. A test that passes in one order and fails
in another depends on what ran before it.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "flaky_report.py"


@pytest.fixture(scope="module")
def flaky():
    """The script as a module. It is in ``sys.modules`` only while these tests run,
    as the dataclass in it looks its own module up there."""
    spec = importlib.util.spec_from_file_location("flaky_report", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["flaky_report"] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop("flaky_report", None)


PASS = ""
FAIL = '<failure message="assert 1 == 2">trace</failure>'
ERROR = '<error message="fixture broke">trace</error>'
SKIP = '<skipped type="pytest.skip" message="needs git">reason</skipped>'
XFAIL = '<skipped type="pytest.xfail" message="known bug"></skipped>'


def report(tmp_path: Path, name: str, **tests: str) -> Path:
    cases = "".join(
        f'<testcase classname="tests.test_x" name="{test}">{body}</testcase>'
        for test, body in tests.items()
    )
    path = tmp_path / name
    path.write_text(
        f'<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite>{cases}'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    return path


def test_a_report_gives_one_answer_for_each_test(flaky, tmp_path: Path):
    path = report(tmp_path, "one.xml", a=PASS, b=FAIL, c=ERROR, d=SKIP, e=XFAIL)
    assert flaky.read_report(path) == {
        "tests.test_x::a": "passed",
        "tests.test_x::b": "failed",
        "tests.test_x::c": "failed",
        "tests.test_x::d": "skipped",
        "tests.test_x::e": "xfailed",
    }


def test_three_runs_that_agree_and_pass_are_clean(flaky, tmp_path: Path):
    runs = [flaky.read_report(report(tmp_path, f"{n}.xml", a=PASS, b=SKIP)) for n in range(3)]
    result = flaky.compare(runs)
    assert result.changed == {}
    assert result.always_failed == []
    assert result.clean


def test_a_test_whose_answer_changed_is_listed_with_each_answer(flaky, tmp_path: Path):
    runs = [
        flaky.read_report(report(tmp_path, "1.xml", a=PASS, b=PASS, c=SKIP)),
        flaky.read_report(report(tmp_path, "2.xml", a=PASS, b=FAIL, c=PASS)),
        flaky.read_report(report(tmp_path, "3.xml", a=PASS, b=PASS, c=SKIP)),
    ]
    result = flaky.compare(runs)
    assert result.changed == {
        "tests.test_x::b": ["passed", "failed", "passed"],
        "tests.test_x::c": ["skipped", "passed", "skipped"],
    }
    assert result.always_failed == []
    assert not result.clean


def test_a_test_missing_from_one_run_changed_its_answer(flaky, tmp_path: Path):
    """A worker that died takes its tests out of the report."""
    runs = [
        flaky.read_report(report(tmp_path, "1.xml", a=PASS, b=PASS)),
        flaky.read_report(report(tmp_path, "2.xml", a=PASS)),
    ]
    assert flaky.compare(runs).changed == {"tests.test_x::b": ["passed", "did not run"]}


def test_a_test_written_twice_failed_if_either_entry_failed(flaky, tmp_path: Path):
    """pytest writes a test twice when its teardown fails after the call passed."""
    def twice(name: str, first: str, second: str) -> Path:
        path = tmp_path / name
        path.write_text(
            "<testsuites><testsuite>"
            f'<testcase classname="tests.test_x" name="a">{first}</testcase>'
            f'<testcase classname="tests.test_x" name="a">{second}</testcase>'
            "</testsuite></testsuites>",
            encoding="utf-8",
        )
        return path

    assert flaky.read_report(twice("1.xml", PASS, ERROR)) == {"tests.test_x::a": "failed"}
    assert flaky.read_report(twice("2.xml", FAIL, PASS)) == {"tests.test_x::a": "failed"}
    assert flaky.read_report(twice("3.xml", PASS, PASS)) == {"tests.test_x::a": "passed"}
    assert flaky.read_report(twice("4.xml", SKIP, PASS)) == {"tests.test_x::a": "passed"}


def test_a_test_that_failed_every_time_is_listed_apart(flaky, tmp_path: Path):
    runs = [flaky.read_report(report(tmp_path, f"{n}.xml", a=PASS, b=FAIL)) for n in range(3)]
    result = flaky.compare(runs)
    assert result.changed == {}
    assert result.always_failed == ["tests.test_x::b"]
    assert not result.clean


def test_the_report_names_the_tests_and_counts_each_run(flaky, tmp_path: Path):
    runs = [
        flaky.read_report(report(tmp_path, "1.xml", a=PASS, b=PASS, c=FAIL)),
        flaky.read_report(report(tmp_path, "2.xml", a=PASS, b=FAIL, c=FAIL)),
    ]
    text = flaky.render(runs, flaky.compare(runs))
    assert "| 1 | 3 | 2 | 1 | 0 |" in text
    assert "| 2 | 3 | 1 | 2 | 0 |" in text
    assert "Tests whose answer changed: 1" in text
    assert "- `tests.test_x::b`: passed, failed" in text
    assert "Tests that failed in every run: 1" in text
    assert "- `tests.test_x::c`" in text


def test_a_long_list_is_cut_and_says_how_many_are_left(flaky, tmp_path: Path):
    names = {f"t{n:03d}": PASS for n in range(120)}
    first = flaky.read_report(report(tmp_path, "1.xml", **names))
    second = flaky.read_report(report(tmp_path, "2.xml", **{name: FAIL for name in names}))
    text = flaky.render([first, second], flaky.compare([first, second]))
    assert "Tests whose answer changed: 120" in text
    assert text.count("- `tests.test_x::t") == flaky.MAX_LISTED
    assert f"and {120 - flaky.MAX_LISTED} more" in text


def run_script(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True, text=True, check=False,
    )


def test_the_command_passes_when_the_runs_agree(tmp_path: Path):
    reports = [report(tmp_path, f"{n}.xml", a=PASS, b=XFAIL) for n in range(3)]
    summary = tmp_path / "summary.md"
    done = run_script(*reports, "--summary", summary)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Tests whose answer changed: 0" in done.stdout
    assert summary.read_text(encoding="utf-8") == done.stdout


def test_the_command_fails_when_an_answer_changed(tmp_path: Path):
    reports = [
        report(tmp_path, "1.xml", a=PASS), report(tmp_path, "2.xml", a=FAIL),
        report(tmp_path, "3.xml", a=PASS),
    ]
    done = run_script(*reports)
    assert done.returncode == 1
    assert "- `tests.test_x::a`: passed, failed, passed" in done.stdout


def test_a_run_that_wrote_no_report_fails_the_command(tmp_path: Path):
    """A run that crashed before its report must not read as a clean night."""
    good = report(tmp_path, "1.xml", a=PASS)
    done = run_script(good, tmp_path / "missing.xml", good)
    assert done.returncode == 1
    assert "Run 2 gave no answers: missing.xml cannot be read" in done.stdout
    assert "Tests whose answer changed: 0" in done.stdout


def test_runs_that_ran_no_test_fail_the_command(tmp_path: Path):
    """pytest writes a report even when it could not collect one test."""
    empty = [report(tmp_path, f"{n}.xml") for n in range(3)]
    done = run_script(*empty)
    assert done.returncode == 1
    for number in (1, 2, 3):
        assert f"Run {number} gave no answers: {number - 1}.xml holds no test" in done.stdout
    # One empty run beside two good ones fails too.
    good = report(tmp_path, "good.xml", a=PASS)
    done = run_script(good, empty[0], good)
    assert done.returncode == 1
    assert "Run 2 gave no answers: 0.xml holds no test" in done.stdout


def test_one_report_alone_cannot_be_compared(tmp_path: Path):
    done = run_script(report(tmp_path, "1.xml", a=PASS))
    assert done.returncode == 2
    assert "at least two" in done.stderr


def test_a_report_with_a_document_type_is_refused(tmp_path: Path):
    bad = tmp_path / "bad.xml"
    bad.write_text(
        '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><testsuites></testsuites>',
        encoding="utf-8",
    )
    done = run_script(bad, report(tmp_path, "2.xml", a=PASS))
    assert done.returncode == 1
    assert "Run 1 gave no answers: bad.xml declares a document type" in done.stdout

"""Acceptance tests for issue #15: the spec gate (start, check-red, check-green).

Each test builds a temporary git repo holding the demo spec and a tiny pytest
suite that writes JUnit XML. Nothing touches the network.
Run from the repo root: python3 -m pytest .github/scripts
"""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from test_spec_parse import EXPECTED_PRS, contract_sha256

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "skills" / "spec-to-code" / "scripts" / "spec_gate.py"
FIXTURE = ROOT / ".github" / "scripts" / "fixtures" / "spec_demo.md"
JUNIT = ROOT / ".github" / "scripts" / "fixtures" / "junit"
sys.path.insert(0, str(GATE.parent))
import spec_gate  # noqa: E402
SPEC_REF = "docs/spec.md"

IMPORT_SRC = (
    "import pathlib, sys\n"
    "sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))\n"
    "from calc import add\n\n"
)
AC_1_TEST = "def test_demo__ac_1_two_and_three():\n    assert add(2, 3) == 5\n\n"
AC_2_TEST = "def test_demo__ac_2_minus_one_and_one():\n    assert add(-1, 1) == 0\n\n"
AC_3_TEST = "def test_demo__ac_3_greets():\n    assert add(0, 0) == 'Hello, Ada'\n\n"
AC_2_ERROR = (
    "import pytest\n\n"
    "@pytest.fixture\ndef broken():\n    raise RuntimeError('fixture is broken')\n\n"
    "def test_demo__ac_2_minus_one_and_one(broken):\n    assert add(-1, 1) == 0\n\n"
)
AC_2_PASSES = "def test_demo__ac_2_minus_one_and_one():\n    assert True\n\n"
STUB = "def add(a, b):\n    return None\n"
FIXED = "def add(a, b):\n    return a + b\n"


def git(repo, *args):
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result.stdout.strip()


def gate(repo, *args, env=None):
    return subprocess.run(
        [sys.executable, str(GATE), *args], cwd=repo, capture_output=True, text=True, env=env
    )


def out(result):
    return result.stdout + result.stderr


def write(repo, rel, text):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def commit(repo, message, *paths):
    git(repo, "add", *(paths or ["-A"]))
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def config(lint="true"):
    return {
        "suites": [
            {
                "name": "unit",
                "globs": ["tests/**"],
                "run": f"'{sys.executable}' -m pytest -q -p no:cacheprovider tests --junitxml={{junit}}",
                "failure_pattern": "AssertionError",
            }
        ],
        "lint": lint,
        "protected": ["pytest.ini"],
    }


def config_path(repo):
    return repo / ".git" / "spec-gate" / "demo" / "config.json"


def write_config(repo, cfg):
    path = config_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2))


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Gate Test")
    git(repo, "config", "user.email", "gate@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    write(repo, SPEC_REF, FIXTURE.read_text())
    write(repo, "src/calc.py", STUB)
    write(repo, "tests/test_base.py", "def test_base():\n    assert True\n")
    write(repo, "pytest.ini", "[pytest]\n")
    commit(repo, "base")
    git(repo, "switch", "-q", "-c", "pr-1")
    write_config(repo, config())
    return repo


def start(repo, ref=SPEC_REF, k="1", env=None):
    result = gate(repo, "start", ref, k, env=env)
    assert result.returncode == 0, out(result)
    return "\n".join(l for l in result.stdout.splitlines() if l.startswith("Spec"))


def commit_red(repo, test_text, ref=SPEC_REF, env=None):
    trailers = start(repo, ref, env=env)
    write(repo, "tests/test_calc.py", IMPORT_SRC + test_text)
    return commit(repo, f"test(calc): add two numbers [red]\n\n{trailers}")


def test_spec_gate__ac_5_start_prints_the_four_trailers(repo):
    result = gate(repo, "start", SPEC_REF, "1")
    assert result.returncode == 0, out(result)
    lines = result.stdout.splitlines()
    config_sha = hashlib.sha256(config_path(repo).read_bytes()).hexdigest()
    assert f"Spec: {SPEC_REF}" in lines
    assert "Spec-PR: 1" in lines
    assert f"Spec-SHA256: {contract_sha256(EXPECTED_PRS[0])}" in lines
    assert f"Spec-Config-SHA256: {config_sha}" in lines


def test_spec_gate__ac_6_check_red_passes_on_exactly_the_failing_expected_tests(repo):
    red = commit_red(repo, AC_1_TEST + AC_2_TEST)
    result = gate(repo, "check-red", SPEC_REF, red)
    assert result.returncode == 0, out(result)
    assert "PASS" in result.stdout


def fake_gh(tmp_path, body):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    body_file = tmp_path / "issue_body.md"
    body_file.write_text(body)
    gh = bin_dir / "gh"
    gh.write_text(f"#!/bin/sh\ncat '{body_file}'\n")
    gh.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    return env, body_file


@pytest.mark.parametrize("case", ["missing token", "extra token", "junit error", "ac changed", "config changed"])
def test_spec_gate__ac_7_check_red_is_terminal_and_names_the_problem(repo, tmp_path, case):
    ref, env = SPEC_REF, None
    if case == "missing token":
        red, named = commit_red(repo, AC_1_TEST), "demo__ac_2"
    elif case == "extra token":
        red, named = commit_red(repo, AC_1_TEST + AC_2_TEST + AC_3_TEST), "demo__ac_3"
    elif case == "junit error":
        red, named = commit_red(repo, AC_1_TEST + AC_2_ERROR), "demo__ac_2"
    elif case == "ac changed":
        ref = "github:example/demo#1"
        env, body_file = fake_gh(tmp_path, FIXTURE.read_text())
        red = commit_red(repo, AC_1_TEST + AC_2_TEST, ref=ref, env=env)
        body_file.write_text(FIXTURE.read_text().replace("it returns 5.", "it yields 5."))
        named = "Spec-SHA256"
    else:
        red = commit_red(repo, AC_1_TEST + AC_2_TEST)
        write_config(repo, config(lint="false"))
        named = "config"
    result = gate(repo, "check-red", ref, red, env=env)
    assert result.returncode == 2, out(result)
    assert named in out(result)


def test_spec_gate__ac_8_check_red_reports_an_expected_test_that_already_passes(repo):
    red = commit_red(repo, AC_1_TEST + AC_2_PASSES)
    result = gate(repo, "check-red", SPEC_REF, red)
    assert result.returncode == 3, out(result)
    assert "demo__ac_2" in out(result)


def test_spec_gate__ac_9_check_green_passes_inside_scope_and_budget(repo):
    red = commit_red(repo, AC_1_TEST + AC_2_TEST)
    write(repo, "src/calc.py", FIXED)
    commit(repo, "feat(calc): add two numbers [green]")
    result = gate(repo, "check-green", SPEC_REF, red)
    assert result.returncode == 0, out(result)
    assert "PASS" in result.stdout


@pytest.mark.parametrize("rel", ["tests/test_calc.py", "src/other.py"])
def test_spec_gate__ac_10_check_green_is_terminal_on_test_edit_or_out_of_scope_file(repo, rel):
    red = commit_red(repo, AC_1_TEST + AC_2_TEST)
    write(repo, "src/calc.py", FIXED)
    target = repo / rel
    write(repo, rel, (target.read_text() if target.exists() else "") + "# extra line\n")
    commit(repo, "feat(calc): add two numbers [green]")
    result = gate(repo, "check-green", SPEC_REF, red)
    assert result.returncode == 2, out(result)
    assert rel in out(result)


def test_spec_gate__ac_11_third_retryable_on_a_pr_becomes_terminal(repo):
    red = commit_red(repo, AC_1_TEST + AC_2_TEST)
    write(repo, "src/calc.py", "def add(a, b):\n    return a - b\n")
    commit(repo, "feat(calc): add two numbers [green]")
    codes = [gate(repo, "check-green", SPEC_REF, red).returncode for _ in range(3)]
    assert codes == [1, 1, 2]


# PR 3: pre-push hook, restore, open-pr


def add_remote(repo, tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git(repo, "remote", "add", "origin", str(remote))
    return remote


def remote_has(repo, branch):
    return bool(git(repo, "ls-remote", "origin", f"refs/heads/{branch}"))


def push(repo, branch):
    return subprocess.run(["git", "push", "origin", branch], cwd=repo, capture_output=True, text=True)


def hooks_path(repo):
    result = subprocess.run(
        ["git", "config", "--local", "--get", "core.hooksPath"], cwd=repo, capture_output=True, text=True
    )
    return result.returncode, result.stdout


def test_spec_gate__ac_12_pre_push_refuses_a_failing_run_branch_only(repo, tmp_path):
    add_remote(repo, tmp_path)
    commit_red(repo, AC_1_TEST + AC_2_TEST)
    write(repo, "src/calc.py", "def add(a, b):\n    return a - b\n")
    commit(repo, "feat(calc): add two numbers [green]")
    refused = push(repo, "pr-1")
    assert refused.returncode != 0, out(refused)
    assert not remote_has(repo, "pr-1")

    git(repo, "switch", "-q", "-c", "other", "main")
    write(repo, "notes.txt", "unrelated\n")
    commit(repo, "docs: unrelated change", "notes.txt")
    allowed = push(repo, "other")
    assert allowed.returncode == 0, out(allowed)
    assert remote_has(repo, "other")


@pytest.mark.parametrize("before", [None, "custom-hooks"], ids=["unset", "set"])
def test_spec_gate__ac_13_finish_restores_hooks_path(repo, before):
    if before:
        git(repo, "config", "--local", "core.hooksPath", before)
    original = hooks_path(repo)
    start(repo)
    assert hooks_path(repo) != original, "start did not install the hook"
    result = gate(repo, "finish", "demo")
    assert result.returncode == 0, out(result)
    assert hooks_path(repo) == original


def recording_gh(tmp_path):
    """A `gh` on PATH that records each call (and any --body-file text) and prints a PR URL."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh_calls.jsonl"
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "body = None\n"
        "if '--body-file' in args:\n"
        "    body = open(args[args.index('--body-file') + 1]).read()\n"
        "elif '--body' in args:\n"
        "    body = args[args.index('--body') + 1]\n"
        f"with open({str(log)!r}, 'a') as f:\n"
        "    f.write(json.dumps({'args': args, 'body': body}) + '\\n')\n"
        "print('https://github.com/example/demo/pull/1')\n"
    )
    gh.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    return env, log


def gh_calls(log):
    return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []


def test_spec_gate__ac_14_open_pr_refuses_on_failure_and_writes_evidence(repo, tmp_path):
    add_remote(repo, tmp_path)
    env, log = recording_gh(tmp_path)
    body = tmp_path / "body.md"
    body.write_text("## Intent\nAdd two numbers.\n\n## AC map\n| AC | Test |\n")
    red = commit_red(repo, AC_1_TEST + AC_2_TEST)
    write(repo, "src/calc.py", "def add(a, b):\n    return a - b\n")
    commit(repo, "feat(calc): add two numbers [green]")

    refused = gate(repo, "open-pr", SPEC_REF, red, "--body", str(body), env=env)
    assert refused.returncode != 0, out(refused)
    assert not remote_has(repo, "pr-1")
    assert not [c for c in gh_calls(log) if c["args"][:2] == ["pr", "create"]]

    write(repo, "src/calc.py", FIXED)
    commit(repo, "fix(calc): add, not subtract")
    head = git(repo, "rev-parse", "HEAD")
    opened = gate(repo, "open-pr", SPEC_REF, red, "--body", str(body), env=env)
    assert opened.returncode == 0, out(opened)
    assert remote_has(repo, "pr-1")
    creates = [c for c in gh_calls(log) if c["args"][:2] == ["pr", "create"]]
    assert len(creates) == 1
    assert "--draft" in creates[0]["args"]
    text = creates[0]["body"]
    assert text.startswith(body.read_text().rstrip())
    evidence = text[len(body.read_text().rstrip()):]
    assert "Evidence" in evidence
    assert red in evidence and head in evidence
    assert "PASS" in evidence
    assert evidence.rstrip().endswith("</details>")
# Merge-decision follow-ups on #17.


def test_spec_gate__ac_7_a_gate_crash_is_terminal_not_retryable(repo, tmp_path):
    bin_dir = tmp_path / "git-only-bin"
    bin_dir.mkdir()
    git_path = subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip()
    (bin_dir / "git").symlink_to(git_path)
    env = dict(os.environ)
    env["PATH"] = str(bin_dir)  # no gh: fetching a github: spec raises inside the gate
    result = gate(repo, "start", "github:example/demo#1", "1", env=env)
    assert result.returncode == 2, out(result)
    assert "Traceback" not in out(result)
    assert out(result).startswith("TERMINAL"), out(result)


def test_spec_gate__ac_6_token_needs_a_left_boundary(repo):
    other = "def test_xdemo__ac_3_belongs_to_another_spec():\n    assert add(1, 1) == 3\n\n"
    red = commit_red(repo, AC_1_TEST + AC_2_TEST + other)
    result = gate(repo, "check-red", SPEC_REF, red)
    assert result.returncode == 0, out(result)


# Issue #20: red verdicts across test runners.

AC_2_CRASH = "def test_demo__ac_2_minus_one_and_one():\n    assert add(-1, 1).nope == 0\n\n"
AC_2_TEARDOWN = (
    "import pytest\n\n"
    "@pytest.fixture\ndef leaky():\n    yield\n    raise RuntimeError('teardown is broken')\n\n"
    "def test_demo__ac_2_minus_one_and_one(leaky):\n    assert add(-1, 1) == 0\n\n"
)
AC_2_SKIPPED = (
    "import pytest\n\n"
    "@pytest.mark.skip(reason='later')\n"
    "def test_demo__ac_2_minus_one_and_one():\n    assert add(-1, 1) == 0\n\n"
)


@pytest.mark.parametrize("pattern, said", [
    (None, "needs failure_pattern"),
    ("", "needs failure_pattern"),
    ("(", "not a valid regex"),
    ("x*", "matches anything"),
])
def test_spec_gate__load_config_rejects_a_bad_failure_pattern(repo, pattern, said):
    cfg = config()
    if pattern is None:
        del cfg["suites"][0]["failure_pattern"]
    else:
        cfg["suites"][0]["failure_pattern"] = pattern
    write_config(repo, cfg)
    result = gate(repo, "start", SPEC_REF, "1")
    assert result.returncode == 2, out(result)
    assert said in out(result)


@pytest.mark.parametrize("test_text, said", [
    (AC_2_CRASH, "not for the asserted reason"),
    (AC_2_SKIPPED, "was not run"),
    (AC_2_ERROR, "errors outside the test body"),
    (AC_2_TEARDOWN, "errors outside the test body"),
], ids=["crash", "skip", "fixture error", "teardown error"])
def test_spec_gate__check_red_needs_an_assertion_failure(repo, test_text, said):
    red = commit_red(repo, AC_1_TEST + test_text)
    result = gate(repo, "check-red", SPEC_REF, red)
    assert result.returncode == 2, out(result)
    assert "demo__ac_2" in out(result) and said in out(result)


def test_spec_gate__already_satisfied_names_expected_fail_markers(repo):
    red = commit_red(repo, AC_1_TEST + AC_2_PASSES)
    result = gate(repo, "check-red", SPEC_REF, red)
    assert result.returncode == 3, out(result)
    assert "expected-fail marker" in out(result)


def test_spec_gate__a_test_missing_from_the_report_names_the_causes(repo):
    red = commit_red(repo, AC_1_TEST)
    assert "didn't build, or the run aborted" in out(gate(repo, "check-red", SPEC_REF, red))

    red = commit_red(repo, AC_1_TEST + AC_2_TEST)
    write(repo, "src/calc.py", "raise ImportError('broken build')\n")
    commit(repo, "feat(calc): add two numbers [green]")
    result = gate(repo, "check-green", SPEC_REF, red)
    assert result.returncode == 1, out(result)
    assert "in the report at head" in out(result) and "didn't build, or the run aborted" in out(result)


# (fixture, failure_pattern, {AC n: expected red verdict}). "missing" means absent from the report.
RUNNERS = {
    "pytest": ("pytest.xml", "AssertionError",
               {1: "red", 2: "not for the asserted reason", 3: "was not run", 4: "was not run",
                5: "errors outside the test body"}),
    "node:test": ("node-test.xml", "AssertionError|ERR_ASSERTION",
                  {1: "red", 2: "not for the asserted reason", 3: "was not run", 4: "was not run",
                   5: "not for the asserted reason"}),
    "nextest": ("nextest.xml", "assertion .*failed|assertion failed",
                {1: "red", 2: "not for the asserted reason", 3: "missing", 4: "passes at red",
                 6: "not for the asserted reason"}),
    "maestro": ("maestro.xml", "Assertion is false", {1: "red", 2: "not for the asserted reason"}),
    "vitest": ("vitest.xml", "AssertionError",
               {1: "red", 2: "not for the asserted reason", 3: "was not run", 4: "passes at red",
                5: "was not run"}),
    "jest": ("jest.xml", r"expect\(received\)",
             {1: "red", 2: "not for the asserted reason", 3: "was not run", 4: "passes at red",
              5: "not for the asserted reason"}),
    "go": ("go-gotestsum.xml", r"\bwant\b",
           {1: "red", 3: "was not run", 6: "not for the asserted reason", 7: "missing"}),
}
SG_TOKEN = re.compile(r"(?<![a-z0-9])sg__ac_(\d+)(?!\d)")


def red_verdicts(fixture, pattern):
    cases = spec_gate.read_junit(JUNIT / fixture, "suite")
    assert cases is not None, fixture
    assert {c.status for c in cases} <= {"passed", "failed", "errored", "skipped"}
    verdicts = {}
    for case in cases:
        for n in SG_TOKEN.findall(case.name):
            verdict = spec_gate.red_problem(case, pattern, int(n))
            verdicts[int(n)] = verdict[1] if verdict else "red"
    return verdicts


@pytest.mark.parametrize("runner", sorted(RUNNERS))
def test_spec_gate__runner_fixtures_get_the_red_verdict_in_the_table(runner):
    fixture, pattern, expected = RUNNERS[runner]
    assert spec_gate.pattern_problems(runner, pattern) == []
    verdicts = red_verdicts(fixture, pattern)
    for n, want in expected.items():
        if want == "missing":
            assert n not in verdicts, f"{runner} AC-{n}"
        elif want == "red":
            assert verdicts.get(n) == "red", f"{runner} AC-{n}: {verdicts.get(n)}"
        else:
            assert want in (verdicts.get(n) or ""), f"{runner} AC-{n}: {verdicts.get(n)}"


def test_spec_gate__assert_as_a_pattern_accepts_a_pytest_crash():
    """Why the pattern must not be a word from test code: pytest's failure text quotes the source."""
    assert red_verdicts("pytest.xml", "assert")[2] == "red"
    assert red_verdicts("pytest.xml", "AssertionError")[2] != "red"


@pytest.mark.parametrize("message", ["Add(2, 3) = 0, want 5", "got 0 want 5"])
def test_spec_gate__go_pattern_accepts_a_want_message_with_or_without_a_comma(message):
    case = spec_gate.Case("go", "pkg::Test_sg__ac_1_x", "Test_sg__ac_1_x", "failed",
                          f"Failed\n=== RUN   Test_sg__ac_1_x\n    x_test.go:7: {message}\n--- FAIL: Test_sg__ac_1_x\n")
    assert spec_gate.red_problem(case, r"\bwant\b", 1) is None

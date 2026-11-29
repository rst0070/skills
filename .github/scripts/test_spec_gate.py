"""Acceptance tests for issue #15: the spec gate (start, check-red, check-green).

Each test builds a temporary git repo holding the demo spec and a tiny pytest
suite that writes JUnit XML. Nothing touches the network.
Run from the repo root: python3 -m pytest .github/scripts
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_spec_parse import EXPECTED_PRS, contract_sha256

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "skills" / "spec-to-code" / "scripts" / "spec_gate.py"
FIXTURE = ROOT / ".github" / "scripts" / "fixtures" / "spec_demo.md"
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
                "failure_pattern": "assert",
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


# Merge-decision follow-ups on #17.


@pytest.mark.xfail(strict=True)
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


@pytest.mark.xfail(strict=True)
def test_spec_gate__ac_6_token_needs_a_left_boundary(repo):
    other = "def test_xdemo__ac_3_belongs_to_another_spec():\n    assert add(1, 1) == 3\n\n"
    red = commit_red(repo, AC_1_TEST + AC_2_TEST + other)
    result = gate(repo, "check-red", SPEC_REF, red)
    assert result.returncode == 0, out(result)

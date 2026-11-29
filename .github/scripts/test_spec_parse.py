"""Acceptance tests for issue #15, PR 1: the spec parser in both skills.

Run from the repo root: python3 -m pytest .github/scripts
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / ".github" / "scripts" / "fixtures" / "spec_demo.md"
DISCUSS_PARSER = ROOT / "skills" / "spec-discuss" / "scripts" / "spec_parse.py"
CODE_PARSER = ROOT / "skills" / "spec-to-code" / "scripts" / "spec_parse.py"

AC_1 = 'Given 2 and 3, when add runs, then it returns 5.'
AC_2 = 'Given -1 and 1, when add runs, then it returns 0.'
AC_3 = 'Given "Ada", when greet runs, then it returns "Hello, Ada".'

EXPECTED_PRS = [
    {
        "n": 1,
        "title": "add two numbers",
        "base": "main",
        "scope": ["src/calc.py"],
        "budget_lines": 50,
        "acs": [{"n": 1, "b": "B-1", "text": AC_1}, {"n": 2, "b": "B-1", "text": AC_2}],
    },
    {
        "n": 2,
        "title": "greet by name",
        "base": "pr:1",
        "scope": ["src/greet.py", "src/__init__.py"],
        "budget_lines": None,
        "acs": [{"n": 3, "b": "B-2", "text": AC_3}],
    },
]
NEVER_TOUCH = ["migrations/**", "docs/**"]


def contract_sha256(pr):
    """prs[k].sha256 as the Contract defines it."""
    block = {k: v for k, v in pr.items() if k not in ("base", "sha256")}
    block["never_touch"] = NEVER_TOUCH
    canonical = json.dumps(block, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def parse(ref, cwd=None, env=None):
    return subprocess.run(
        [sys.executable, str(CODE_PARSER), "parse", str(ref)],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
    )


def parse_text(tmp_path, text, name="spec.md"):
    path = tmp_path / name
    path.write_text(text)
    return parse(path)


def fake_gh(tmp_path, body_bytes):
    """A `gh` on PATH that prints the given issue body, whatever its args."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    body = tmp_path / "issue_body.txt"
    body.write_bytes(body_bytes)
    gh = bin_dir / "gh"
    gh.write_text(f"#!/bin/sh\ncat '{body}'\n")
    gh.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    return env


def test_spec_gate__ac_1_parse_prints_the_json_form():
    result = parse(FIXTURE)
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(result.stdout)
    assert data["id"] == "demo"
    assert data["never_touch"] == NEVER_TOUCH
    assert data["behaviors"] == ["B-1", "B-2"]
    assert len(data["prs"]) == 2
    for got, want in zip(data["prs"], EXPECTED_PRS):
        assert {k: v for k, v in got.items() if k != "sha256"} == want
        assert got["sha256"] == contract_sha256(want)


VALID = FIXTURE.read_text()

# (problem, mutation of the valid spec, line the error points at, words the error names)
PARSE_ERRORS = [
    ("missing id", lambda s: s.replace("id: demo\n", ""), 1, ["id"]),
    ("missing never touch", lambda s: s.replace("Never touch: migrations/**, docs/**\n", ""), 20, ["Never touch"]),
    ("ac without b", lambda s: s.replace("AC-2 (B-1) Given -1", "AC-2 Given -1"), 31, ["AC-2", "(B-n)"]),
    ("ac number repeats", lambda s: s.replace("AC-3 (B-2)", "AC-2 (B-2)"), 37, ["AC-2", "repeat"]),
    ("behavior without ac", lambda s: s.replace("AC-3 (B-2)", "AC-3 (B-1)"), 13, ["B-2"]),
    ("base points forward", lambda s: s.replace("Base: PR 1", "Base: PR 2"), 34, ["Base", "PR 2"]),
    (
        "ac outside a pr block",
        lambda s: s.replace("Never touch: migrations/**, docs/**\n", "Never touch: migrations/**, docs/**\nAC-7 (B-1) Given x, when y, then z.\n"),
        23,
        ["AC-7", "outside"],
    ),
]


@pytest.mark.parametrize("problem,mutate,line,words", PARSE_ERRORS, ids=[p[0] for p in PARSE_ERRORS])
def test_spec_gate__ac_2_parse_error_names_line_and_problem(tmp_path, problem, mutate, line, words):
    result = parse_text(tmp_path, mutate(VALID))
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    matching = [l for l in output.splitlines() if l.startswith(f"line {line}:")]
    assert matching, f"no 'line {line}:' error in:\n{output}"
    assert any(all(w in l for w in words) for l in matching), output


def shas(result):
    assert result.returncode == 0, result.stdout + result.stderr
    return [pr["sha256"] for pr in json.loads(result.stdout)["prs"]]


def test_spec_gate__ac_3_sha_survives_crlf_prose_and_base_but_not_ac_words(tmp_path):
    from_file = shas(parse(FIXTURE))

    env = fake_gh(tmp_path, VALID.replace("\n", "\r\n").encode("utf-8"))
    from_issue = shas(parse("github:example/repo#15", cwd=tmp_path, env=env))
    assert from_issue[0] == from_file[0]

    edited = VALID.replace("A tiny two-PR spec", "A small two-PR spec").replace("Base: PR 1", "Base: main")
    from_edit = shas(parse_text(tmp_path, edited, "edited.md"))
    assert from_edit[0] == from_file[0]
    assert from_edit[1] == from_file[1]

    reworded = VALID.replace("it returns 5.", "it yields 5.")
    from_reword = shas(parse_text(tmp_path, reworded, "reworded.md"))
    assert from_reword[0] != from_file[0]


def test_spec_gate__ac_4_both_parser_copies_are_byte_identical():
    assert DISCUSS_PARSER.is_file(), DISCUSS_PARSER
    assert CODE_PARSER.is_file(), CODE_PARSER
    assert DISCUSS_PARSER.read_bytes() == CODE_PARSER.read_bytes()


# Merge-decision follow-ups on #16: specs the parser must reject, not misread.


@pytest.mark.xfail(strict=True)
def test_spec_gate__ac_2_ac_written_as_a_bullet_is_an_error(tmp_path):
    result = parse_text(tmp_path, VALID.replace("AC-1 (B-1) Given 2", "- AC-1 (B-1) Given 2"))
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert any(l.startswith("line 30:") and "AC-1" in l for l in output.splitlines()), output


@pytest.mark.xfail(strict=True)
def test_spec_gate__ac_2_unreadable_encoding_is_a_line_0_error(tmp_path):
    path = tmp_path / "latin1.md"
    path.write_bytes(VALID.replace("Demo: add", "D\xe9mo: add").encode("latin-1"))
    result = parse(path)
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "Traceback" not in output
    assert output.startswith("line 0:"), output


@pytest.mark.xfail(strict=True)
def test_spec_gate__ac_1_utf8_bom_still_parses(tmp_path):
    path = tmp_path / "bom.md"
    path.write_bytes(b"\xef\xbb\xbf" + VALID.encode("utf-8"))
    result = parse(path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["id"] == "demo"

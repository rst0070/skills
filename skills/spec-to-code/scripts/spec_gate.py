#!/usr/bin/env python3
"""spec_gate.py: the code that judges each red and green step of spec-to-code.

Usage: python3 spec_gate.py <command> [args]

  parse       <spec_ref>                       print the parsed JSON, or line-numbered errors
  start       <spec_ref> <k>                   lint, check config, print the four red trailers
  check-red   <spec_ref> <red_sha>             verdict for the [red] commit
  check-green <spec_ref> <red_sha> [<head>]    verdict at head (default HEAD)
  open-pr     <spec_ref> <red_sha> --body <f>  check-green, push, open a draft PR with Evidence
  finish      [<spec_id>]                      end the run (all runs if no id), restore core.hooksPath

Exit codes: 0 PASS, 1 RETRYABLE, 2 TERMINAL, 3 ALREADY_SATISFIED. A non-zero
result prints one line per problem: what broke and what to do next.

<spec_ref> is a path from the repo root, or github:<owner>/<repo>#<n>. The
gate config lives at $(git rev-parse --git-common-dir)/spec-gate/<spec_id>/
config.json and is never committed. Standard library only: python3, git, gh.
start installs a temporary pre-push hook (core.hooksPath in .git/config), and
the run's end restores the original value: finish, a TERMINAL result, the last
open-pr, or a push once no local branch still holds the run's [red] commit.
"""

import collections
import contextlib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import spec_parse  # noqa: E402

PASS, RETRYABLE, TERMINAL, ALREADY_SATISFIED = 0, 1, 2, 3
NAMES = {PASS: "PASS", RETRYABLE: "RETRYABLE", TERMINAL: "TERMINAL", ALREADY_SATISFIED: "ALREADY_SATISFIED"}
TRAILERS = ("Spec", "Spec-PR", "Spec-SHA256", "Spec-Config-SHA256")
MAX_RETRYABLE = 3
CURRENT_SPEC_ID = None  # spec id of the command in flight, so a TERMINAL result can end its run
TRAILER_LINE = re.compile(rf"({'|'.join(map(re.escape, TRAILERS))}): (\S+)")
# One test result. status is passed, failed, errored or skipped, and only read_junit sets it.
# failed is the runner saying the test failed, which a crash in the test body is too, so a
# red also needs text (the failure, error or skip message) to match the suite's failure_pattern.
Case = collections.namedtuple("Case", "suite label name status text")
JUNIT_STATUS = {"skipped": "skipped", "error": "errored", "failure": "failed"}  # in precedence order
MISSING_CAUSES = "it was ignored, didn't build, or the run aborted (a panic stops a Go package)"


class Verdict(Exception):
    def __init__(self, code, problems, notes=()):
        self.code, self.problems, self.notes = code, list(problems), list(notes)
        super().__init__(NAMES[code])


def git(*args, check=True):
    result = subprocess.run(["git", *args], capture_output=True, text=True)
    if check and result.returncode:
        raise Verdict(TERMINAL, [f"git {' '.join(args)} failed: {result.stderr.strip()}"])
    return result.stdout.strip()


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def common_dir():
    return Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))


def gate_dir(spec_id):
    return common_dir() / "spec-gate" / spec_id


def glob_re(glob):
    if glob.endswith("/"):
        glob += "**"
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif glob[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(glob[i]), i + 1
    return re.compile(out + r"\Z")


def matches(path, globs):
    return any(glob_re(g).match(path) for g in globs)


def load_spec(ref, at=None):
    try:
        return spec_parse.parse(ref, at=at)
    except spec_parse.SpecError as e:
        raise Verdict(TERMINAL, [f"spec does not parse: {line}" for line in e.errors])


def pr_block(spec, k):
    for pr in spec["prs"]:
        if pr["n"] == k:
            return pr
    raise Verdict(TERMINAL, [f"spec {spec['id']} has no PR {k}: use a PR number from its PR plan"])


def load_config(spec_id, want_sha=None):
    path = gate_dir(spec_id) / "config.json"
    if not path.is_file():
        raise Verdict(TERMINAL, [f"no gate config at {path}: write it (suites, lint, protected) before start"])
    raw = path.read_bytes()
    if want_sha and sha256(raw) != want_sha:
        raise Verdict(TERMINAL, [
            f"config.json changed since red (Spec-Config-SHA256 {want_sha[:12]}..., now {sha256(raw)[:12]}...):"
            " put the config back as it was at red, or stop and report"])
    try:
        cfg = json.loads(raw)
    except ValueError as e:
        raise Verdict(TERMINAL, [f"{path} is not valid JSON ({e}): fix it before start"])
    problems = []
    suites = cfg.get("suites") if isinstance(cfg, dict) else None
    if not isinstance(suites, list) or not suites:
        problems.append("config.json: suites must be a non-empty list")
        suites = []
    for i, s in enumerate(suites):
        if not isinstance(s, dict) or not isinstance(s.get("name"), str):
            problems.append(f"config.json: suites[{i}] needs a name")
            continue
        if not isinstance(s.get("globs"), list) or not s["globs"]:
            problems.append(f"config.json: suite {s['name']} needs a non-empty globs list")
        if not isinstance(s.get("run"), str) or "{junit}" not in s["run"]:
            problems.append(f"config.json: suite {s['name']} run must contain {{junit}}")
        problems += pattern_problems(s["name"], s.get("failure_pattern"))
    if isinstance(cfg, dict) and not (cfg.get("lint") is None or isinstance(cfg.get("lint"), str)):
        problems.append("config.json: lint must be a command or null")
    if isinstance(cfg, dict) and not isinstance(cfg.get("protected", []), list):
        problems.append("config.json: protected must be a list of globs")
    if problems:
        raise Verdict(TERMINAL, problems)
    cfg.setdefault("protected", [])
    cfg.setdefault("lint", None)
    return cfg, sha256(raw)


def pattern_problems(suite, pattern):
    if not isinstance(pattern, str) or not pattern:
        return [f"config.json: suite {suite} needs failure_pattern: add text the runner prints for a failed"
                " assertion (its error type or message), never a word from test code"]
    try:
        matches_empty = re.search(pattern, "") is not None
    except re.error as e:
        return [f"config.json: suite {suite} failure_pattern is not a valid regex: {e}"]
    if matches_empty:
        return [f"config.json: suite {suite} failure_pattern {pattern!r} matches anything: make it match"
                " only the runner's assertion text"]
    return []


def write_cache(spec):
    """Output-only cache for people and later tools. No verdict reads it."""
    with contextlib.suppress(OSError, Verdict):
        d = gate_dir(spec["id"])
        d.mkdir(parents=True, exist_ok=True)
        (d / "latest.json").write_text(json.dumps(spec, indent=2, ensure_ascii=False))
        for pr in spec["prs"]:
            block = spec_parse.contract_block(pr, spec["never_touch"])
            (d / f"{pr['sha256']}.json").write_text(json.dumps(block, indent=2, ensure_ascii=False))


def is_red(sha):
    """The one rule for a red commit: [red] in its subject."""
    return "[red]" in git("log", "-1", "--format=%s", sha)


def trailers(sha):
    found = {}
    for line in git("log", "-1", "--format=%B", sha).splitlines():
        m = TRAILER_LINE.fullmatch(line.strip())
        if m:
            found[m[1]] = m[2]
    return found


class Context:
    """What both checks trust: the red commit, its base, the spec at the base, the pinned config."""

    def __init__(self, ref, red):
        self.ref = ref
        self.red = git("rev-parse", "--verify", f"{red}^{{commit}}")
        red_trailers = trailers(self.red)
        problems = []
        if not is_red(self.red):
            problems.append(f"commit {self.red[:10]} has no [red] in its subject: pass the [red] commit's sha")
        missing = [name for name in TRAILERS if name not in red_trailers]
        if missing:
            problems.append(f"red commit lacks trailers {', '.join(missing)}: commit red with the lines start printed")
        elif red_trailers["Spec"] != ref:
            problems.append(f"red trailer Spec is {red_trailers['Spec']}, not {ref}: pass the same spec_ref as at start")
        elif not red_trailers["Spec-PR"].isdigit():
            problems.append(f"red trailer Spec-PR is {red_trailers['Spec-PR']!r}, not a number")
        parents = git("rev-list", "--parents", "-n", "1", self.red).split()[1:]
        if not parents:
            problems.append("red commit has no parent: branch from the PR's base first")
        if problems:
            raise Verdict(TERMINAL, problems)
        self.base = git("rev-parse", f"{self.red}^")
        self.spec = load_spec(ref, at=self.base)
        set_current(self.spec["id"])
        write_cache(self.spec)
        self.k = int(red_trailers["Spec-PR"])
        self.pr = pr_block(self.spec, self.k)
        if self.pr["sha256"] != red_trailers["Spec-SHA256"]:
            raise Verdict(TERMINAL, [
                f"spec PR {self.k} changed since red (Spec-SHA256 {red_trailers['Spec-SHA256'][:12]}..., now"
                f" {self.pr['sha256'][:12]}...): its title, scope, budget, ACs or Never touch moved."
                " Stop and report; the spec must not change under a red commit"])
        self.cfg, _ = load_config(self.spec["id"], red_trailers["Spec-Config-SHA256"])
        self.suite_globs = [g for s in self.cfg["suites"] for g in s["globs"]]
        self.forbidden = list(self.spec["never_touch"]) + list(self.cfg["protected"])
        if not spec_parse.GITHUB.fullmatch(ref):
            self.forbidden.append(ref)
        self.tokens = {f"{self.spec['id']}__ac_{ac['n']}": ac["n"] for ac in self.pr["acs"]}
        self.token_re = re.compile(r"(?<![a-z0-9])" + re.escape(self.spec["id"]) + r"__ac_\d+(?!\d)")

    def base_branch(self):
        """Where PR k's draft PR goes: main, or the branch open-pr recorded for PR j."""
        if not self.pr["base"].startswith("pr:"):
            return self.pr["base"]
        j = self.pr["base"][3:]
        recorded = gate_dir(self.spec["id"]) / f"pr-{j}.branch"
        if not recorded.is_file():
            raise Verdict(TERMINAL, [f"PR {self.k} is based on PR {j}, which open-pr has not opened here:"
                                     f" open PR {j} first"])
        return recorded.read_text().strip()

    def is_last_pr(self):
        return self.k == max(p["n"] for p in self.spec["prs"])


def changed_files(a, b):
    return [f for f in git("diff", "--name-only", "--no-renames", a, b).splitlines() if f]


def path_problems(ctx, files):
    # Both checks allow Scope plus suite globs: the test files added at red sit under the
    # suite globs, and check-green's frozen-test check already stops any edit to them.
    problems = []
    for f in files:
        if matches(f, ctx.forbidden):
            problems.append(f"{f} is Never touch, protected or the spec itself: revert it, or stop and report")
        elif not matches(f, ctx.pr["scope"] + ctx.suite_globs):
            problems.append(f"{f} is outside PR {ctx.k} Scope {ctx.pr['scope']}: revert it, or stop and report")
    return problems


def clean_env():
    env = dict(os.environ)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"):
        env.pop(key, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # leave no __pycache__ behind in the user's tree
    return env


@contextlib.contextmanager
def checkout(sha):
    """Run at sha: in place when HEAD is sha and the tracked tree is clean, else in a temporary worktree."""
    top = git("rev-parse", "--show-toplevel")
    if git("rev-parse", "HEAD") == sha and not git("status", "--porcelain", "--untracked-files=no"):
        yield top
        return
    tmp = tempfile.mkdtemp(prefix="spec-gate-")
    git("worktree", "add", "--detach", "-f", tmp, sha)
    try:
        yield tmp
    finally:
        git("worktree", "remove", "--force", tmp, check=False)


def read_junit(path, suite):
    """[Case] from a JUnit XML file, or None if it is missing or unreadable.

    The only function that knows JUnit. A testcase with no <failure>, <error> or <skipped>
    passed. With more than one (node:test writes <skipped type="todo"> and <failure> for a
    todo test), skipped wins over errored, and errored over failed. Rerun children such as
    <flakyFailure> and <rerunFailure> are ignored."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    cases = []
    for tc in root.iter("testcase"):
        status, text = "passed", ""
        for tag, normalized in JUNIT_STATUS.items():
            child = tc.find(tag)
            if child is not None:
                status, text = normalized, f"{child.get('message') or ''}\n{child.text or ''}"
                break
        name = tc.get("name", "")
        label = f"{tc.get('classname')}::{name}" if tc.get("classname") else name
        cases.append(Case(suite, label, name, status, text))
    return cases


def run_shell(cmd, cwd, keep=5):
    """(exit code, last `keep` lines of output) of a configured shell command."""
    done = subprocess.run(cmd, shell=True, cwd=cwd, env=clean_env(), capture_output=True, text=True)
    return done.returncode, "\n".join((done.stdout + done.stderr).strip().splitlines()[-keep:])


def run_suites(suites, cwd):
    """{suite name: (exit code, cases or None, output tail)}"""
    results = {}
    with tempfile.TemporaryDirectory(prefix="spec-gate-junit-") as tmp:
        for i, suite in enumerate(suites):
            junit = os.path.join(tmp, f"{i}.xml")
            cmd = suite["run"].replace("{junit}", shlex.quote(junit))
            code, tail = run_shell(cmd, cwd)
            results[suite["name"]] = (code, read_junit(junit, suite["name"]), tail)
    return results


def cases_by_token(ctx, results):
    """{AC token: [Case whose name contains it]} over every suite's JUnit cases."""
    found = {}
    for _, cases, _ in results.values():
        for case in cases or []:
            for tok in set(ctx.token_re.findall(case.name)):
                found.setdefault(tok, []).append(case)
    return found


def first_line(text):
    return next((l.strip() for l in text.splitlines() if l.strip()), "")[:160]


def base_tokens(ctx):
    specs = [f":(glob){g}" for g in ctx.suite_globs]
    grep = subprocess.run(
        ["git", "grep", "-h", "-o", "-E", "[a-z0-9_]*" + ctx.spec["id"] + "__ac_[0-9]+", ctx.base, "--", *specs],
        capture_output=True, text=True)
    if grep.returncode > 1:  # 1 means no match; more is a real failure
        raise Verdict(TERMINAL, [f"git grep for existing tokens at red^ failed: {first_line(grep.stderr)}."
                                 " Check the suite globs in config.json, or stop and report"])
    return set(ctx.token_re.findall(grep.stdout))


def red_problem(case, pattern, n):
    """(code, message) for AC-n's test at red, or None when it fails for the asserted reason."""
    why = first_line(case.text)
    if case.status == "passed":
        return ALREADY_SATISFIED, (f"{case.label} passes at red: AC-{n} may already hold, or the test has an"
                                   " expected-fail marker (test.fails, test.failing, should_panic): remove it."
                                   " Otherwise change no source; report it")
    if case.status == "skipped":
        return TERMINAL, (f"{case.label} was not run at red (a skip or todo marker, or a hook failed): {why}."
                          " Remove the marker or fix the hook")
    if case.status == "errored":
        return TERMINAL, (f"{case.label} errors outside the test body (setup, fixture or teardown): {why}."
                          " Make it fail on an assertion, and nothing else")
    if not re.search(pattern, case.text):
        return TERMINAL, (f"{case.label} fails, but not for the asserted reason (no match for failure_pattern"
                          f" {pattern!r}): {why}. Make it fail on the asserted behavior")
    return None


def check_red(ref, red):
    ctx = Context(ref, red)
    changed = changed_files(ctx.base, ctx.red)
    problems, notes, already = path_problems(ctx, changed), [], []
    touched = [s for s in ctx.cfg["suites"] if any(matches(f, s["globs"]) for f in changed)]
    with checkout(ctx.red) as cwd:
        results = run_suites(touched, cwd)
    for name, (code, cases, tail) in results.items():
        if cases is None:
            problems.append(f"suite {name} wrote no JUnit XML at red (exit {code}): make its run write {{junit}}. {first_line(tail)}")
    found = cases_by_token(ctx, results)
    new = set(found) - base_tokens(ctx)
    for tok in sorted(set(ctx.tokens) - new):
        problems.append(f"no new test named *{tok}* in the report for AC-{ctx.tokens[tok]}: add one in the red"
                        f" commit, or {MISSING_CAUSES}")
    for tok in sorted(new - set(ctx.tokens)):
        problems.append(f"new test token {tok} is not an AC of PR {ctx.k}: remove or rename that test")
    patterns = {s["name"]: s["failure_pattern"] for s in ctx.cfg["suites"]}
    for tok in sorted(set(ctx.tokens) & new):
        for case in found[tok]:
            verdict = red_problem(case, patterns[case.suite], ctx.tokens[tok])
            if verdict:
                (already if verdict[0] == ALREADY_SATISFIED else problems).append(verdict[1])
    for f in changed:
        if not matches(f, ctx.suite_globs):
            notes.append(f"note: red changes source {f} (a stub is allowed, the reviewer will see it)")
    if problems:
        raise Verdict(TERMINAL, problems, notes)
    if already:
        raise Verdict(ALREADY_SATISFIED, already, notes)
    return [f"red {ctx.red[:10]}: {len(ctx.tokens)} expected tests fail for the right reason"] + notes


def attempts_file(ctx):
    """Retry counter per red commit, so a restarted PR (a new red) starts at zero."""
    return gate_dir(ctx.spec["id"]) / f"pr-{ctx.k}-{ctx.red[:12]}.attempts"


def set_current(spec_id):
    global CURRENT_SPEC_ID
    CURRENT_SPEC_ID = spec_id


def check_green(ref, red, head="HEAD", count=True):
    return green_verdict(Context(ref, red), head, count)


def green_verdict(ctx, head, count=True):
    """check-green at head. count=False (the hook) leaves the retry counter alone."""
    head = git("rev-parse", "--verify", f"{head}^{{commit}}")
    terminal = []
    is_ancestor = subprocess.run(["git", "merge-base", "--is-ancestor", ctx.red, head]).returncode == 0
    if head == ctx.red or not is_ancestor:
        terminal.append(f"head {head[:10]} must contain red {ctx.red[:10]} and at least one commit after it")
    else:
        for c in git("rev-list", f"{ctx.red}..{head}").splitlines():
            if is_red(c):
                terminal.append(f"commit {c[:10]} after red is another [red] commit: a PR has exactly one")
    for f in changed_files(ctx.red, head):
        if matches(f, ctx.suite_globs):
            terminal.append(f"{f} changed after red: tests are frozen since red. Stop and report")
    terminal += path_problems(ctx, changed_files(ctx.base, head))
    if terminal:
        raise Verdict(TERMINAL, terminal)
    retry, total = [], 0
    for line in git("diff", "--numstat", "--no-renames", ctx.base, head).splitlines():
        added, deleted, path = line.split("\t", 2)
        if not matches(path, ctx.suite_globs) and added != "-":
            total += int(added) + int(deleted)
    budget = ctx.pr["budget_lines"]
    if budget is not None and total > budget:
        retry.append(f"{total} lines changed outside tests, over the {budget}-line budget: shrink the change")
    with checkout(head) as cwd:
        results = run_suites(ctx.cfg["suites"], cwd)
        lint = run_shell(ctx.cfg["lint"], cwd, keep=3) if ctx.cfg["lint"] else None
    for name, (code, cases, tail) in results.items():
        if cases is None:
            retry.append(f"suite {name} wrote no JUnit XML (exit {code}): fix the code so the suite runs"
                         f" and writes {{junit}}. {first_line(tail)}")
        elif code:
            retry.append(f"suite {name} exited {code}: make the whole suite pass. {(tail.splitlines() or [''])[-1][:160]}")
    found = cases_by_token(ctx, results)
    for tok, n in sorted(ctx.tokens.items()):
        if tok not in found:
            retry.append(f"no test named *{tok}* in the report at head, so AC-{n} is unchecked: {MISSING_CAUSES}."
                         " Fix the code so the suite runs it")
        for case in found.get(tok, []):
            if case.status != "passed":
                retry.append(f"{case.label} is {case.status} at head: {first_line(case.text)}."
                             " Fix the code, not the test")
    if lint and lint[0]:
        retry.append(f"lint `{ctx.cfg['lint']}` exited {lint[0]}: fix the code until lint exits 0."
                     f" {first_line(lint[1])}")
    if retry and not count:
        raise Verdict(RETRYABLE, retry)
    if retry:
        path = attempts_file(ctx)
        path.parent.mkdir(parents=True, exist_ok=True)
        n = int(path.read_text() or 0) + 1 if path.is_file() else 1
        path.write_text(str(n))
        if n >= MAX_RETRYABLE:
            raise Verdict(TERMINAL, retry + [f"RETRYABLE result {n} on PR {ctx.k}: stop and write a handoff"])
        raise Verdict(RETRYABLE, retry + [f"attempt {n} of {MAX_RETRYABLE - 1}: fix it in a new commit, tests untouched"])
    return [f"green {head[:10]} on red {ctx.red[:10]}: {len(ctx.tokens)} expected tests pass,"
            f" suites and lint exit 0, {total} lines changed outside tests (budget {budget})"]


def start(ref, k):
    spec = load_spec(ref, at=None if spec_parse.GITHUB.fullmatch(ref) else "HEAD")
    set_current(spec["id"])
    write_cache(spec)
    pr = pr_block(spec, int(k))
    _, cfg_sha = load_config(spec["id"])
    notes = install_hook(spec["id"], ref)
    return [f"Spec: {ref}", f"Spec-PR: {pr['n']}", f"Spec-SHA256: {pr['sha256']}",
            f"Spec-Config-SHA256: {cfg_sha}"] + notes


def hooks_path(scope="--local"):
    args = ["git", "config", *([scope] if scope else []), "--get", "core.hooksPath"]
    result = subprocess.run(args, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def saved_path():
    return common_dir() / "spec-gate" / "saved.json"


def read_saved():
    """{"hooksPath": local value before start, "effective": any-scope value before start,
    "gate_hooks": the gate's hooks dir, "runs": {spec_id: spec_ref}}, or None."""
    try:
        return json.loads(saved_path().read_text())
    except (OSError, ValueError):
        return None


def write_saved(saved):
    saved_path().write_text(json.dumps(saved, indent=2))


def install_hook(spec_id, ref):
    """On a run's first call: save core.hooksPath, copy the hook, point core.hooksPath at it."""
    hooks = common_dir() / "spec-gate" / "hooks"
    saved, current = read_saved(), hooks_path()
    if not saved or current != saved.get("gate_hooks"):
        saved = {"hooksPath": current, "effective": hooks_path(None), "gate_hooks": str(hooks), "runs": {}}
    saved["runs"][spec_id] = ref
    hooks.mkdir(parents=True, exist_ok=True)
    here = Path(__file__).resolve()
    text = (here.parent / "pre-push").read_text()
    text = text.replace("@PYTHON@", shlex.quote(sys.executable)).replace("@GATE@", shlex.quote(str(here)))
    (hooks / "pre-push").write_text(text)
    (hooks / "pre-push").chmod(0o755)
    write_saved(saved)
    if current != str(hooks):
        git("config", "--local", "core.hooksPath", str(hooks))
        return [f"note: pre-push hook installed; core.hooksPath was {current or 'unset'}"
                " and is restored when the run ends"]
    return []


def restore(spec_id=None):
    """End one run (or all). When none is left, put core.hooksPath back as it was before start."""
    saved = read_saved()
    if not saved:
        return []
    if spec_id is None:
        saved["runs"] = {}
    else:
        saved["runs"].pop(spec_id, None)
    if saved["runs"]:
        write_saved(saved)
        return [f"note: runs still active ({', '.join(saved['runs'])}), so core.hooksPath stays on the gate hook"]
    current, notes = hooks_path(), []
    if current != saved["gate_hooks"]:
        notes.append(f"note: core.hooksPath is {current or 'unset'}, not the gate hook: someone changed it"
                     " during the run, so it is left as is")
    elif saved["hooksPath"] is None:
        git("config", "--local", "--unset", "core.hooksPath")
    else:
        git("config", "--local", "core.hooksPath", saved["hooksPath"])
    hook_file = Path(saved["gate_hooks"]) / "pre-push"
    with contextlib.suppress(OSError):
        hook_file.unlink()
        hook_file.parent.rmdir()
    with contextlib.suppress(OSError):
        saved_path().unlink()
    if current == saved["gate_hooks"]:
        notes.append(f"note: core.hooksPath restored to {saved['hooksPath'] or 'unset'}")
    return notes


def finish(spec_id=None):
    return restore(spec_id) or ["note: no active spec-gate run"]


def is_null_sha(sha):
    return set(sha) == {"0"}


def run_red(sha, runs):
    """(spec_id, spec_ref, red) for the nearest [red] commit of a recorded run on sha's
    first-parent line. Merge commits are walked past, so a merged-in base still gets checked."""
    log = git("log", "--first-parent", "-n", "500", "--format=%H%x1f%P%x1f%s%x1e", sha)
    for entry in log.split("\x1e"):
        fields = entry.strip().split("\x1f")
        if len(fields) < 3 or len(fields[1].split()) > 1 or "[red]" not in fields[2]:
            continue
        ref = trailers(fields[0]).get("Spec")
        for spec_id, run_ref in runs.items():
            if ref == run_ref:
                return spec_id, ref, fields[0]
    return None


def live_runs(runs):
    """Runs whose [red] commit some local branch still holds. The others were abandoned."""
    live = set()
    for branch in git("for-each-ref", "--format=%(objectname)", "refs/heads").splitlines():
        found = run_red(branch, runs)
        if found:
            live.add(found[0])
    return live


def original_hook(saved, args, stdin):
    configured = (saved.get("hooksPath") or saved.get("effective")) if saved else None
    folder = Path(configured).expanduser() if configured else common_dir() / "hooks"
    hook_file = folder / "pre-push"
    if not (hook_file.is_file() and os.access(hook_file, os.X_OK)):
        return 0
    return subprocess.run([str(hook_file), *args], input=stdin, text=True).returncode


def hook(*args):
    """The pre-push hook body: original hook first, then check-green on each active run's ref."""
    stdin = sys.stdin.read()
    saved = read_saved()
    code = original_hook(saved, args, stdin)
    if code:
        raise Verdict(RETRYABLE, [f"the original pre-push hook exited {code}: push refused."
                                  " Fix what that hook reports, then push again"])
    if not saved:
        return ["note: gate hook without saved state: run git config --local --unset core.hooksPath"]
    checks = []
    for line in stdin.splitlines():
        parts = line.split()
        if len(parts) == 4 and not is_null_sha(parts[1]):
            found = run_red(parts[1], saved["runs"])
            if found:
                checks.append((parts[0], parts[1], *found))
    if not checks:
        live, notes = live_runs(saved["runs"]), []
        for spec_id in [r for r in saved["runs"] if r not in live]:
            notes += restore(spec_id)
        return notes
    lines, worst, problems, notes = [], PASS, [], []
    for local_ref, sha, spec_id, ref, red in checks:
        try:
            lines += check_green(ref, red, sha, count=False)
        except Verdict as v:
            worst = max(worst, v.code)
            problems += [f"{local_ref}: {p}" for p in v.problems]
            if v.code == TERMINAL:
                notes += restore(spec_id)
    set_current(None)
    if problems:
        raise Verdict(worst, problems + ["push refused by the spec gate: fix it, then push through open-pr"], notes)
    return lines


def open_pr(ref, red, flag, body_file):
    if flag != "--body":
        raise Verdict(TERMINAL, ["usage: open-pr <spec_ref> <red_sha> --body <file>"])
    try:
        body = Path(body_file).read_text().rstrip()
    except OSError as e:
        raise Verdict(TERMINAL, [f"cannot read --body {body_file} ({e.strerror}): write the PR body file first"])
    ctx = Context(ref, red)
    head = git("rev-parse", "HEAD")
    gate_lines = green_verdict(ctx, head)
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    if branch == "HEAD":
        raise Verdict(TERMINAL, ["HEAD is detached: switch to the PR branch before open-pr"])
    base = ctx.base_branch()
    remote = git("config", f"branch.{branch}.remote", check=False) or "origin"
    pushed = subprocess.run(["git", "push", "-u", remote, f"HEAD:refs/heads/{branch}"], capture_output=True, text=True)
    if pushed.returncode:
        rejected = "; ".join(l[2:] for l in pushed.stderr.splitlines() if l.startswith("- "))
        raise Verdict(RETRYABLE, [f"git push to {remote} failed: {rejected or first_line(pushed.stderr)}."
                                  " Fix what it reports (remote, credentials, the hook's output), then rerun open-pr"])
    evidence = "\n".join([
        "<details><summary>Evidence (written by spec_gate.py, not by the model)</summary>", "",
        f"- spec: `{ref}`, PR {ctx.k}, Spec-SHA256 `{ctx.pr['sha256']}`",
        f"- red: `{ctx.red}`",
        f"- head: `{head}`",
        f"- gate: `spec_gate.py check-green {ref} {ctx.red[:10]}` at head", "",
        "```", "PASS", *gate_lines, "```", "</details>"])
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(f"{body}\n\n{evidence}\n")
    try:
        created = subprocess.run(["gh", "pr", "create", "--draft", "--base", base, "--head", branch,
                                  "--title", ctx.pr["title"], "--body-file", f.name], capture_output=True, text=True)
    finally:
        os.unlink(f.name)
    if created.returncode:
        raise Verdict(RETRYABLE, [f"gh pr create failed: {first_line(created.stderr)}. The branch is pushed:"
                                  " fix gh (auth, an existing PR), then rerun open-pr"])
    (gate_dir(ctx.spec["id"]) / f"pr-{ctx.k}.branch").write_text(branch)
    lines = [created.stdout.strip(), f"draft PR for PR {ctx.k} opened against {base}"]
    if ctx.is_last_pr():
        lines += restore(ctx.spec["id"])
    return lines


def parse(ref):
    spec = load_spec(ref)
    write_cache(spec)
    print(json.dumps(spec, indent=2, ensure_ascii=False))
    return []


def call(fn, args):
    """Run a command. Any crash is TERMINAL, never Python's exit 1, which reads as RETRYABLE."""
    try:
        return fn(*args)
    except Verdict:
        raise
    except Exception as e:
        raise Verdict(TERMINAL, [f"the gate crashed ({type(e).__name__}: {first_line(str(e))}): stop and report it"])


COMMANDS = {"parse": (parse, 1, 1), "start": (start, 2, 2), "check-red": (check_red, 2, 2),
            "check-green": (check_green, 2, 3), "open-pr": (open_pr, 4, 4), "finish": (finish, 0, 1),
            "hook": (hook, 0, 2)}


def main(argv):
    if len(argv) < 2 or argv[1] not in COMMANDS:
        print(__doc__, file=sys.stderr)
        return TERMINAL
    fn, lo, hi = COMMANDS[argv[1]]
    args = argv[2:]
    if not lo <= len(args) <= hi:
        print(__doc__, file=sys.stderr)
        return TERMINAL
    if argv[1] != "parse":
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        if top.returncode:
            print("TERMINAL\n- not inside a git work tree: run the gate from the repo", file=sys.stderr)
            return TERMINAL
        os.chdir(top.stdout.strip())
    try:
        lines = call(fn, args)
    except Verdict as v:
        if v.code == TERMINAL and CURRENT_SPEC_ID:
            with contextlib.suppress(Verdict, OSError):
                v.notes += restore(CURRENT_SPEC_ID)
        out = sys.stderr if argv[1] == "hook" else sys.stdout
        print(NAMES[v.code], file=out)
        for line in v.problems:
            print(f"- {line}", file=out)
        for line in v.notes:
            print(line, file=out)
        return v.code
    if argv[1] in ("check-red", "check-green"):
        print("PASS")
    for line in lines:
        print(line)
    return PASS


if __name__ == "__main__":
    sys.exit(main(sys.argv))

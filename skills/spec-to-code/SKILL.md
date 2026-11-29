---
name: spec-to-code
description: Only when the user explicitly asks. Implement a ready task spec test-first in one session and open one draft PR per slice of its PR plan. A small gate script judges every red and green step, writes the PR's evidence and opens the PR, so no verdict rests on the model's own report. The user says where the spec is (a repo file or a GitHub issue). Use when the user says "implement the spec", "spec to code", "build this from the spec", or hands over a spec and asks for a PR.
disable-model-invocation: true
---

You produce, the gate judges. You write the gate config, the tests, the code, the commits, and the PR body's Shape and AC map. `scripts/spec_gate.py`, in this skill's folder, decides whether each step passed, writes the Evidence block and opens the PR. Run it as `python3 <this skill's folder>/scripts/spec_gate.py <command>`. It needs only `python3`, `git` and `gh`.

No review step. The spec is the only input. If the spec can't answer a question, stop and hand the question back.

**A step passed only when the gate printed PASS for it.** Never report a step as done on your own reading of the output.

## Gate results

| Exit | Result | What you do |
|---|---|---|
| 0 | PASS | continue |
| 1 | RETRYABLE | from check-green or the hook: fix it in a new commit, tests untouched, then rerun. The gate counts: the 3rd failing check-green on a red commit comes back TERMINAL. From open-pr's push or `gh` step: fix the environment (remote, auth, an existing PR) and rerun open-pr, with no commit |
| 2 | TERMINAL | stop and write the handoff |
| 3 | ALREADY_SATISFIED | stop, change no source, report the test that already passes |

Every non-zero result prints one line per problem, saying what broke and what to do next. Do what it says. Don't work around it.

## 0. Spec, repo, config

**Spec ref.** Either a repo path from the repo root (`docs/specs/x.md`) or `github:<owner>/<repo>#<n>` for an issue. A spec file must already be on the base branch before PR 1's red commit, because the gate reads it at `red^`.

1. Run `spec_gate.py parse <ref>`. On errors, the spec is not ready. Stop and list them, because `spec-discuss` (in Claude Code: `wonbin:spec-discuss`) fixes specs. Also stop if an open `[NEEDS CLARIFICATION]` remains.
2. Find these in the repo's own files (AGENTS.md, CLAUDE.md, CONTRIBUTING, Makefile, package.json, pyproject, CI config): test command and test globs, lint command, base branch and branch naming, commit convention.
3. Write the gate config to `$(git rev-parse --git-common-dir)/spec-gate/<spec_id>/config.json`. Never commit it.

   ```json
   { "suites": [ { "name": "unit", "globs": ["tests/**"],
                   "run": "pytest -q --junitxml={junit}",
                   "failure_pattern": "AssertionError" } ],
     "lint": "ruff check .",
     "protected": ["pyproject.toml", "**/conftest.py"] }
   ```

   - One suite per test runner. `run` must write JUnit XML to `{junit}`. Take `run` and `failure_pattern` from the runner table below.
   - `globs` are where that runner's tests live. Everything under them is frozen after red.
   - `failure_pattern` (required) is a regex that an AC test's failure text must match at red. Match text the runner prints for a failed assertion (its error type or assertion message), never a word that appears in test code: pytest and others quote the test's source in the failure text, so `assert` also matches a crash. A crash in the test body is a JUnit `<failure>` in every runner, so the pattern is what tells it apart.
   - `lint` is a command or `null`. `protected` lists runner config files a PR must not edit. List every file that can change how tests run (`conftest.py`, runner configs, setup files), because one inside Scope but outside the suite globs could otherwise change after red.

   | Runner | `run` | `failure_pattern` | Where the token goes | Note |
   |---|---|---|---|---|
   | pytest | `pytest -q --junitxml={junit}` | `AssertionError` | function name | a CamelCase class name never matches the token |
   | vitest | `vitest run --reporter=junit --outputFile={junit}` | `AssertionError` | test title | `name` is `describe > title`. A failing `beforeAll` shows as skipped |
   | jest | `JEST_JUNIT_OUTPUT_FILE={junit} jest --ci --reporters=jest-junit` | `expect\(received\)` | test title | `jest-junit` must already be on the base branch, or stop here. A file that fails to load is left out of the report |
   | node:test | `node --test --test-reporter=junit --test-reporter-destination={junit}` | `AssertionError\|ERR_ASSERTION` | test name | the `describe` name is in no field. Checked on Node 22.16 only |
   | Go | `go run gotest.tools/gotestsum@<v> --junitfile {junit} ./...` | `\bwant\b` (by the convention below) | `Test_<id>__ac_1` or `t.Run("<id>__ac_1", …)` | a stub must make the package compile, or only a synthetic `TestMain` is reported |
   | Rust | the nextest recipe below | `assertion .*failed\|assertion failed` | test fn name, in `tests/` | `#[ignore]` is left out of the report. Inline `mod tests` can't be frozen. If the repo has `.config/nextest.toml`, list it as protected |
   | Maestro | `maestro test --format junit --output {junit} <flows>` | `Assertion is false` | the flow's `name:` | one AC per flow. A missing app is `<failure>Unknown error`, which the pattern rejects. No device gives no report at all |

   Rust `run`, which writes the report straight to `{junit}` so a build failure leaves no report instead of the previous run's (`--no-fail-fast` keeps the first failure from hiding the other ACs):

   ```sh
   printf '[profile.sg.junit]\npath = "%s"\n' {junit} > {junit}.toml && cargo nextest run --no-fail-fast --profile sg --tool-config-file spec-gate:{junit}.toml
   ```

   The example config above is pytest. For another runner, change `run`, `failure_pattern`, `globs`, `lint` and `protected` together.
4. Show the user the facts and the config in one message, then continue. After a red commit carries the config's hash, the config can't change for that PR.

## 1. Per PR k in the spec's PR plan

Open the PRs the plan lists, in its order. Never split, merge or reorder them.

1. **Branch** from PR k's `Base:`, which is `main` or PR j's branch. Never work on the base branch.
2. **Start.** Run `spec_gate.py start <ref> <k>`. It prints four trailer lines (`Spec`, `Spec-PR`, `Spec-SHA256`, `Spec-Config-SHA256`). The first call also installs a temporary git pre-push hook.
3. **Red.** Write one test per AC of PR k, with `<spec_id>__ac_<n>` in its name (`test_refund_once__ac_3_second_refund_is_rejected`). Assert observable behavior through the public interface, and take expected values from the spec. Put the token in the test's own name or title, not in a `describe`, class or file name. The tests really fail:
   - No expected-fail or skip markers: `pytest.mark.xfail`, `pytest.mark.skip`, vitest `test.fails`, jest `test.failing`, node:test `todo`, Rust `#[should_panic]` and `#[ignore]`. They report passed or skipped, or leave the test out, never a real red.
   - You may add source stubs inside Scope, so a test fails on its assertion and not on an import or a crash. Go stubs return zero values, not `nil`: a nil panic aborts the package and hides the ACs after it.
   - Go: every AC failure message says `want`, like `t.Errorf("Add(2, 3) = %v, want %v", got, 5)`, so `\bwant\b` matches it. gotestsum puts the test's whole output in the failure text, `=== RUN` line included, so no test or subtest name contains `want`, and AC tests have no `t.Log` or `t.Logf`.
   - Rust: no custom message in AC asserts. `assert!(c, "msg")` prints only `msg`, which hides the runner's own text from the pattern.

   Commit in the repo's convention with `[red]` in the subject (default `test(<scope>): <behavior> [red]`), with the four trailer lines exactly as printed as the message's last paragraph.
4. **check-red.** Run `spec_gate.py check-red <ref> <red_sha>`. It must print PASS. From here on the tests are frozen: if one looks wrong, stop and report it.
5. **Green.** Write the minimal implementation, inside Scope and Budget. Commit in the repo's convention with `[green]` in the subject (default `<feat|fix>(<scope>): <behavior> [green]`). Never amend, rebase or squash the red commit.
6. **check-green.** Run `spec_gate.py check-green <ref> <red_sha>`. It must print PASS.
7. **PR body.** Write Intent, Shape of the change, AC map and Needs a human to a file (format below). Leave out Evidence, because the gate appends it.
8. **open-pr.** Run `spec_gate.py open-pr <ref> <red_sha> --body <file>`. It reruns check-green, pushes through the hook, and opens the draft PR against PR k's base. Print the URL it prints, then go to the next PR.

After the last PR's `open-pr`, or any TERMINAL result, the gate restores `core.hooksPath` itself. If you stop for any other reason, run `spec_gate.py finish <spec_id>`.

## PR body

**Shape of the change.** A reviewer should see what got built before reading any code. Draw it from the actual diff, not from the spec. If the two disagree, show that. Pick the one or two views that make the change clear:

- a `diff` of pseudocode or a call tree, when behavior changed
- a `mermaid` flowchart or sequence diagram, when control flow branches or crosses components
- a `diff` of the file tree, when files were added, moved, or removed

Tag each AC where it lives in the visual (`# AC-1` in a diff, `|"yes, AC-1"|` on a Mermaid edge). Never paste a raw `git diff`. Keep Mermaid plain so it parses: no `;` in a label, wrap any label containing `( ) [ ] { } < > # :` in double quotes, never name a node `end`.

````markdown
## Intent
<spec intent, one or two sentences>

## Shape of the change
<one or two diff or mermaid blocks, each AC tagged>

## AC map
| AC | Where in the shape | Test | Status |
|----|--------------------|------|--------|
| AC-1 | cache-hit branch | tests/test_x.py::test_refund_once__ac_1_... | pass |

## Needs a human
- **Not verified:** <what no test or run covered; "None" is a claim, blank is not allowed>
- **Decided without the author:** <judgement calls where the spec was silent; "None" if none>
- **Stubs in red:** <source files the red commit touched, which check-red listed as notes; "None" if none>
````

## Stop and hand off

Stop when the spec doesn't parse, any gate command returns TERMINAL or ALREADY_SATISFIED, a test looks wrong after red, or the spec can't answer a question. The handoff names the PR and step, pastes the gate's lines verbatim, says what you tried, and says what needs a human.

## Never

- edit a test after red, or amend, rebase or squash the red commit
- edit `config.json` after red
- say a step passed without the gate's PASS
- run `git push`, `gh pr create` or `--no-verify` yourself, or change `core.hooksPath`
- merge, approve, or push to the base branch
- change the spec's PR plan

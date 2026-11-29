# JUnit reports from real runners

Fixtures for `test_spec_gate.py::test_spec_gate__runner_fixtures_*`. Each file is one runner's
JUnit report for the same small project, with tests named `sg__ac_<n>`:

| n | Case |
|---|---|
| 1 | assertion failure |
| 2 | crash in the test body (missing attribute, `todo!()`, missing app) |
| 3 | skip marker |
| 4 | expected-fail marker (xfail, `todo`, `test.fails`, `test.failing`, `should_panic`) |
| 5 | failing setup hook or fixture |
| 6 | runner-specific: Rust `assert!(c, "msg")`, Go nil panic |
| 7 | Go: a test after the panic, absent from the report |

| File | Runner | How it was made |
|---|---|---|
| `pytest.xml` | pytest 8.4.1 | captured |
| `node-test.xml` | node:test, Node 22.16.0 | captured |
| `nextest.xml` | cargo-nextest 0.9.152, with the tool-config recipe from SKILL.md | captured |
| `maestro.xml` | Maestro 2.10.0, iOS 26 simulator, Settings app | captured |
| `vitest.xml` | vitest 5 | **hand-written** in the reporter's shape, from the runner table in issue #20 |
| `jest.xml` | jest 30 + jest-junit | **hand-written**, same source. No hook case: its shape was not recorded |
| `go-gotestsum.xml` | Go 1.24.5 + gotestsum | **hand-written** in gotestsum's shape around real `go test -v` output |

Captured files were changed only to drop local paths (now `/work`), the host name and the
simulator id. Replace a hand-written file with a real capture when one is available.

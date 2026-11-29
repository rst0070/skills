---
id: demo
status: ready
---

# Demo: add and greet

## Intent
A tiny two-PR spec that the spec gate tests parse and enforce.

## Shape
- **B-1** `add(a, b)` returns the sum of two numbers.
- **B-2** `greet(name)` returns a greeting.

```text
### PR 9: inside a fence, never parsed
AC-99 (B-9) Given a fence, when parsed, then this line is ignored.
```

## Scope
In: `src/`, `tests/`.
Never touch: migrations/**, docs/**

## PR plan

### PR 1: add two numbers
Base: main
Scope: src/calc.py
Budget: 50 lines
AC-1 (B-1) Given 2 and 3, when add runs, then it returns 5.
AC-2 (B-1) Given -1 and 1, when add runs, then it returns 0.

### PR 2: greet by name
Base: PR 1
Scope: src/greet.py, src/__init__.py
Budget: none
AC-3 (B-2) Given "Ada", when greet runs, then it returns "Hello, Ada".

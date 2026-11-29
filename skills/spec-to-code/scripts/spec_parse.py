#!/usr/bin/env python3
"""Usage: python3 spec_parse.py parse <spec_ref>   (a file path, or github:<owner>/<repo>#<n>)

Exit 0 prints the spec's JSON form; exit 1 prints one `line <N>: <message>` per error
(`line 0:` when the ref can't be read). Standard library only. Ships byte-identical
in skills/spec-discuss and skills/spec-to-code; a repo test keeps the copies in sync.
"""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

GITHUB = re.compile(r"github:([\w.-]+/[\w.-]+)#(\d+)")
PR_HEAD = re.compile(r"### PR (\d+): (\S.*)")
AC_LINE = re.compile(r"AC-(\d+) \(B-(\d+)\) (\S.*)")
BEHAVIOR = re.compile(r"\s*[-*]\s+\**(B-\d+)\b")
AC_FORM = "'AC-{n} (B-<m>) Given ..., when ..., then ...'"


class SpecError(Exception):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("\n".join(errors))


def read(ref, at=None, cwd=None):
    """Spec text from a repo file (at a git ref, or on disk) or a GitHub issue."""
    m = GITHUB.fullmatch(ref)
    if m:
        cmd = ["gh", "issue", "view", m[2], "--repo", m[1], "--json", "body", "-q", ".body"]
    elif at:
        cmd = ["git", "show", f"{at}:./{ref}"]
    else:
        try:
            text = Path(cwd or ".", ref).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise SpecError([f"line 0: cannot read {ref}: {getattr(e, 'strerror', None) or 'not UTF-8'}"])
        return text
    out = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    if out.returncode:
        where = f" at {at}" if at else ""
        raise SpecError([f"line 0: cannot read {ref}{where}: {out.stderr.strip()}"])
    return out.stdout


def globs(line):
    value = line.split(":", 1)[1]
    return [g for g in (p.strip().strip("`").strip() for p in value.split(",")) if g]


def contract_block(pr, never_touch):
    """What Spec-SHA256 pins for one PR: the block without base, plus Never touch."""
    block = {k: v for k, v in pr.items() if k not in ("base", "sha256")}
    block["never_touch"] = never_touch
    return block


def pr_sha256(pr, never_touch):
    block = contract_block(pr, never_touch)
    canonical = json.dumps(block, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def parse_text(text):
    lines = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    errors, prs, behaviors, acs, cited = [], [], {}, {}, set()
    meta = {}  # PR n -> heading line, the field lines seen, AC lines seen (valid or not)
    spec_id, id_seen, never_touch, scope_line, plan_line = None, False, None, None, None
    start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                start = i + 1
                break
            m = re.fullmatch(r"id:\s*(\S*)\s*", lines[i])
            if m:
                id_seen = True
                if re.fullmatch(r"[a-z0-9_]+", m[1]):
                    spec_id = m[1]
                else:
                    errors.append((i + 1, f"id {m[1]!r} must match [a-z0-9_]+"))
    section, pr, fence = None, None, False
    for i, raw in enumerate(lines[start:], start + 1):
        line = raw.rstrip()
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        if fence:
            continue
        if line.startswith("## "):
            section, pr = line[3:].strip().lower(), None
            scope_line = i if section == "scope" else scope_line
            plan_line = i if section == "pr plan" else plan_line
            continue
        if section == "shape":
            m = BEHAVIOR.match(line)
            if m and m[1] not in behaviors:
                behaviors[m[1]] = i
        elif section == "scope" and line.startswith("Never touch:"):
            never_touch = globs(line)
        elif section == "pr plan":
            m = PR_HEAD.fullmatch(line)
            if m:
                k = int(m[1])
                if k != len(prs) + 1:
                    errors.append((i, f"PR {k} should be PR {len(prs) + 1}: "
                                      "number PRs 1, 2, ... in order"))
                pr = {"n": k, "title": m[2].strip(), "base": None, "scope": None,
                      "budget_lines": None, "acs": []}
                meta[k] = {"line": i, "fields": set(), "acs": 0}
                prs.append(pr)
                continue
            if line.startswith("### "):
                pr = None
            elif pr and line.split(":")[0] in ("Base", "Scope", "Budget"):
                meta[pr["n"]]["fields"].add(line.split(":")[0])
            if pr and line.startswith("Base:"):
                value = line[5:].strip()
                j = re.fullmatch(r"PR (\d+)", value)
                if j and not 1 <= int(j[1]) < pr["n"]:
                    errors.append((i, f"Base: PR {j[1]} must point at a PR before PR {pr['n']}"))
                elif j:
                    pr["base"] = f"pr:{j[1]}"
                elif value == "main":
                    pr["base"] = "main"
                else:
                    errors.append((i, f"Base must be main or PR <j>, got {value!r}"))
            elif pr and line.startswith("Scope:"):
                pr["scope"] = globs(line)
                if not pr["scope"]:
                    errors.append((i, "Scope: lists no globs: write 'Scope: <glob>, <glob>'"))
            elif pr and line.startswith("Budget:"):
                b = re.fullmatch(r"Budget:\s*(?:(\d+) lines?|(none))", line)
                if b:
                    pr["budget_lines"] = int(b[1]) if b[1] else None
                else:
                    errors.append((i, "Budget must be '<n> lines' or 'none'"))
        bullet = section == "pr plan" and not line.startswith("AC-") and re.search(r"AC-(\d+) \((B-\d+)\)", line)
        if bullet:
            errors.append((i, f"AC-{bullet[1]} must start its line, with no bullet or indent"))
            if pr:
                meta[pr["n"]]["acs"] += 1
                cited.add(bullet[2])
        if re.match(r"AC-\d+\b", line):
            n = re.match(r"AC-(\d+)", line)[1]
            m = AC_LINE.fullmatch(line)
            if pr is not None:
                meta[pr["n"]]["acs"] += 1
                cited.update(re.findall(r"AC-\d+ \((B-\d+)\)", line))
            if pr is None:
                errors.append((i, f"AC-{n} sits outside a ### PR block under ## PR plan"))
            elif not m and not re.match(r"AC-\d+ \(B-\d+\)", line):
                errors.append((i, f"AC-{n} has no (B-n): write {AC_FORM.format(n=n)}"))
            elif not m:
                errors.append((i, f"AC-{n} has no text: write {AC_FORM.format(n=n)}"))
            elif int(n) in acs:
                errors.append((i, f"AC-{n} repeats (first at line {acs[int(n)][0]}): "
                                  "AC numbers are unique across the spec"))
            else:
                acs[int(n)] = (i, f"B-{m[2]}")
                pr["acs"].append({"n": int(n), "b": f"B-{m[2]}", "text": m[3].strip()})
    if not id_seen:
        errors.append((1, "frontmatter has no id: line (id: [a-z0-9_]+)"))
    if never_touch is None:
        errors.append((scope_line or 1, '## Scope has no "Never touch: <glob>, ..." line'))
    if not prs:
        errors.append((plan_line or 1, "## PR plan has no ### PR <k>: <title> block"))
    for pr in prs:
        info = meta[pr["n"]]
        for field in ("Base", "Scope", "Budget"):
            if field not in info["fields"]:
                errors.append((info["line"], f"PR {pr['n']} has no {field}: line"))
        if not info["acs"]:
            errors.append((info["line"], f"PR {pr['n']} has no AC lines"))
    for b, i in behaviors.items():
        if b not in cited:
            errors.append((i, f"{b} has no AC: add an AC-<n> ({b}) line to a PR"))
    if errors:
        raise SpecError([f"line {n}: {msg}" for n, msg in sorted(errors)])
    for pr in prs:
        pr["sha256"] = pr_sha256(pr, never_touch)
    return {"id": spec_id, "never_touch": never_touch, "behaviors": list(behaviors), "prs": prs}


def parse(ref, at=None, cwd=None):
    return parse_text(read(ref, at=at, cwd=cwd))


def main(argv):
    if len(argv) != 3 or argv[1] != "parse":
        print("usage: spec_parse.py parse <spec_ref>", file=sys.stderr)
        return 2
    try:
        data = parse(argv[2])
    except SpecError as e:
        print(e, file=sys.stderr)
        return 1
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

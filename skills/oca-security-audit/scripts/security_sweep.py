#!/usr/bin/env python3
"""Sweep a diff or files for the patterns of security-audit.md.

Usage:
  security_sweep.py --repo <dir> --range <git range>
  security_sweep.py --files <file> [<file> ...]

Output (compact JSON): {"audit_required": bool, "hits": [[file, line, pattern]]}

Besides the textual patterns, Python files are parsed to report, in the
functions touched by the diff (all functions with --files):
  sudo-write       a create/write/unlink call after an elevation
                   (sudo, with_user(SUPERUSER_ID)) in the same function
  sudo-no-comment  an elevation with no comment on its line or the line above
  sibling-write    another method of the same class that writes, when a
                   touched method writes or elevates (at most SIBLING_CAP)
With --range, files are read in the working tree: check out the end of the
range first.
"""
import argparse
import ast
import json
import os
import re
import subprocess
import sys

PATTERNS = (
    ("sudo", r"\.(sudo|with_user|with_company)\("),
    ("sql", r"\bcr\.execute\(|\bSQL\("),
    ("domain-string", r"domain\w*\s*=\s*(f[\"']|.*\.format\(|.*[\"']\s*%)"),
    ("public-method", r"^\s*def [a-z]\w*\("),
    ("route", r"@http\.route"),
    ("html", r"\b[Mm]arkup\(|innerHTML|insertAdjacentHTML|t-raw"),
    ("related", r"\brelated\s*="),
    ("open", r"(?<![\w.])open\("),
    ("eval", r"\beval\(|\bexec\(|safe_eval"),
    ("pickle", r"\bpickle\b"),
    ("getattr", r"\b(getattr|setattr)\("),
    ("secret-compare", r"(password|token|secret|api_key)\w*\s*==|==\s*\w*(password|token|secret|api_key)"),
    ("create-override", r"def create\("),
    ("mutable-default", r"def .*=\s*(\[\]|\{\})"),
    ("commit", r"\bcr\.commit\("),
    ("secret-literal", r"(password|passwd|secret|token|api_key)\w*\s*=\s*[\"'][^\"']+[\"']"),
    ("dependency", r"external_dependencies"),
)
COMPILED = tuple((name, re.compile(rx, re.I if name == "secret-literal" else 0)) for name, rx in PATTERNS)
WRITE_CALLS = {"create", "write", "unlink", "copy", "message_post", "activity_schedule"}
SIBLING_CAP = 20
EXTENSIONS = (".py", ".xml", ".js", ".csv")
SKIP = ("/i18n/", "/static/description/", "/readme/")


def sensitive_path(path):
    parts = "/" + path
    return "/security/" in parts or path.endswith("requirements.txt")


def scannable(path):
    return path.endswith(EXTENSIONS) and not any(s in "/" + path for s in SKIP)


def scan_line(path, number, text, hits):
    for name, rx in COMPILED:
        if rx.search(text):
            hits.append([path, number, name])


def call_name(node):
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def elevates(node):
    name = call_name(node)
    arg = node.args[0] if isinstance(node, ast.Call) and node.args else None
    if name == "sudo":
        return not (isinstance(arg, ast.Constant) and arg.value is False)
    if name == "with_user":
        return (isinstance(arg, ast.Name) and arg.id == "SUPERUSER_ID") or (
            isinstance(arg, ast.Constant) and arg.value == 1
        )
    return False


def methods(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield node, item
    for item in tree.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield None, item


def commented(lines, number):
    return "#" in lines[number - 1] or (
        number >= 2 and lines[number - 2].lstrip().startswith("#")
    )


def python_hits(path, source, touched, hits):
    """touched: set of added line numbers, or None for every line."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return
    lines = source.splitlines()
    untouched = []
    origins = set()
    for cls, fn in methods(tree):
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
        elevations = sorted(n.lineno for n in calls if elevates(n))
        writes = sorted(n.lineno for n in calls if call_name(n) in WRITE_CALLS)
        if touched is not None and not any(fn.lineno <= n <= fn.end_lineno for n in touched):
            if cls is not None and writes:
                untouched.append((cls, fn.lineno))
            continue
        for number in writes:
            if any(e <= number for e in elevations):
                hits.append([path, number, "sudo-write"])
        for number in elevations:
            if (touched is None or number in touched) and not commented(lines, number):
                hits.append([path, number, "sudo-no-comment"])
        if touched is not None and cls is not None and (writes or elevations):
            origins.add(id(cls))
    siblings = sorted({number for cls, number in untouched if id(cls) in origins})
    for number in siblings[:SIBLING_CAP]:
        hits.append([path, number, "sibling-write"])


def from_diff(repo, rng):
    out = subprocess.run(
        ["git", "-C", repo, "diff", "-U0", "--no-color", rng],
        capture_output=True, text=True, check=True,
    ).stdout
    hits, path, number = [], None, 0
    flagged = set()
    added = {}
    for line in out.splitlines():
        if line.startswith("diff --git "):
            path = line.rsplit(" b/", 1)[-1]
            if sensitive_path(path) and path not in flagged:
                flagged.add(path)
                hits.append([path, 0, "security-file"])
        elif line.startswith("@@"):
            number = int(re.search(r"\+(\d+)", line).group(1)) - 1
        elif line.startswith("+") and not line.startswith("+++"):
            number += 1
            if path and scannable(path):
                scan_line(path, number, line[1:], hits)
                added.setdefault(path, set()).add(number)
    for path, touched in added.items():
        full = os.path.join(repo, path)
        if path.endswith(".py") and os.path.isfile(full):
            with open(full, errors="replace") as handle:
                python_hits(path, handle.read(), touched, hits)
    return hits


def from_files(files):
    hits = []
    for path in files:
        if sensitive_path(path):
            hits.append([path, 0, "security-file"])
        if not scannable(path) or not os.path.isfile(path):
            continue
        with open(path, errors="replace") as handle:
            source = handle.read()
        for number, text in enumerate(source.splitlines(), 1):
            scan_line(path, number, text, hits)
        if path.endswith(".py"):
            python_hits(path, source, None, hits)
    return hits


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=".")
    parser.add_argument("--range")
    parser.add_argument("--files", nargs="+")
    args = parser.parse_args()
    if bool(args.range) == bool(args.files):
        parser.error("give --range or --files")
    hits = from_diff(args.repo, args.range) if args.range else from_files(args.files)
    print(json.dumps({"audit_required": bool(hits), "hits": hits}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())

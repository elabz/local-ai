#!/usr/bin/env python3
"""Fail when the tree, the README component table and the ignore rules disagree.

Change retire-unused-stacks-and-dirs (design D2). Rules:
  - every tracked top-level directory is in the README component table (the
    table whose first column is "Directory") or in EXEMPT below;
  - every directory in that table has tracked files;
  - no rule in a tracked .gitignore is for a directory that was tracked in
    the history of HEAD and is not tracked now, unless it is annotated. Only
    the directories spelled out before the last part of the rule count, so
    `.env`, `*.pyc` and `build/` are never reported;
  - with --local: every top-level directory on disk is tracked or ignored.
    This is for a working checkout; a fresh clone has no untracked directory.

An annotation is a comment above the rule that says why it is kept.
It covers the rules below it, up to a blank line or a new comment:

  # local-only: the old checkout on the host still holds these files
  old-server/models/*.gguf

The history check needs the full history (actions/checkout: `fetch-depth: 0`).

Usage:
  check-repo-layout.py [--root DIR] [--local]
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

# Named in the ci-validation spec: tooling and documentation, not components.
EXEMPT = {".claude", ".codex", ".github", "docs", "openspec", "scripts"}
ANNOTATION = re.compile(r"^#\s*local-only:\s*\S")


def git(root: Path, *args: str, stdin: str | None = None, ok: tuple[int, ...] = (0,)) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], input=stdin, capture_output=True, check=False,
                            encoding="utf-8", errors="surrogateescape")
    if result.returncode not in ok:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def split_paths(output: str) -> list[str]:
    return [path for path in output.split("\0") if path]


def documented_directories(readme: str) -> list[str] | None:
    """First column of the component table, without the trailing slash."""
    rows: list[str] | None = None
    for line in readme.splitlines():
        if not line.startswith("|"):
            if rows is not None:
                break
            continue
        cell = line.split("|")[1].strip()
        if rows is None:
            if cell == "Directory":
                rows = []
        elif cell.strip(":-"):  # skips the |-----| line
            rows.append(cell.strip("`").rstrip("/"))
    return rows


def rules_without_annotation(text: str) -> list[tuple[int, str]]:
    """(line number, rule) for each ignore rule not covered by an annotation."""
    rules = []
    annotated = in_comment = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.startswith("#"):
            annotated = bool(ANNOTATION.match(line)) or (in_comment and annotated)
            in_comment = True
            continue
        in_comment = False
        if not line.strip():
            annotated = False
        elif not annotated:
            rules.append((number, line))
    return rules


def fixed_directory(rule: str) -> list[str]:
    """Directories a rule spells out before what it ignores: a/b/*.bin -> [a, b]."""
    parts = rule.removeprefix("!").strip("/ ").split("/")[:-1]
    fixed = []
    for part in parts:
        if re.search(r"[*?\[\\]", part):
            break
        fixed.append(part)
    return fixed


def parents(paths: list[str]) -> set[str]:
    return {str(parent) for path in paths for parent in PurePosixPath(path).parents}


def dead_rules(root: Path, tracked: list[str]) -> list[str]:
    # HEAD only: with --all the result would depend on which branches a clone has.
    log = git(root, "log", "HEAD", "-m", "--no-renames", "--name-only", "--format=", "-z")
    removed = parents(split_paths(log)) - parents(tracked)
    problems = []
    for ignore_file in (path for path in tracked if PurePosixPath(path).name == ".gitignore"):
        if not (root / ignore_file).is_file():  # deleted but not yet staged
            continue
        for number, rule in rules_without_annotation((root / ignore_file).read_text(encoding="utf-8")):
            directory = PurePosixPath(ignore_file).parent.joinpath(*fixed_directory(rule))
            gone = [str(path) for path in (directory, *directory.parents) if str(path) in removed]
            if gone:
                problems.append(f"{ignore_file}:{number}: rule {rule} is for {gone[-1]}/, which is no longer "
                                "tracked, and has no `# local-only: <reason>` comment above it")
    return problems


def untracked_directories(root: Path, tracked: list[str]) -> list[str]:
    known = {path.split("/")[0] for path in tracked} | {".git"}
    problems = []
    for name in sorted(entry.name for entry in root.iterdir() if entry.is_dir() and entry.name not in known):
        # Only the repository's own rules count, not the user's global ignore file.
        if not git(root, "-c", "core.excludesFile=", "check-ignore", "--", f"{name}/", ok=(0, 1)):
            problems.append(f"{name}/ is on disk but is neither tracked nor ignored")
    return problems


def check(root: Path, local: bool = False) -> list[str]:
    tracked = split_paths(git(root, "ls-files", "-z"))
    directories = sorted({path.split("/")[0] for path in tracked if "/" in path})
    problems = []

    documented = documented_directories((root / "README.md").read_text(encoding="utf-8"))
    if documented is None:
        problems.append('README.md has no component table (a table whose first column is "Directory")')
    else:
        problems += [f"{name}/ is tracked but is not in the README component table"
                     for name in directories if name not in documented and name not in EXEMPT]
        problems += [f"{name}/ is in the README component table but has no tracked files"
                     for name in documented if not any(path.startswith(f"{name}/") for path in tracked)]

    problems += dead_rules(root, tracked)
    if local:
        problems += untracked_directories(root, tracked)
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--local", action="store_true", help="also report untracked top-level directories")
    args = parser.parse_args(argv)

    try:
        if git(args.root, "rev-parse", "--is-shallow-repository").strip() == "true":
            parser.error("this is a shallow clone; the ignore rules need the full history "
                         "(`git fetch --unshallow`)")
        problems = check(args.root, args.local)
    except (OSError, RuntimeError) as error:
        parser.error(str(error))

    for problem in problems:
        print(f"FAIL: {problem}")
    if not problems:
        print("OK: the tree, the README component table and the ignore rules agree")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

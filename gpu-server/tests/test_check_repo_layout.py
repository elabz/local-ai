"""Tests for scripts/check-repo-layout.py (retire-unused-stacks-and-dirs, design D2).

The script is at the repository root; its test is here because CI runs this directory.
"""

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-repo-layout.py"
spec = importlib.util.spec_from_file_location("check_repo_layout", SCRIPT)
assert spec is not None and spec.loader is not None
layout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(layout)

README = """# Project

| Model | Type |
|-------|------|
| `not-a-directory/` | Chat |

## Components

| Directory | Description |
|-----------|-------------|
| `app/` | The app |

Text about `other/`.
"""
GITIGNORE = """# Ordinary rules: they match nothing that was ever tracked.
.env
*.gguf
/private/
app/state/*.json
never-tracked/*.log

# local-only: old checkouts on the host
# still hold these files.
retired/models/*.bin
"""


def git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


def write(root, name, text=""):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """A consistent repository. retired/ and app/old/ were tracked once and then removed."""
    root = tmp_path_factory.mktemp("layout") / "repo"
    root.mkdir()
    git(root, "init", "-q")
    write(root, "README.md", README)
    write(root, ".gitignore", GITIGNORE)
    write(root, "app/main.py")
    write(root, "app/old/models/a.yaml")
    write(root, "retired/models/b.yaml")
    git(root, "add", ".")
    git(root, "commit", "-qm", "one")
    git(root, "rm", "-qr", "app/old", "retired")
    git(root, "commit", "-qm", "two")
    return root


@pytest.fixture
def repo(template, tmp_path):
    return Path(shutil.copytree(template, tmp_path / "repo"))


def test_consistent_tree_passes(repo, capsys):
    assert layout.main(["--root", str(repo)]) == 0
    assert layout.main(["--root", str(repo), "--local"]) == 0
    assert "FAIL" not in capsys.readouterr().out


def test_orphan_directory_fails(repo, capsys):
    write(repo, "orphan/file.txt")
    git(repo, "add", "orphan")
    assert layout.main(["--root", str(repo)]) == 1
    assert "orphan/" in capsys.readouterr().out


def test_documented_directory_that_does_not_exist_fails(repo):
    write(repo, "README.md", README.replace("| `app/` | The app |", "| `app/` | The app |\n| `gone/` | Old |"))
    problems = layout.check(repo)
    assert len(problems) == 1 and "gone/" in problems[0]


def test_readme_without_a_component_table_fails(repo):
    write(repo, "README.md", "# Project\n")
    assert any("README.md" in problem for problem in layout.check(repo))


@pytest.mark.parametrize("name", [".claude", ".codex", ".github", "docs", "openspec", "scripts"])
def test_exempt_directory_needs_no_readme_row(repo, name):
    write(repo, f"{name}/file.txt")
    git(repo, "add", name)
    assert layout.check(repo) == []


@pytest.mark.parametrize("rule", [
    "retired/models/*.bin",
    "/retired/models/",
    "!retired/keep",
    "app/old/new/*.bin",  # new/ was never tracked, but its parent old/ was
    "retired/**",
])
def test_rule_for_a_removed_directory_fails(repo, rule):
    write(repo, ".gitignore", f"{GITIGNORE}\n{rule}\n")
    problems = layout.check(repo)
    assert len(problems) == 1 and rule in problems[0]


@pytest.mark.parametrize("rule", [
    "retired/",  # keeps the directory itself out; nothing in the rule is stale
    "**/retired/*.bin",  # no fixed directory
    "ret*/models/*.bin",
])
def test_rule_without_a_removed_fixed_directory_passes(repo, rule):
    write(repo, ".gitignore", f"{rule}\n")
    assert layout.check(repo) == []


def test_history_of_an_unmerged_branch_does_not_count(repo):
    git(repo, "checkout", "-qb", "unmerged")
    write(repo, "feature/models/a.yaml")
    git(repo, "add", "feature")
    git(repo, "commit", "-qm", "feature")
    git(repo, "checkout", "-q", "-")
    write(repo, ".gitignore", "feature/models/*.bin\n")
    assert layout.check(repo) == []


def test_rule_in_a_subdirectory_is_relative_to_it(repo):
    write(repo, "app/.gitignore", "old/*.bin\nretired/*.bin\n")
    git(repo, "add", "app/.gitignore")
    problems = layout.check(repo)
    assert len(problems) == 1
    assert "app/.gitignore:1" in problems[0] and "old/*.bin" in problems[0]


@pytest.mark.parametrize("text", [
    "# local-only: reason\n\nretired/*.bin\n",  # a blank line ends the annotation
    "# local-only: reason\n*.gguf\n# Other\nretired/*.bin\n",  # so does the next comment
    "# local-only:\nretired/*.bin\n",  # no reason given
    "# Host noise\nretired/*.bin\n",
])
def test_rule_outside_an_annotation_fails(repo, text):
    write(repo, ".gitignore", text)
    problems = layout.check(repo)
    assert len(problems) == 1 and "retired/*.bin" in problems[0]


def test_local_mode_reports_untracked_directories(repo):
    (repo / "empty").mkdir()
    write(repo, "scratch/__pycache__/x.pyc")
    write(repo, "private/voice.wav")  # ignored by /private/
    assert layout.check(repo) == []
    problems = layout.check(repo, local=True)
    assert len(problems) == 2
    assert "empty/" in problems[0] and "scratch/" in problems[1]


def test_shallow_clone_is_refused(repo, tmp_path):
    """Without the history no directory looks removed, so the check would pass wrongly."""
    git(tmp_path, "clone", "-q", "--depth", "1", repo.as_uri(), "shallow")
    with pytest.raises(SystemExit) as error:
        layout.main(["--root", str(tmp_path / "shallow")])
    assert error.value.code == 2

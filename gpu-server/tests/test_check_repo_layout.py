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
GITIGNORE = """# Weights
*.gguf
build/

# local-only: written on the host
# by the watchdog.
state/
/private/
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
    """A consistent repository. Two ignored paths were tracked once and then removed."""
    root = tmp_path_factory.mktemp("layout") / "repo"
    root.mkdir()
    git(root, "init", "-q")
    write(root, "README.md", README)
    write(root, "app/main.py")
    write(root, "app/old.gguf")
    write(root, "app/build/out.txt")
    git(root, "add", ".")
    git(root, "commit", "-qm", "one")
    git(root, "rm", "-q", "app/old.gguf", "app/build/out.txt")
    write(root, ".gitignore", GITIGNORE)
    git(root, "add", ".")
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


@pytest.mark.parametrize("rule", ["dead-dir/*.bin", "!dead-dir/keep", "/main.py"])
def test_dead_rule_fails(repo, rule):
    write(repo, ".gitignore", f"{GITIGNORE}\n{rule}\n")
    problems = layout.check(repo)
    assert len(problems) == 1 and rule in problems[0]


def test_each_rule_is_judged_alone(repo):
    """git reports only the last rule that matches a path; the earlier one is not dead."""
    write(repo, ".gitignore", "*.gguf\napp/*.gguf\n!app/old.gguf\n")
    assert layout.check(repo) == []


def test_rule_in_a_subdirectory_is_relative_to_it(repo):
    write(repo, "app/.gitignore", "/old.gguf\n/app/old.gguf\n")
    git(repo, "add", "app/.gitignore")
    problems = layout.check(repo)
    assert len(problems) == 1
    assert "app/.gitignore:2" in problems[0] and "/app/old.gguf" in problems[0]


@pytest.mark.parametrize("text", [
    "# local-only: reason\n\ndead/\n",  # a blank line ends the annotation
    "# local-only: reason\n*.gguf\n# Other\ndead/\n",  # so does the next comment
    "# local-only:\ndead/\n",  # no reason given
    "# Host noise\ndead/\n",
])
def test_rule_outside_an_annotation_fails(repo, text):
    write(repo, ".gitignore", text)
    problems = layout.check(repo)
    assert len(problems) == 1 and "dead/" in problems[0]


def test_local_mode_reports_untracked_directories(repo):
    (repo / "empty").mkdir()
    write(repo, "scratch/__pycache__/x.pyc")
    write(repo, "private/voice.wav")  # ignored by /private/
    assert layout.check(repo) == []
    problems = layout.check(repo, local=True)
    assert len(problems) == 2
    assert "empty/" in problems[0] and "scratch/" in problems[1]


def test_shallow_clone_is_refused(repo, tmp_path):
    """Without the history every rule could look dead."""
    git(tmp_path, "clone", "-q", "--depth", "1", repo.as_uri(), "shallow")
    with pytest.raises(SystemExit) as error:
        layout.main(["--root", str(tmp_path / "shallow")])
    assert error.value.code == 2

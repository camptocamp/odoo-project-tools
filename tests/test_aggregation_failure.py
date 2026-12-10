# Copyright 2026 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)
"""Aggregations that fail.

These run the real ``gitaggregate`` on real repositories: an "upstream" one
whose version branch holds a commit A adding a line and a commit B editing it,
and a project whose pending merges are pinned before A and cherry-pick B.
"""

import subprocess
from pathlib import Path

import pytest

from odoo_tools.exceptions import InvalidMergesFile
from odoo_tools.utils import pending_merge as pm_utils

from .common import init_test_repo

VERSION = "14.0"  # the fake project's Odoo version
LINE_L = "    normalized = normalize(value)  # line L"


class Upstream:
    """A throwaway upstream repository, built commit by commit."""

    #: The commits of the scenario, set by the test building it.
    a: str = ""
    b: str = ""

    def __init__(self, path: Path):
        self.path = path
        self.repo = init_test_repo(path, initial_branch=VERSION)
        self.write("mail.py", "def f(value):\n    return value\n")
        self.write("other.py", "x = 1\n")
        self.base = self.commit("base")

    def write(self, name, content):
        (self.path / name).write_text(content)

    def commit(self, message):
        self.repo.git.add("-A")
        self.repo.git.commit("-m", message)
        return self.repo.head.commit.hexsha

    @property
    def url(self):
        return self.path.as_uri()


@pytest.fixture
def upstream(tmp_path):
    """base → A (adds line L) → B (edits L) on the version branch."""
    up = Upstream(tmp_path / "upstream")
    up.write("mail.py", f"def f(value):\n{LINE_L}\n    return value\n")
    up.a = up.commit("[FIX] mail: add L")
    up.write("mail.py", "def f(value):\n    normalized = normalize(value or '')\n")
    up.b = up.commit("[FIX] mail: stabilize L")
    return up


def write_merges_file(repo, upstream, commands, base=None):
    lines = [
        f"../{repo.path.as_posix()}:",
        "  remotes:",
        f"    up: {upstream.url}",
        "  target: up merge-test",
        "  merges:",
        f"  - up {base or upstream.base}",
        "  shell_command_after:",
        *(f"  {line}" if line.startswith("#") else f"  - {line}" for line in commands),
    ]
    repo.abs_merges_path.parent.mkdir(parents=True, exist_ok=True)
    repo.abs_merges_path.write_text("\n".join(lines) + "\n")


def cherry_pick_lines(sha, remote="up"):
    return [f"git fetch {remote} {sha}", f"git cherry-pick {sha}"]


def make_repo(name, upstream, commands, **kwargs):
    repo = pm_utils.Repo(name, path_check=False)
    write_merges_file(repo, upstream, commands, **kwargs)
    return repo


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo.abs_path), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def assert_clean(repo):
    for name in ("CHERRY_PICK_HEAD", "rebase-apply", "MERGE_HEAD"):
        path = Path(git(repo, "rev-parse", "--git-path", name))
        path = path if path.is_absolute() else repo.abs_path / path
        assert not path.exists(), f"{name} left behind"


@pytest.mark.usefixtures("project")
def test_invalid_merges_file(upstream):
    repo = make_repo("edi-framework", upstream, cherry_pick_lines(upstream.b))
    text = repo.abs_merges_path.read_text()
    # A command indented less than its siblings, as in trs_odoo#81.
    text = text.replace("  - git cherry-pick", " - git cherry-pick")
    repo.abs_merges_path.write_text(text)
    with pytest.raises(InvalidMergesFile) as raised:
        repo.run_aggregate()
    assert str(raised.value).startswith("pending-merges.d/edi-framework.yml:")
    assert ":9:" in str(raised.value)

# Copyright 2026 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)
"""Aggregations that fail on a commit missing its prerequisites.

These run the real ``gitaggregate`` on real repositories: an "upstream" one
whose version branch holds a commit A adding a line and a commit B editing it,
and a project whose pending merges are pinned before A and cherry-pick B.
"""

import subprocess
from pathlib import Path
from unittest import mock

import pytest

from odoo_tools.cli import pending
from odoo_tools.exceptions import InvalidMergesFile
from odoo_tools.utils import aggregation_failure as af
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


# parse_failed_command


def test_parse_failed_shell_command():
    output = (
        "\x1b[31m(ERROR)\x1b[0m src \x1b[0m /p/odoo/src> error calling "
        "'git cherry-pick abc1234'\nTraceback..."
    )
    command = af.parse_failed_command(
        output, ["git fetch up abc1234", "git cherry-pick abc1234"]
    )
    assert command == af.FailedCommand("shell", "git cherry-pick abc1234", 1)


def test_parse_failed_merge():
    output = (
        "/p/odoo/src> error calling ('git', 'pull', '--ff', 'up', 'refs/pull/1/head')"
    )
    command = af.parse_failed_command(output)
    assert command is not None
    assert command.kind == "merge"
    assert command.text == "git pull --ff up refs/pull/1/head"


def test_parse_no_failed_command():
    assert af.parse_failed_command("fatal: unable to access") is None


# the diagnosis


@pytest.mark.usefixtures("project")
def test_cherry_pick_conflict_found_by_pickaxe(upstream):
    repo = make_repo(
        "edi-framework", upstream, ["# CVE fix", *cherry_pick_lines(upstream.b)]
    )
    with pytest.raises(af.AggregationConflict) as raised:
        repo.run_aggregate()
    conflict = raised.value
    assert conflict.state == "cherry-pick"
    assert conflict.sha == upstream.b
    assert conflict.command is not None
    assert conflict.command.text == f"git cherry-pick {upstream.b}"
    assert conflict.files == ["mail.py"]
    assert_clean(repo)
    assert git(repo, "rev-parse", "HEAD") == upstream.base
    assert [c.sha for c in conflict.candidates] == [upstream.a]
    assert "adds" in conflict.candidates[0].reason
    assert conflict.chain_ok is True
    assert conflict.fixable


@pytest.mark.usefixtures("project")
def test_chain_test_needs_no_git_identity(upstream, monkeypatch):
    """The chain test commits in a clone that has no identity of its own: it
    must not depend on the user having one, as on a CI runner."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.delenv(f"GIT_{role}_NAME")
        monkeypatch.delenv(f"GIT_{role}_EMAIL")
    # No guessing one from the user and host names either.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.useConfigOnly")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    repo = make_repo("edi-framework", upstream, cherry_pick_lines(upstream.b))
    with pytest.raises(af.AggregationConflict) as raised:
        repo.run_aggregate()
    assert raised.value.chain_ok is True


@pytest.mark.usefixtures("project")
def test_candidate_found_from_message_reference(tmp_path):
    up = Upstream(tmp_path / "upstream")
    up.write("mail.py", "def f(value):\n    return value  # A was here\n")
    up.a = up.commit("[FIX] mail: A")
    up.write("mail.py", "def f(value):\n    return value or ''  # A was here\n")
    up.b = up.commit(f"[FIX] mail: B\n\nFollows up on revision {up.a[:12]}.")
    repo = make_repo("edi-framework", up, cherry_pick_lines(up.b))
    with pytest.raises(af.AggregationConflict) as raised:
        repo.run_aggregate()
    candidates = raised.value.candidates
    assert [c.sha for c in candidates] == [up.a]
    assert "referenced in the message" in candidates[0].reason


@pytest.mark.usefixtures("project")
def test_message_reference_off_the_branch_is_left_out(tmp_path):
    """B names the fix as made on another branch (as Odoo's forward-ports
    do): that commit is left out, and its counterpart on the version branch
    is found through the line it adds."""
    up = Upstream(tmp_path / "upstream")
    up.repo.git.checkout("-b", "other-version")
    up.write("mail.py", f"def f(value):\n{LINE_L}\n    return value  # other\n")
    elsewhere = up.commit("[FIX] mail: add L (other version)")
    up.repo.git.checkout(VERSION)
    up.write("mail.py", f"def f(value):\n{LINE_L}\n    return value\n")
    up.a = up.commit("[FIX] mail: add L")
    up.write("mail.py", "def f(value):\n    normalized = normalize(value or '')\n")
    up.b = up.commit(f"[FIX] mail: B\n\nFollows up on revision {elsewhere}.")
    repo = make_repo("edi-framework", up, cherry_pick_lines(up.b))
    with pytest.raises(af.AggregationConflict) as raised:
        repo.run_aggregate()
    conflict = raised.value
    assert [c.sha for c in conflict.candidates] == [up.a]
    assert conflict.chain_ok is True
    assert any(
        note.startswith(elsewhere[:12]) and f"not on up/{VERSION}" in note
        for note in conflict.notes
    )


@pytest.mark.usefixtures("project")
def test_no_candidate(tmp_path):
    up = Upstream(tmp_path / "upstream")
    # X and Y live on a branch the version branch never got: nothing on it
    # adds the line Y edits.
    up.repo.git.checkout("-b", "elsewhere")
    up.write("mail.py", "def f(value):\n    return value  # only elsewhere\n")
    up.commit("X")
    up.write("mail.py", "def f(value):\n    return value or ''  # only elsewhere\n")
    y = up.commit("Y")
    up.repo.git.checkout(VERSION)
    repo = make_repo("edi-framework", up, cherry_pick_lines(y))
    with pytest.raises(af.AggregationConflict) as raised:
        repo.run_aggregate()
    conflict = raised.value
    assert conflict.candidates == []
    assert conflict.chain_ok is None
    assert not conflict.fixable
    assert_clean(repo)


@pytest.mark.usefixtures("project")
def test_chain_still_failing(tmp_path, upstream):
    # After B, a commit from a branch nobody merged: B gets its prerequisite,
    # but the aggregation still stops on this one.
    upstream.repo.git.checkout("-b", "elsewhere", upstream.base)
    upstream.write("other.py", "x = 1  # only elsewhere\n")
    upstream.commit("X")
    upstream.write("other.py", "x = 2  # only elsewhere\n")
    z = upstream.commit("Z")
    upstream.repo.git.checkout(VERSION)
    repo = make_repo(
        "edi-framework",
        upstream,
        [*cherry_pick_lines(upstream.b), *cherry_pick_lines(z)],
    )
    with pytest.raises(af.AggregationConflict) as raised:
        repo.run_aggregate()
    conflict = raised.value
    assert [c.sha for c in conflict.candidates] == [upstream.a]
    assert conflict.chain_ok is False
    assert conflict.chain_failed_at == f"git cherry-pick {z}"
    assert not conflict.fixable


@pytest.mark.usefixtures("project")
def test_chain_runs_the_lines_to_insert(upstream):
    """The chain test applies the very lines that would be inserted: one
    that would fail once in the merges file makes it fail too."""
    upstream.repo.git.checkout("-b", "other-version", upstream.base)
    upstream.write("mail.py", "def f(value):\n    return value  # other\n")
    other = upstream.commit("[FIX] mail: the same, on another version")
    upstream.repo.git.checkout(VERSION)
    repo = make_repo("edi-framework", upstream, cherry_pick_lines(upstream.b))
    with pytest.raises(af.AggregationConflict) as raised:
        repo.run_aggregate()
    conflict = raised.value
    lines = repo.prerequisite_lines(conflict)
    commands = repo._shell_commands()
    assert af.check_chain(repo.abs_path, conflict, commands, lines) == (True, None)
    fetch, am = repo._get_pending_commit_lines("up", other)
    assert af.check_chain(repo.abs_path, conflict, commands, [*lines, fetch, am]) == (
        False,
        am,
    )
    assert_clean(repo)


@pytest.mark.usefixtures("project")
def test_odoo_format_patch_line(upstream):
    """odoo/src applies commits with ``git am``, writing the patch next to it."""
    repo = pm_utils.Repo("odoo", path_check=False)
    write_merges_file(repo, upstream, repo._get_pending_commit_lines("up", upstream.b))
    with pytest.raises(af.AggregationConflict) as raised:
        repo.run_aggregate()
    conflict = raised.value
    assert conflict.state == "am"
    assert conflict.sha == upstream.b
    assert conflict.subject == "[FIX] mail: stabilize L"
    assert [c.sha for c in conflict.candidates] == [upstream.a]
    assert conflict.chain_ok is True
    assert_clean(repo)
    # The chain test wrote its patches in a directory of its own.
    assert sorted(p.name for p in (repo.abs_path.parent / "patches").iterdir()) == [
        "0001-FIX-mail-stabilize-L.patch"
    ]


@pytest.mark.usefixtures("project")
def test_pull_request_patch(tmp_path, upstream):
    """A pull request applied as a patch: its 2nd commit needs A."""
    upstream.repo.git.checkout("-b", "pr", upstream.a)
    upstream.write("other.py", "x = 1\ny = 2\n")
    upstream.commit("[ADD] other: y")
    upstream.write(
        "mail.py",
        f"def f(value):\n{LINE_L.replace('value)', 'value, 1)')}\n    return value\n",
    )
    pr_commit = upstream.commit("[FIX] mail: pr change on L")
    upstream.repo.git.checkout(VERSION)
    mbox = tmp_path / "pr.mbox"
    mbox.write_text(
        upstream.repo.git.format_patch("--stdout", f"{upstream.a}..pr") + "\n"
    )
    patch_line = f"cat {mbox} | git am -3 --keep-non-patch"
    repo = make_repo("edi-framework", upstream, [patch_line])
    with pytest.raises(af.AggregationConflict) as raised:
        repo.run_aggregate()
    conflict = raised.value
    assert conflict.state == "am"
    assert conflict.sha == pr_commit
    assert conflict.upstream is None
    assert [c.sha for c in conflict.candidates] == [upstream.a]
    assert conflict.chain_ok is True
    # The prerequisite goes before the patch line, fetched from the base remote.
    assert repo.prerequisite_lines(conflict) == repo._get_pending_commit_lines(
        "up", upstream.a
    )


@pytest.mark.usefixtures("project")
def test_fetch_failure_is_not_a_conflict(upstream):
    repo = make_repo("edi-framework", upstream, ["git fetch up 0123456789abcdef"])
    with pytest.raises(subprocess.CalledProcessError):
        repo.run_aggregate()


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


# fixing it


@pytest.mark.usefixtures("project")
def test_handle_conflict_inserts_and_aggregates(upstream):
    repo = make_repo(
        "edi-framework", upstream, ["# CVE fix", *cherry_pick_lines(upstream.b)]
    )
    with pytest.raises(af.AggregationConflict) as raised:
        repo.run_aggregate()
    with mock.patch.object(pm_utils.ui, "ask_confirmation", return_value=True):
        unresolved = pm_utils.handle_aggregation_conflicts(
            [raised.value], push=False, interactive=True
        )
    assert unresolved == []
    commands = repo.merges_config()["shell_command_after"]
    assert list(commands) == [
        *repo._get_pending_commit_lines("up", upstream.a),
        *cherry_pick_lines(upstream.b),
    ]
    text = repo.abs_merges_path.read_text()
    # The new lines come with their own comment; the CVE one stays with B.
    assert text.index("# prerequisite of") < text.index(f"git fetch up {upstream.a}")
    assert text.index("# CVE fix") > text.index(f"git fetch up {upstream.a}")
    assert text.index("# CVE fix") < text.index(f"git fetch up {upstream.b}")
    # And the aggregation went through: B is applied.
    assert "value or ''" in (repo.abs_path / "mail.py").read_text()


@pytest.mark.usefixtures("project")
def test_handle_conflict_declined(upstream, capsys):
    repo = make_repo("edi-framework", upstream, cherry_pick_lines(upstream.b))
    before = repo.abs_merges_path.read_text()
    with pytest.raises(af.AggregationConflict) as raised:
        repo.run_aggregate()
    with mock.patch.object(pm_utils.ui, "ask_confirmation", return_value=False):
        unresolved = pm_utils.handle_aggregation_conflicts(
            [raised.value], push=False, target_branch="merge-branch-x", interactive=True
        )
    assert unresolved == [raised.value]
    assert repo.abs_merges_path.read_text() == before
    output = capsys.readouterr().out
    assert "otools-submodule push odoo/external-src/edi-framework" in output
    assert "--target-branch merge-branch-x" in output
    assert "the next aggregation will fail again" in output


@pytest.mark.usefixtures("project")
def test_aggregate_command_reports_and_exits(project, upstream):
    """Without a terminal, the fix is reported, not applied; the other repo
    still aggregates."""
    failing = make_repo("edi-framework", upstream, cherry_pick_lines(upstream.b))
    fine = make_repo("server-tools", upstream, cherry_pick_lines(upstream.a))
    result = project.invoke(
        pending.aggregate,
        ["edi-framework", "server-tools", "--no-push"],
    )
    assert result.exit_code == 1, result.output
    assert f"cannot apply {upstream.b[:12]}" in result.output
    assert f"- git fetch up {upstream.a}" in result.output
    assert git(fine, "rev-parse", "HEAD") != upstream.base
    assert_clean(failing)

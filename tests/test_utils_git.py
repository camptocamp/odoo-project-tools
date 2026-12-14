# Copyright 2024 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

import os
import subprocess
import threading
from pathlib import Path
from unittest import mock

import git
import pytest

from odoo_tools.exceptions import ProjectConfigException
from odoo_tools.utils import git as git_utils
from odoo_tools.utils import proj as proj_utils
from odoo_tools.utils import ui
from odoo_tools.utils.path import build_path, root_path
from odoo_tools.utils.pending_merge import Repo

from .common import (
    GITMODULES,
    MockSubprocessRun,
    assert_no_chdir,
    init_test_repo,
    mock_pending_merge_repo_paths,
    mock_subprocess,
    peak_counter,
    plain_console,
    with_submodules,
)

# ── helpers ──────────────────────────────────────────────────────────────────


def _make_autoshare_repo(repo_dir):
    """Return a mock AutoshareRepository whose repo_dir is the given path."""
    ar = mock.Mock()
    ar.repo_dir = str(repo_dir)
    return ar


# ── get_project_id (proj utils) ───────────────────────────────────────────────


@pytest.mark.project_setup(
    manifest=dict(odoo_version="18.0", project_id="1289"),
    proj_version="18.0.1.0.0",
)
def test_get_project_id_from_manifest(project):
    assert proj_utils.get_project_id() == "1289"


@pytest.mark.project_setup(
    manifest=dict(odoo_version="18.0", project_id=None),
    proj_version="18.0.1.0.0",
)
def test_get_project_id_not_set(project):
    assert proj_utils.get_project_id(raise_if_missing=False) is None
    with pytest.raises(ProjectConfigException):
        proj_utils.get_project_id()


# ── remote_exists ────────────────────────────────────────────────────────────


def test_remote_exists_true():
    with mock.patch("odoo_tools.utils.git.run") as mock_run:
        assert git_utils.remote_exists("/some/path", "OCA") is True
    # quiet: a missing remote is an answer, not something to report
    mock_run.assert_called_once_with(
        ["git", "-C", "/some/path", "remote", "get-url", "OCA"],
        check=True,
        quiet=True,
    )


def test_remote_exists_false():
    with mock.patch(
        "odoo_tools.utils.git.run",
        side_effect=subprocess.CalledProcessError(128, "git"),
    ):
        assert git_utils.remote_exists("/some/path", "OCA") is False


# ── ensure_remote ─────────────────────────────────────────────────────────────


def test_ensure_remote_adds_when_missing():
    with (
        mock.patch("odoo_tools.utils.git.remote_exists", return_value=False),
        mock.patch("odoo_tools.utils.git.run") as mock_run,
    ):
        result = git_utils.ensure_remote("/repo", "OCA", "git@github.com:OCA/foo.git")
        assert result is True
        mock_run.assert_called_once_with(
            [
                "git",
                "-C",
                "/repo",
                "remote",
                "add",
                "OCA",
                "git@github.com:OCA/foo.git",
            ],
            check=True,
        )


def test_ensure_remote_skips_when_present():
    with (
        mock.patch("odoo_tools.utils.git.remote_exists", return_value=True),
        mock.patch("odoo_tools.utils.git.run") as mock_run,
    ):
        result = git_utils.ensure_remote("/repo", "OCA", "git@github.com:OCA/foo.git")
        assert result is False
        mock_run.assert_not_called()


# ── get_remotes ───────────────────────────────────────────────────────────────


def test_get_remotes():
    output = (
        "OCA\tgit@github.com:OCA/edi.git (fetch)\n"
        "OCA\tgit@github.com:OCA/edi.git (push)\n"
        "camptocamp\tgit@github.com:camptocamp/edi.git (fetch)\n"
        "camptocamp\tgit@github.com:camptocamp/edi.git (push)"
    )
    with mock.patch("odoo_tools.utils.git.run", return_value=output) as mock_run:
        remotes = git_utils.get_remotes("/repo")
        mock_run.assert_called_once_with(
            ["git", "-C", "/repo", "remote", "-v"], check=True, quiet=True
        )
    assert remotes == {
        "OCA": "git@github.com:OCA/edi.git",
        "camptocamp": "git@github.com:camptocamp/edi.git",
    }


# ── fetch_targeted ────────────────────────────────────────────────────────────


def test_fetch_targeted_success():
    with mock.patch("odoo_tools.utils.git.run") as mock_run:
        git_utils.fetch_targeted(
            "/repo", "OCA", "+refs/heads/18.0:refs/remotes/OCA/18.0"
        )
        mock_run.assert_called_once_with(
            [
                "git",
                "-C",
                "/repo",
                "fetch",
                "OCA",
                "+refs/heads/18.0:refs/remotes/OCA/18.0",
            ],
            check=True,
        )


def test_fetch_targeted_warns_on_failure():
    with (
        mock.patch(
            "odoo_tools.utils.git.run",
            side_effect=subprocess.CalledProcessError(1, "git"),
        ),
        mock.patch("odoo_tools.utils.git.ui.echo") as mock_echo,
    ):
        git_utils.fetch_targeted(
            "/repo", "OCA", "+refs/heads/18.0:refs/remotes/OCA/18.0"
        )
        assert mock_echo.called
        assert "WARNING" in mock_echo.call_args[0][0]


# ── setup_submodule_remotes ───────────────────────────────────────────────────


def test_setup_submodule_remotes_adds_those_missing(tmp_path):
    repo = git.Repo.init(tmp_path)
    repo.git.remote("add", "OCA", "git@github.com:OCA/mine.git")
    git_utils.setup_submodule_remotes(
        tmp_path,
        {
            "OCA": "git@github.com:OCA/account-payment.git",
            "camptocamp": "git@github.com:camptocamp/account-payment.git",
        },
    )
    assert git_utils.get_remotes(tmp_path) == {
        # an existing remote is left as it is
        "OCA": "git@github.com:OCA/mine.git",
        "camptocamp": "git@github.com:camptocamp/account-payment.git",
    }


# ── pending_merge_remotes ─────────────────────────────────────────────────────


@pytest.mark.project_setup()
def test_pending_merge_remotes_reads_the_pending_merges_file(project):
    mock_pending_merge_repo_paths("account-closing", src=False)
    assert git_utils.pending_merge_remotes(SUBMODULE) == {
        "OCA": "git@github.com:OCA/account-closing.git",
        "camptocamp": "git@github.com:camptocamp/account-closing.git",
    }


@pytest.mark.project_setup()
def test_pending_merge_remotes_without_a_pending_merges_file(project):
    assert git_utils.pending_merge_remotes(SUBMODULE) == {}


@pytest.mark.project_setup()
def test_pending_merge_remotes_with_its_contents_commented_out(project):
    mock_pending_merge_repo_paths("account-closing", src=False)
    merges_path = Repo("account-closing", path_check=False).abs_merges_path
    # the repository's key, and nothing under it
    key, *contents = merges_path.read_text().strip().splitlines()
    merges_path.write_text("\n".join([key, *(f"# {line}" for line in contents)]))
    assert git_utils.pending_merge_remotes(SUBMODULE) == {}


# ── get_recorded_commit ──────────────────────────────────────────────────────


def test_get_recorded_commit_returns_commit():
    with mock.patch(
        "odoo_tools.utils.git.run", return_value="abc123def456\n"
    ) as mock_run:
        sha = git_utils.get_recorded_commit("odoo/external-src/foo")
        assert sha == "abc123def456"
    # from the index: what `git submodule update` checks out
    mock_run.assert_called_once_with(
        ["git", "rev-parse", "--verify", "--quiet", ":odoo/external-src/foo"],
        cwd=None,
        check=True,
        quiet=True,
    )


def test_get_recorded_commit_returns_none_on_empty():
    with mock.patch("odoo_tools.utils.git.run", return_value=""):
        sha = git_utils.get_recorded_commit("odoo/external-src/foo")
        assert sha is None


def test_get_recorded_commit_returns_none_on_error():
    with mock.patch(
        "odoo_tools.utils.git.run",
        side_effect=subprocess.CalledProcessError(128, "git"),
    ):
        sha = git_utils.get_recorded_commit("odoo/external-src/foo")
        assert sha is None


@pytest.mark.project_setup(git_init=True)
def test_get_recorded_commit_reads_a_staged_bump(project):
    """What `git submodule update` checks out, rather than what HEAD has."""
    repo = git.Repo(root_path())
    repo.git.update_index("--add", "--cacheinfo", f"160000,{'1' * 40},sub")
    repo.git.commit("-m", "add sub")
    repo.git.update_index("--cacheinfo", f"160000,{'2' * 40},sub")
    assert git_utils.get_recorded_commit("sub", cwd=root_path()) == "2" * 40


# ── submodule_update integration ──────────────────────────────────────────────

#: The first submodule declared in the `fake-gitmodules` fixture.
SUBMODULE = "odoo/external-src/account-closing"


@pytest.mark.project_setup(
    manifest=dict(odoo_version="18.0", project_id="1289"),
    proj_version="18.0.1.0.0",
    extra_files=GITMODULES,
)
def test_submodule_update_copies_the_borrowed_commit_after_clone(project, tmp_path):
    """After git submodule update, copy what the submodule borrows of its
    commit."""
    submodule_path = Path("odoo/external-src/account-closing")
    submodule_path.mkdir(parents=True)  # simulate cloned submodule

    mock_fn = MockSubprocessRun(
        [
            {"args": ["git", "submodule", "update", "--", SUBMODULE]},
        ]
    )
    recorded_sha = "deadbeef1234"
    with (
        mock_subprocess(mock_fn),
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository",
            return_value=(None, None),
        ),
        mock.patch(
            "odoo_tools.utils.git.setup_submodule_remotes"
        ) as mock_setup_remotes,
        mock.patch(
            "odoo_tools.utils.git.get_recorded_commit", return_value=recorded_sha
        ),
        mock.patch("odoo_tools.utils.git.copy_borrowed_commit") as mock_copy,
    ):
        git_utils.submodule_update("odoo/external-src/account-closing")

    mock_setup_remotes.assert_called_once()
    mock_copy.assert_called_once_with(build_path(SUBMODULE), recorded_sha, "16.0")


@with_submodules
def test_submodule_update_from_local_objects(project):
    """A commit already in the object store is checked out without fetching,
    and without touching the remotes either."""
    (Path(SUBMODULE) / ".git").mkdir(parents=True)  # simulate cloned submodule
    with (
        mock.patch("odoo_tools.utils.git.run") as mock_run,
        mock.patch("odoo_tools.utils.git.get_recorded_commit", return_value="abc123"),
        mock.patch("odoo_tools.utils.git.commit_exists", return_value=True),
        mock.patch("odoo_tools.utils.git.copy_borrowed_commit") as mock_copy,
        mock.patch("odoo_tools.utils.git.find_autoshare_repository") as mock_find,
        mock.patch("odoo_tools.utils.git.setup_submodule_remotes") as mock_setup,
    ):
        git_utils.submodule_update(SUBMODULE)
    mock_copy.assert_called_once_with(build_path(SUBMODULE), "abc123", "16.0")
    mock_run.assert_called_once_with(
        ["git", "submodule", "update", "--no-fetch", "--", SUBMODULE],
        cwd=root_path(),
        check=True,
    )
    mock_find.assert_not_called()
    mock_setup.assert_not_called()


@with_submodules
def test_submodule_update_fetches_a_commit_not_here(project):
    (Path(SUBMODULE) / ".git").mkdir(parents=True)  # simulate cloned submodule
    with (
        mock.patch("odoo_tools.utils.git.run") as mock_run,
        mock.patch("odoo_tools.utils.git.get_recorded_commit", return_value="abc123"),
        mock.patch("odoo_tools.utils.git.commit_exists", return_value=False),
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository", return_value=(None, None)
        ),
        mock.patch("odoo_tools.utils.git.setup_submodule_remotes") as mock_setup,
    ):
        git_utils.submodule_update(SUBMODULE)
    assert (
        mock.call(
            ["git", "submodule", "update", "--", SUBMODULE],
            cwd=root_path(),
            check=True,
        )
        in mock_run.call_args_list
    )
    mock_setup.assert_called_once()


@pytest.mark.project_setup(git_init=True)
def test_switching_back_needs_no_fetch(project, tmp_path, monkeypatch):
    """A commit no branch reaches any more, recorded by an older project
    commit: going back to it must not fetch."""
    # the submodule's upstream is a local path, which git refuses to clone
    # from as a submodule unless told otherwise
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")
    upstream = tmp_path / "upstream"
    upstream_repo = init_test_repo(upstream, initial_branch="main")
    upstream_repo.git.commit("--allow-empty", "-m", "base")
    upstream_repo.git.checkout("-b", "merge-branch")
    upstream_repo.git.commit("--allow-empty", "-m", "a")
    commit_a = upstream_repo.head.commit.hexsha
    project_repo = git.Repo(root_path())
    # no git-autoshare, and no OCA/company remotes: nothing reaches GitHub
    with (
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository", return_value=(None, None)
        ),
        mock.patch("odoo_tools.utils.git.setup_submodule_remotes"),
    ):
        project_repo.git.commit("--allow-empty", "-m", "init")
        project_repo.git.submodule("add", "-b", "merge-branch", str(upstream), "sub")
        project_repo.git.commit("-m", "A")
        project_commit_a = project_repo.head.commit.hexsha
        git_utils.submodule_update("sub")

        # the merge branch is rebased: commit A is on no branch any more
        upstream_repo.git.checkout("main")
        upstream_repo.git.commit("--allow-empty", "-m", "x")
        upstream_repo.git.checkout("-B", "merge-branch")
        upstream_repo.git.commit("--allow-empty", "-m", "a2")
        sub_repo = git.Repo(Path(root_path()) / "sub")
        sub_repo.git.fetch("--prune")
        sub_repo.git.checkout("origin/merge-branch")
        project_repo.git.add("sub")
        project_repo.git.commit("-m", "B")
        git_utils.submodule_update("sub")
        for branch in sub_repo.branches:
            sub_repo.delete_head(branch, force=True)
        sub_repo.git.reflog("expire", "--expire=now", "--all")
        # from here on, any fetch fails
        sub_repo.git.remote("set-url", "origin", str(tmp_path / "gone"))

        project_repo.git.checkout(project_commit_a)
        # no ref reaches commit A: only being in the object store is left to
        # go by
        git_utils.submodule_update("sub")
    assert sub_repo.head.commit.hexsha == commit_a


# ── get_current_branch ────────────────────────────────────────────────────────


@pytest.mark.project_setup(git_init=True)
@pytest.mark.usefixtures("project")
class TestGetCurrentBranch:
    def test_returns_branch_name(self):
        repo = git.Repo(".")
        repo.create_head("my-feature").checkout()
        assert git_utils.get_current_branch() == "my-feature"


# ── working directory safety ─────────────────────────────────────────────────
#
# These helpers run on submodules from code that may be executed concurrently
# (e.g. the parallel aggregation of `otools-pending clean`), so they must
# target a repository through `cwd=` rather than chdir'ing the whole process.


def test_checkout_runs_in_given_cwd():
    with mock.patch("odoo_tools.utils.git.run") as mock_run, assert_no_chdir():
        git_utils.checkout("14.0", remote="OCA", cwd="/repo")
    assert mock_run.call_args_list == [
        mock.call(["git", "fetch", "OCA", "14.0"], cwd="/repo"),
        mock.call(["git", "checkout", "OCA/14.0"], cwd="/repo"),
    ]


def test_submodule_set_url_runs_in_project_root(project):
    with mock.patch("odoo_tools.utils.git.run") as mock_run, assert_no_chdir():
        git_utils.submodule_set_url("odoo/external-src/edi", "git@github.com:OCA/edi")
    mock_run.assert_called_once_with(
        [
            "git",
            "config",
            "--file=.gitmodules",
            "submodule.odoo/external-src/edi.url",
            "git@github.com:OCA/edi",
        ],
        cwd=root_path(),
        check=True,
    )


def test_set_remote_url_runs_in_submodule(project):
    with mock.patch("odoo_tools.utils.git.run") as mock_run, assert_no_chdir():
        git_utils.set_remote_url("odoo/external-src/edi", "git@github.com:OCA/edi")
    mock_run.assert_called_with(
        ["git", "remote", "set-url", "origin", "git@github.com:OCA/edi"],
        cwd=build_path("odoo/external-src/edi"),
        check=True,
    )


@pytest.mark.parametrize(
    ("helper", "verb"),
    [
        pytest.param(git_utils.sync_submodules, "sync", id="sync"),
        pytest.param(git_utils.register_submodules, "init", id="register"),
    ],
)
def test_the_superproject_commands_take_every_path_at_once(project, helper, verb):
    """One command for the whole set, from the project root.

    They cost the same for thirty paths as for one, so per-submodule they would
    serialise most of the run behind their lock for no reason.
    """
    paths = ["odoo/external-src/edi", "odoo/external-src/web"]
    with mock.patch("odoo_tools.utils.git.run") as mock_run, assert_no_chdir():
        helper(paths)
    mock_run.assert_called_once_with(
        ["git", "submodule", verb, "--", *paths],
        cwd=root_path(),
        check=True,
    )


@pytest.mark.parametrize(
    "helper", [git_utils.sync_submodules, git_utils.register_submodules]
)
def test_the_superproject_commands_do_nothing_for_no_paths(project, helper):
    with mock.patch("odoo_tools.utils.git.run") as mock_run:
        helper([])
    mock_run.assert_not_called()


def test_submodule_add_runs_in_project_root(project):
    submodule = git_utils.SubmoduleInfo(
        path=SUBMODULE,
        url="git@github.com:OCA/account-closing.git",
        branch="16.0",
        exists=False,
        cloned=False,
        name=SUBMODULE,
    )
    with mock.patch("odoo_tools.utils.git.run") as mock_run, assert_no_chdir():
        git_utils.submodule_add(submodule)
    mock_run.assert_called_once_with(
        [
            "git",
            "autoshare-submodule-add",
            "-b",
            "16.0",
            "--force",
            "git@github.com:OCA/account-closing.git",
            SUBMODULE,
        ],
        cwd=root_path(),
        check=True,
    )


@with_submodules
def test_submodule_update_runs_in_project_root(project):
    with (
        mock.patch("odoo_tools.utils.git.run") as mock_run,
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository", return_value=(None, None)
        ),
        assert_no_chdir(),
    ):
        git_utils.submodule_update(SUBMODULE)
    # only reading the recorded commit, and the submodule's own update:
    # registering it is the caller's job, done once for the whole set before
    # any of this runs
    assert mock_run.call_args_list == [
        mock.call(
            ["git", "rev-parse", "--verify", "--quiet", f":{SUBMODULE}"],
            cwd=root_path(),
            check=True,
            quiet=True,
        ),
        mock.call(
            ["git", "submodule", "update", "--", SUBMODULE],
            cwd=root_path(),
            check=True,
        ),
    ]


# ── serialising what the superproject shares ─────────────────────────────────
#
# `.gitmodules`, `.git/config` and `.git/index` belong to the project repository
# rather than to any one submodule, and git fails outright on a lock it cannot
# take. So the commands writing them run one at a time -- and, just as
# importantly, the fetching and cloning around them does not.


def _submodules(count):
    return [
        git_utils.SubmoduleInfo(
            path=f"odoo/external-src/repo{i}",
            url=f"git@github.com:OCA/repo{i}.git",
            branch="16.0",
            exists=False,
            cloned=False,
            name=f"odoo/external-src/repo{i}",
        )
        for i in range(count)
    ]


def test_adding_submodules_never_overlaps(project):
    """`git submodule add` writes .gitmodules, the index and .git/config; two
    at once would make one of them fail on a lock git never waits for."""
    run, state = peak_counter()
    with mock.patch("odoo_tools.utils.git.run", side_effect=run):
        results = ui.run_tasks(
            {
                submodule.path: (
                    lambda progress, submodule=submodule: git_utils.submodule_add(
                        submodule
                    )
                )
                for submodule in _submodules(3)
            },
            max_workers=3,
            console=plain_console(),
        )
    assert all(result.ok for result in results)
    assert state["peak"] == 1


@with_submodules
def test_fetching_the_submodules_themselves_still_overlaps(project):
    """The counterpart, and the one that pins the design: were the clone held
    under the same lock, running several submodules at once would buy nothing
    -- and this barrier would time out instead of clearing."""
    both_in_flight = threading.Barrier(2, timeout=10)

    def run(cmd, **kwargs):
        if cmd[:3] == ["git", "submodule", "update"]:
            both_in_flight.wait()
        return ""

    submodules = list(git_utils.iter_gitmodules())
    assert len(submodules) == 2
    with (
        mock.patch("odoo_tools.utils.git.run", side_effect=run),
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository", return_value=(None, None)
        ),
    ):
        results = ui.run_tasks(
            {
                submodule.path: (
                    lambda progress, submodule=submodule: git_utils.submodule_update(
                        submodule.path, submodule=submodule
                    )
                )
                for submodule in submodules
            },
            max_workers=2,
            console=plain_console(),
        )
    # a BrokenBarrierError would have been captured as a task failure
    assert all(result.ok for result in results), [r.error for r in results]


# ── the git-autoshare cache ──────────────────────────────────────────────────


@with_submodules
def test_a_cache_that_is_already_there_is_left_as_it_is(project, tmp_path):
    cache_dir = tmp_path / "autoshare-cache"
    (cache_dir / "objects").mkdir(parents=True)
    with (
        mock.patch("odoo_tools.utils.git.run") as mock_run,
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository",
            return_value=(None, _make_autoshare_repo(cache_dir)),
        ),
        mock.patch("odoo_tools.utils.git.setup_submodule_remotes"),
        mock.patch("odoo_tools.utils.git.get_recorded_commit", return_value=None),
    ):
        git_utils.submodule_update(SUBMODULE)
    assert not any(
        call.args[0][:2] == ["git", "init"] for call in mock_run.call_args_list
    )


def _upstream_commit(path):
    """A repository with one commit on ``main``, and that commit's sha."""
    repo = init_test_repo(path, initial_branch="main")
    repo.git.commit("--allow-empty", "-m", "base")
    return repo.head.commit.hexsha


def _register_submodule(url, sha, path="sub"):
    """Record ``sha`` for a submodule, as a fresh checkout of the project has
    it: registered, not cloned."""
    root = Path(root_path())
    (root / ".gitmodules").write_text(
        f'[submodule "{path}"]\n\tpath = {path}\n\turl = {url}\n\tbranch = 16.0\n'
    )
    project_repo = git.Repo(root)
    project_repo.git.update_index("--add", "--cacheinfo", f"160000,{sha},{path}")
    project_repo.git.add(".gitmodules")
    project_repo.git.submodule("init")


def _own_objects(repo):
    """How many objects the repository holds itself, alternates aside."""
    stats = dict(line.split(": ") for line in repo.git.count_objects("-v").splitlines())
    return int(stats["count"]) + int(stats["in-pack"])


@pytest.mark.project_setup(
    git_init=True,
    manifest=dict(odoo_version="18.0", project_id="1289"),
    proj_version="18.0.1.0.0",
)
def test_a_commit_in_the_cache_is_cloned_from_it_alone(project, tmp_path):
    """No network, and not one object copied out of the cache."""
    sha = _upstream_commit(tmp_path / "upstream")
    cache_dir = tmp_path / "cache"
    cache = git.Repo.init(cache_dir, bare=True)
    cache.git.fetch(
        str(tmp_path / "upstream"), "main:refs/git-autoshare/OCA/heads/16.0"
    )
    # any fetch from the submodule's url fails
    url = "https://example.invalid/sub.git"
    _register_submodule(url, sha)
    mock_pending_merge_repo_paths("sub", src=False)
    remotes = {
        "OCA": "git@github.com:OCA/sub.git",
        "camptocamp": "git@github.com:camptocamp/sub.git",
    }
    with (
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository",
            return_value=(None, _make_autoshare_repo(cache_dir)),
        ),
        mock.patch("odoo_tools.utils.git.fetch_targeted") as mock_fetch,
    ):
        git_utils.submodule_update("sub")
    mock_fetch.assert_not_called()
    sub = git.Repo(Path(root_path()) / "sub")
    assert sub.head.commit.hexsha == sha
    assert _own_objects(sub) == 0
    # the remotes of the pending-merges file, added and not fetched
    assert git_utils.get_remotes(Path(root_path()) / "sub") == {
        "origin": url,
        **remotes,
    }
    assert not [ref for ref in sub.refs if ref.path.startswith("refs/remotes/OCA")]


@pytest.mark.project_setup(git_init=True)
def test_a_commit_missing_from_the_cache_is_fetched_into_it(
    project, tmp_path, monkeypatch
):
    """Into the cache rather than the submodule, where every new checkout of
    the project would fetch it again."""
    sha = _upstream_commit(tmp_path / "OCA" / "sub.git")
    # the base branch, which the cache gets along with the commit
    git.Repo(tmp_path / "OCA" / "sub.git").git.branch("-m", "16.0")
    cache_dir = tmp_path / "cache"
    cache = git.Repo.init(cache_dir, bare=True)
    # A url standing for the upstream repository: git clones a local path
    # without rewriting it, which would bypass the cache.
    url = "https://example.invalid/OCA/sub.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{tmp_path}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://example.invalid/")
    _register_submodule(url, sha)
    with mock.patch(
        "odoo_tools.utils.git.find_autoshare_repository",
        return_value=(None, _make_autoshare_repo(cache_dir)),
    ):
        git_utils.submodule_update("sub")
    assert cache.git.cat_file("-t", sha) == "commit"
    sub = git.Repo(Path(root_path()) / "sub")
    assert sub.head.commit.hexsha == sha
    assert _own_objects(sub) == 0


@pytest.mark.project_setup(git_init=True)
def test_a_missing_cache_is_created_with_the_commit_and_its_base_branch_alone(
    project, tmp_path, monkeypatch
):
    """Not prefetched: that would fetch every branch of every org, where the
    recorded commit and its base branch are all the checkout needs."""
    upstream_dir = tmp_path / "OCA" / "sub.git"
    sha = _upstream_commit(upstream_dir)
    upstream = git.Repo(upstream_dir)
    upstream.git.branch("-m", "16.0")
    upstream.git.branch("another-branch")
    cache_dir = tmp_path / "never-created"
    autoshare_repo = _make_autoshare_repo(cache_dir)
    # A url standing for the upstream repository: git clones a local path
    # without rewriting it, which would bypass the cache.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{tmp_path}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://example.invalid/")
    _register_submodule("https://example.invalid/OCA/sub.git", sha)
    with mock.patch(
        "odoo_tools.utils.git.find_autoshare_repository",
        return_value=(None, autoshare_repo),
    ):
        git_utils.submodule_update("sub")
    autoshare_repo.prefetch.assert_not_called()
    cache = git.Repo(cache_dir)
    assert cache.bare
    assert cache.git.for_each_ref("--format=%(refname)").split() == [
        "refs/git-autoshare/OCA/heads/16.0"
    ]
    sub = git.Repo(Path(root_path()) / "sub")
    assert sub.head.commit.hexsha == sha
    # all of it borrowed, the base branch reaching it
    assert _own_objects(sub) == 0


@pytest.mark.project_setup(git_init=True)
def test_a_commit_in_the_cache_is_cloned_from_it_with_a_url_changed_locally(
    project, tmp_path
):
    """The cache stands in for the url git clones from, the superproject's
    config, rather than the one .gitmodules has."""
    sha = _upstream_commit(tmp_path / "upstream")
    cache_dir = tmp_path / "cache"
    git.Repo.init(cache_dir, bare=True).git.fetch(str(tmp_path / "upstream"), "main")
    _register_submodule("https://example.invalid/sub.git", sha)
    configured_url = "https://example.invalid/changed/sub.git"
    git.Repo(root_path()).git.config("submodule.sub.url", configured_url)
    with mock.patch(
        "odoo_tools.utils.git.find_autoshare_repository",
        return_value=(None, _make_autoshare_repo(cache_dir)),
    ):
        git_utils.submodule_update("sub")
    sub = git.Repo(Path(root_path()) / "sub")
    assert sub.head.commit.hexsha == sha
    assert sub.remote("origin").url == configured_url


@pytest.mark.project_setup(git_init=True)
def test_a_failed_clone_from_the_cache_falls_back_to_submodule_update(
    project, tmp_path
):
    sha = _upstream_commit(tmp_path / "upstream")
    cache_dir = tmp_path / "cache"
    git.Repo.init(cache_dir, bare=True).git.fetch(str(tmp_path / "upstream"), "main")
    _register_submodule("https://example.invalid/sub.git", sha)
    real_run = git_utils.run

    def run(cmd, *args, **kwargs):
        if "insteadOf" in " ".join(cmd):
            raise subprocess.CalledProcessError(128, cmd)
        if cmd[:3] == ["git", "submodule", "update"]:
            return ""
        return real_run(cmd, *args, **kwargs)

    with (
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository",
            return_value=(None, _make_autoshare_repo(cache_dir)),
        ),
        mock.patch("odoo_tools.utils.git.run", side_effect=run) as mock_run,
    ):
        git_utils.submodule_update("sub")
    assert (
        mock.call(
            ["git", "submodule", "update", "--reference", str(cache_dir), "--", "sub"],
            cwd=root_path(),
            check=True,
        )
        in mock_run.call_args_list
    )


def _cache_with_a_merge_branch_commit(tmp_path):
    """A cache holding a 16.0 base branch, and a commit on top of it that no
    ref of the cache reaches: one from a merge branch, fetched by its sha.

    Returns the cache and that commit's sha.
    """
    upstream = init_test_repo(tmp_path / "upstream", initial_branch="16.0")
    (tmp_path / "upstream" / "base.txt").write_text("base")
    upstream.git.add("base.txt")
    upstream.git.commit("-m", "base")
    upstream.git.checkout("-b", "merge-branch")
    (tmp_path / "upstream" / "pr.txt").write_text("a pull request")
    upstream.git.add("pr.txt")
    upstream.git.commit("-m", "aggregated")
    sha = upstream.head.commit.hexsha
    cache = git.Repo.init(tmp_path / "cache", bare=True)
    cache.git.fetch(
        str(tmp_path / "upstream"),
        "16.0:refs/git-autoshare/OCA/heads/16.0",
        "merge-branch:refs/fetched",
    )
    cache.git.update_ref("-d", "refs/fetched")
    return cache, sha


@pytest.mark.project_setup(git_init=True)
def test_a_borrowed_commit_survives_the_cache_dropping_it(project, tmp_path):
    """The cache's `git gc` drops a commit none of its refs reach: the
    submodule has its own copy of what it does not share with the base
    branch, and the project's `git status` keeps working."""
    cache, sha = _cache_with_a_merge_branch_commit(tmp_path)
    _register_submodule("https://example.invalid/sub.git", sha)
    with mock.patch(
        "odoo_tools.utils.git.find_autoshare_repository",
        return_value=(None, _make_autoshare_repo(cache.git_dir)),
    ):
        git_utils.submodule_update("sub")
    sub = git.Repo(Path(root_path()) / "sub")
    # the commit, its tree and the pull request's file; the base commit and
    # its file stay borrowed
    assert _own_objects(sub) == 3
    # not even the submodule's own `git gc` drops it, while the cache still
    # has it
    sub.git.gc()
    cache.git.gc("--prune=now")
    with pytest.raises(git.GitCommandError):
        cache.git.cat_file("-e", sha)
    assert sub.head.commit.hexsha == sha
    assert len(sub.git.log("--format=%H").splitlines()) == 2
    git.Repo(root_path()).git.status()


@pytest.mark.project_setup(git_init=True)
def test_a_borrowed_commit_is_copied_when_checked_out_from_local_objects(
    project, tmp_path
):
    """Going back to a commit the submodule can already read from the cache
    copies it all the same: it is no safer there."""
    cache, sha = _cache_with_a_merge_branch_commit(tmp_path)
    base_sha = cache.git.rev_parse("refs/git-autoshare/OCA/heads/16.0")
    _register_submodule("https://example.invalid/sub.git", base_sha)
    with mock.patch(
        "odoo_tools.utils.git.find_autoshare_repository",
        return_value=(None, _make_autoshare_repo(cache.git_dir)),
    ):
        git_utils.submodule_update("sub")
    sub = git.Repo(Path(root_path()) / "sub")
    assert _own_objects(sub) == 0  # the base branch: nothing to copy
    git.Repo(root_path()).git.update_index("--cacheinfo", f"160000,{sha},sub")
    with mock.patch("odoo_tools.utils.git.find_autoshare_repository") as mock_find:
        git_utils.submodule_update("sub")
    mock_find.assert_not_called()  # the local path
    assert _own_objects(sub) == 3


@pytest.mark.project_setup(git_init=True)
def test_without_a_base_branch_the_copy_stops_at_another_version_branch(
    project, tmp_path
):
    """With no base branch to stop at, the copy stops at the other version
    branches of the cache, never rewritten, and not at a merge branch, which
    is: one on the commit itself would otherwise leave nothing copied."""
    cache, sha = _cache_with_a_merge_branch_commit(tmp_path)
    base_sha = cache.git.rev_parse("refs/git-autoshare/OCA/heads/16.0")
    cache.git.update_ref("refs/git-autoshare/OCA/heads/17.0", base_sha)
    cache.git.update_ref("-d", "refs/git-autoshare/OCA/heads/16.0")
    cache.git.update_ref("refs/git-autoshare/camptocamp/heads/merge-branch", sha)
    _register_submodule("https://example.invalid/sub.git", sha)
    with (
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository",
            return_value=(None, _make_autoshare_repo(cache.git_dir)),
        ),
        mock.patch("odoo_tools.utils.git.ui.echo") as mock_echo,
    ):
        git_utils.submodule_update("sub")
    sub = git.Repo(Path(root_path()) / "sub")
    assert sub.head.commit.hexsha == sha
    # the commit, its tree and the pull request's file
    assert _own_objects(sub) == 3
    assert any(
        "WARNING" in call.args[0] and "no 16.0 branch" in call.args[0]
        for call in mock_echo.call_args_list
    )


@pytest.mark.project_setup(git_init=True)
def test_every_pack_of_the_copy_is_kept(project, tmp_path):
    """`pack.packSizeLimit` splits the copy into several packs: each is kept
    out of the submodule's own `git gc`."""
    cache, __ = _cache_with_a_merge_branch_commit(tmp_path)
    upstream = git.Repo(tmp_path / "upstream")
    # two files that do not compress, each over half the size limit
    for name in ("a.bin", "b.bin"):
        (tmp_path / "upstream" / name).write_bytes(os.urandom(700 * 1024))
    upstream.git.add("a.bin", "b.bin")
    upstream.git.commit("-m", "large")
    sha = upstream.head.commit.hexsha
    cache.git.fetch(str(tmp_path / "upstream"), "merge-branch:refs/fetched")
    cache.git.update_ref("-d", "refs/fetched")
    cache.git.config("pack.packSizeLimit", "1m")
    _register_submodule("https://example.invalid/sub.git", sha)
    with mock.patch(
        "odoo_tools.utils.git.find_autoshare_repository",
        return_value=(None, _make_autoshare_repo(cache.git_dir)),
    ):
        git_utils.submodule_update("sub")
    pack_dir = Path(git.Repo(Path(root_path()) / "sub").git_dir) / "objects" / "pack"
    packs = {path.stem for path in pack_dir.glob("*.pack")}
    assert len(packs) > 1
    assert {path.stem for path in pack_dir.glob("*.keep")} == packs


@pytest.mark.project_setup(git_init=True)
def test_a_cache_without_refs_has_the_whole_history_copied(project, tmp_path):
    """Nothing of it is safe in a cache that no ref keeps anything of: the
    whole history is copied, and survives the cache's `git gc`."""
    cache, sha = _cache_with_a_merge_branch_commit(tmp_path)
    cache.git.update_ref("-d", "refs/git-autoshare/OCA/heads/16.0")
    _register_submodule("https://example.invalid/sub.git", sha)
    with (
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository",
            return_value=(None, _make_autoshare_repo(cache.git_dir)),
        ),
        mock.patch("odoo_tools.utils.git.ui.echo") as mock_echo,
    ):
        git_utils.submodule_update("sub")
    sub = git.Repo(Path(root_path()) / "sub")
    # both commits, their trees, and both files
    assert _own_objects(sub) == 6
    assert any(
        "WARNING" in call.args[0] and "whole history" in call.args[0]
        for call in mock_echo.call_args_list
    )
    cache.git.gc("--prune=now")
    assert len(sub.git.log("--format=%H").splitlines()) == 2


@pytest.mark.project_setup(git_init=True)
def test_the_base_branch_comes_along_with_a_commit_fetched_into_the_cache(
    project, tmp_path, monkeypatch
):
    """A cache prefetched before its base branch existed, as a new Odoo
    version's: fetching the commit brings the branch too, and the copy stops
    there."""
    upstream_dir = tmp_path / "OCA" / "sub.git"
    upstream = init_test_repo(upstream_dir, initial_branch="16.0")
    (upstream_dir / "base.txt").write_text("base")
    upstream.git.add("base.txt")
    upstream.git.commit("-m", "base")
    base_sha = upstream.head.commit.hexsha
    upstream.git.checkout("-b", "merge-branch")
    (upstream_dir / "pr.txt").write_text("a pull request")
    upstream.git.add("pr.txt")
    upstream.git.commit("-m", "aggregated")
    sha = upstream.head.commit.hexsha
    cache = git.Repo.init(tmp_path / "cache", bare=True)
    # A url standing for the upstream repository: git clones a local path
    # without rewriting it, which would bypass the cache.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{tmp_path}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://example.invalid/")
    _register_submodule("https://example.invalid/OCA/sub.git", sha)
    with mock.patch(
        "odoo_tools.utils.git.find_autoshare_repository",
        return_value=(None, _make_autoshare_repo(cache.git_dir)),
    ):
        git_utils.submodule_update("sub")
    assert cache.git.rev_parse("refs/git-autoshare/OCA/heads/16.0") == base_sha
    sub = git.Repo(Path(root_path()) / "sub")
    assert sub.head.commit.hexsha == sha
    # the commit, its tree and the pull request's file
    assert _own_objects(sub) == 3


@pytest.mark.project_setup(git_init=True)
def test_a_cloned_submodule_takes_a_missing_commit_from_the_cache(project, tmp_path):
    upstream = tmp_path / "upstream"
    _upstream_commit(upstream)
    # cloned without the cache, and so holding objects of its own
    sub_dir = Path(root_path()) / "sub"
    sub = git.Repo.clone_from(str(upstream), sub_dir)
    upstream_repo = git.Repo(upstream)
    upstream_repo.git.commit("--allow-empty", "-m", "next")
    sha = upstream_repo.head.commit.hexsha
    cache_dir = tmp_path / "cache"
    git.Repo.init(cache_dir, bare=True).git.fetch(str(upstream), "main")
    # any fetch from the submodule's url fails
    url = "https://example.invalid/sub.git"
    _register_submodule(url, sha)
    sub.git.remote("set-url", "origin", url)
    with mock.patch(
        "odoo_tools.utils.git.find_autoshare_repository",
        return_value=(None, _make_autoshare_repo(cache_dir)),
    ):
        git_utils.submodule_update("sub")
    assert sub.head.commit.hexsha == sha
    # only for this one command: the submodule keeps its own url
    assert sub.remote("origin").url == url


@with_submodules
def test_a_commit_the_cache_cannot_get_falls_back_to_submodule_update(
    project, tmp_path
):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    with (
        mock.patch("odoo_tools.utils.git.run") as mock_run,
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository",
            return_value=(None, _make_autoshare_repo(cache_dir)),
        ),
        mock.patch("odoo_tools.utils.git.setup_submodule_remotes"),
        mock.patch("odoo_tools.utils.git.get_recorded_commit", return_value="abc123"),
        mock.patch("odoo_tools.utils.git.commit_exists", return_value=False),
        mock.patch("odoo_tools.utils.git.fetch_commit_into_cache", return_value=False),
    ):
        git_utils.submodule_update(SUBMODULE)
    assert (
        mock.call(
            [
                "git",
                "submodule",
                "update",
                "--reference",
                str(cache_dir),
                "--",
                SUBMODULE,
            ],
            cwd=root_path(),
            check=True,
        )
        in mock_run.call_args_list
    )


# ── upgrading to a branch tip ────────────────────────────────────────────────


@with_submodules
def test_submodule_upgrade_fetches_the_branch_by_url(project):
    """Not `git submodule update --remote`, which picks the remote itself.

    It resolves the branch against whichever local remote matches the recorded
    url and does not fetch it, so a remote-tracking ref nobody refreshed
    upgrades the submodule to a commit that old without saying so.
    """
    url = "git@github.com:OCA/account-closing.git"
    with (
        mock.patch("odoo_tools.utils.git.run", return_value="") as mock_run,
        mock.patch("odoo_tools.utils.git.get_submodule_commit", return_value="abc"),
    ):
        git_utils.submodule_upgrade(SUBMODULE, url)
    commands = [call.args[0][3:] for call in mock_run.call_args_list]
    assert commands == [
        ["reset", "--hard", "HEAD"],
        # the branch `.gitmodules` records for it, from the url it records
        ["fetch", url, "16.0"],
        ["checkout", "--detach", "FETCH_HEAD"],
    ]
    assert not any("--remote" in call.args[0] for call in mock_run.call_args_list)


@with_submodules
def test_submodule_upgrade_honours_a_forced_branch(project):
    url = "git@github.com:OCA/account-closing.git"
    with (
        mock.patch("odoo_tools.utils.git.run", return_value="") as mock_run,
        mock.patch("odoo_tools.utils.git.get_submodule_commit", return_value="abc"),
    ):
        git_utils.submodule_upgrade(SUBMODULE, url, branch="17.0")
    assert ["fetch", url, "17.0"] in [
        call.args[0][3:] for call in mock_run.call_args_list
    ]


def test_submodule_upgrade_says_where_the_branch_name_came_from():
    """`fatal: couldn't find remote ref 16.0` says nothing about how the tool
    chose 16.0, nor where to change it."""
    with (
        mock.patch("odoo_tools.utils.git.get_submodule_commit", return_value="abc"),
        mock.patch("odoo_tools.utils.git.build_path", return_value="/repo"),
        mock.patch("odoo_tools.utils.git.run") as mock_run,
    ):
        mock_run.side_effect = [
            "",  # reset --hard
            subprocess.CalledProcessError(128, "git fetch"),
        ]
        with pytest.raises(RuntimeError) as excinfo:
            git_utils.submodule_upgrade(
                "odoo/external-src/edi", "git@github.com:OCA/edi.git", branch="16.0"
            )
    message = str(excinfo.value)
    assert "16.0" in message
    assert "git@github.com:OCA/edi.git" in message
    assert ".gitmodules" in message


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (f"{'a' * 40}\trefs/heads/19.0", "a" * 40),
        # the remote has no such branch
        ("", None),
    ],
)
def test_get_remote_branch_head(output, expected):
    with mock.patch("odoo_tools.utils.git.run", return_value=output) as mock_run:
        sha = git_utils.get_remote_branch_head("git@github.com:odoo/odoo.git", "19.0")
    assert sha == expected
    assert mock_run.call_args.args[0] == [
        "git",
        "ls-remote",
        "git@github.com:odoo/odoo.git",
        "refs/heads/19.0",
    ]

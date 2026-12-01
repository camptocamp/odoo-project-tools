# Copyright 2024 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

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

from .common import (
    GITMODULES,
    MockSubprocessRun,
    assert_no_chdir,
    init_test_repo,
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


# ── _repo_name_from_url ───────────────────────────────────────────────────────


def test_repo_name_from_url_ssh():
    assert (
        git_utils._repo_name_from_url("git@github.com:OCA/account-payment.git")
        == "account-payment"
    )


def test_repo_name_from_url_camptocamp():
    assert (
        git_utils._repo_name_from_url("git@github.com:camptocamp/storage.git")
        == "storage"
    )


def test_repo_name_from_url_trailing_slash():
    assert git_utils._repo_name_from_url("git@github.com:OCA/foo.git/") == "foo"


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
            ["git", "-C", "/repo", "remote", "-v"], check=True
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


def test_setup_submodule_remotes_with_project_id():
    with (
        mock.patch("odoo_tools.utils.git.remote_exists", return_value=False),
        mock.patch("odoo_tools.utils.git.ensure_remote") as mock_ensure,
        mock.patch("odoo_tools.utils.git.fetch_targeted") as mock_fetch,
        mock.patch("odoo_tools.utils.git.remote_repo_exists", return_value=True),
    ):
        git_utils.setup_submodule_remotes(
            "/cache/account-payment",
            "git@github.com:camptocamp/account-payment.git",
            "18.0",
            "1289",
            "camptocamp",
        )
        assert mock_ensure.call_count == 2
        mock_ensure.assert_any_call(
            "/cache/account-payment", "OCA", "git@github.com:OCA/account-payment.git"
        )
        mock_ensure.assert_any_call(
            "/cache/account-payment",
            "camptocamp",
            "git@github.com:camptocamp/account-payment.git",
        )
        assert mock_fetch.call_count == 2
        mock_fetch.assert_any_call(
            "/cache/account-payment",
            "OCA",
            "+refs/heads/18.0:refs/remotes/OCA/18.0",
        )
        mock_fetch.assert_any_call(
            "/cache/account-payment",
            "camptocamp",
            "+refs/heads/merge-branch-1289-*:refs/remotes/camptocamp/merge-branch-1289-*",
        )


def test_setup_submodule_remotes_without_project_id():
    with (
        mock.patch("odoo_tools.utils.git.remote_exists", return_value=False),
        mock.patch("odoo_tools.utils.git.ensure_remote") as mock_ensure,
        mock.patch("odoo_tools.utils.git.fetch_targeted") as mock_fetch,
        mock.patch("odoo_tools.utils.git.remote_repo_exists", return_value=True),
    ):
        git_utils.setup_submodule_remotes(
            "/cache/account-payment",
            "git@github.com:camptocamp/account-payment.git",
            "18.0",
            None,
            "camptocamp",
        )
        # Only OCA should be set up; camptocamp fetch is skipped when project_id is None
        mock_ensure.assert_called_once_with(
            "/cache/account-payment", "OCA", "git@github.com:OCA/account-payment.git"
        )
        mock_fetch.assert_called_once_with(
            "/cache/account-payment",
            "OCA",
            "+refs/heads/18.0:refs/remotes/OCA/18.0",
        )


def test_setup_submodule_remotes_skips_missing_oca():
    """Regression test for #230.

    A non-OCA submodule (e.g. a private ``camptocamp/odoo-tools`` module) has no
    ``OCA/odoo-tools`` counterpart, so the OCA remote must not be added. The
    company remote, which does exist, is still set up.
    """

    def repo_exists(url):
        return not url.startswith("git@github.com:OCA/")

    with (
        mock.patch("odoo_tools.utils.git.remote_exists", return_value=False),
        mock.patch("odoo_tools.utils.git.ensure_remote") as mock_ensure,
        mock.patch("odoo_tools.utils.git.fetch_targeted") as mock_fetch,
        mock.patch("odoo_tools.utils.git.remote_repo_exists", side_effect=repo_exists),
    ):
        git_utils.setup_submodule_remotes(
            "/cache/odoo-tools",
            "git@github.com:camptocamp/odoo-tools.git",
            "18.0",
            "1289",
            "camptocamp",
        )
        # OCA remote must NOT be added (OCA/odoo-tools does not exist)
        mock_ensure.assert_called_once_with(
            "/cache/odoo-tools",
            "camptocamp",
            "git@github.com:camptocamp/odoo-tools.git",
        )
        mock_fetch.assert_called_once_with(
            "/cache/odoo-tools",
            "camptocamp",
            "+refs/heads/merge-branch-1289-*:refs/remotes/camptocamp/merge-branch-1289-*",
        )


def test_setup_submodule_remotes_skips_missing_company_fork():
    """A submodule without a company fork must not get a dangling company remote."""

    def repo_exists(url):
        return url.startswith("git@github.com:OCA/")

    with (
        mock.patch("odoo_tools.utils.git.remote_exists", return_value=False),
        mock.patch("odoo_tools.utils.git.ensure_remote") as mock_ensure,
        mock.patch("odoo_tools.utils.git.fetch_targeted") as mock_fetch,
        mock.patch("odoo_tools.utils.git.remote_repo_exists", side_effect=repo_exists),
    ):
        git_utils.setup_submodule_remotes(
            "/cache/account-payment",
            "git@github.com:OCA/account-payment.git",
            "18.0",
            "1289",
            "camptocamp",
        )
        # Only the OCA remote is set up; the missing company fork is skipped
        mock_ensure.assert_called_once_with(
            "/cache/account-payment", "OCA", "git@github.com:OCA/account-payment.git"
        )
        mock_fetch.assert_called_once_with(
            "/cache/account-payment",
            "OCA",
            "+refs/heads/18.0:refs/remotes/OCA/18.0",
        )


def test_setup_submodule_remotes_skips_probe_when_remote_present():
    """When the remotes are already configured locally, skip the network probe."""
    with (
        mock.patch("odoo_tools.utils.git.remote_exists", return_value=True),
        mock.patch("odoo_tools.utils.git.ensure_remote") as mock_ensure,
        mock.patch("odoo_tools.utils.git.fetch_targeted") as mock_fetch,
        mock.patch("odoo_tools.utils.git.remote_repo_exists") as mock_probe,
    ):
        git_utils.setup_submodule_remotes(
            "/cache/account-payment",
            "git@github.com:camptocamp/account-payment.git",
            "18.0",
            "1289",
            "camptocamp",
        )
        # No network probe when both remotes are already present
        mock_probe.assert_not_called()
        # Both remotes are still (idempotently) ensured and re-fetched
        assert mock_ensure.call_count == 2
        assert mock_fetch.call_count == 2


# ── remote_repo_exists ────────────────────────────────────────────────────────


def test_remote_repo_exists_true():
    git_utils.remote_repo_exists.cache_clear()
    with mock.patch("odoo_tools.utils.git.run") as mock_run:
        assert git_utils.remote_repo_exists("git@github.com:OCA/account-payment.git")
    mock_run.assert_called_once_with(
        ["git", "ls-remote", "git@github.com:OCA/account-payment.git", "HEAD"],
        check=True,
        quiet=True,
    )


def test_remote_repo_exists_false():
    git_utils.remote_repo_exists.cache_clear()
    with mock.patch(
        "odoo_tools.utils.git.run",
        side_effect=subprocess.CalledProcessError(128, "git"),
    ):
        assert not git_utils.remote_repo_exists("git@github.com:OCA/odoo-tools.git")


# ── get_pinned_sha ────────────────────────────────────────────────────────────


def test_get_pinned_sha_returns_commit():
    with mock.patch(
        "odoo_tools.utils.git.run", return_value="abc123def456\n"
    ) as mock_run:
        sha = git_utils.get_pinned_sha("odoo/external-src/foo")
        assert sha == "abc123def456"
    # from the index: what `git submodule update` checks out
    mock_run.assert_called_once_with(
        ["git", "rev-parse", "--verify", "--quiet", ":odoo/external-src/foo"],
        cwd=None,
        check=True,
        quiet=True,
    )


def test_get_pinned_sha_returns_none_on_empty():
    with mock.patch("odoo_tools.utils.git.run", return_value=""):
        sha = git_utils.get_pinned_sha("odoo/external-src/foo")
        assert sha is None


def test_get_pinned_sha_returns_none_on_error():
    with mock.patch(
        "odoo_tools.utils.git.run",
        side_effect=subprocess.CalledProcessError(128, "git"),
    ):
        sha = git_utils.get_pinned_sha("odoo/external-src/foo")
        assert sha is None


@pytest.mark.project_setup(git_init=True)
def test_get_pinned_sha_reads_a_staged_bump(project):
    """What `git submodule update` checks out, rather than what HEAD has."""
    repo = git.Repo(root_path())
    repo.git.update_index("--add", "--cacheinfo", f"160000,{'1' * 40},sub")
    repo.git.commit("-m", "add sub")
    repo.git.update_index("--cacheinfo", f"160000,{'2' * 40},sub")
    assert git_utils.get_pinned_sha("sub", cwd=root_path()) == "2" * 40


# ── pin_submodule_commit ──────────────────────────────────────────────────────


def test_pin_submodule_commit_when_in_store():
    with mock.patch("odoo_tools.utils.git.run") as mock_run:  # cat-file succeeds
        assert git_utils.pin_submodule_commit("/repo", "abc123") is True
    assert mock_run.call_args_list == [
        mock.call(
            ["git", "-C", "/repo", "cat-file", "-e", "abc123^{commit}"],
            check=True,
            quiet=True,
        ),
        mock.call(
            [
                "git",
                "-C",
                "/repo",
                "update-ref",
                "refs/c2c-sync/pinned",
                "abc123",
            ],
            check=True,
        ),
    ]


def test_pin_submodule_commit_not_in_store():
    """The commit isn't there, so there is nothing to point a ref at."""

    def run(cmd, **kwargs):
        if "cat-file" in cmd:
            raise subprocess.CalledProcessError(1, cmd)
        raise AssertionError(f"nothing else should have run: {cmd}")

    with mock.patch("odoo_tools.utils.git.run", side_effect=run):
        assert git_utils.pin_submodule_commit("/repo", "abc123") is False


# ── submodule_update integration ──────────────────────────────────────────────

#: The first submodule declared in the `fake-gitmodules` fixture.
SUBMODULE = "odoo/external-src/account-closing"


@pytest.mark.project_setup(
    manifest=dict(odoo_version="18.0", project_id="1289"),
    proj_version="18.0.1.0.0",
    extra_files=GITMODULES,
)
def test_submodule_update_populates_autoshare_remotes(project, tmp_path):
    """When autoshare cache exists, setup_submodule_remotes is called on it."""
    cache_dir = tmp_path / "autoshare-cache"
    cache_dir.mkdir()
    autoshare_repo = _make_autoshare_repo(cache_dir)

    mock_fn = MockSubprocessRun(
        [
            {
                "args": [
                    "git",
                    "submodule",
                    "update",
                    "--reference",
                    str(cache_dir),
                    "--",
                    SUBMODULE,
                ],
            },
        ]
    )
    with (
        mock_subprocess(mock_fn),
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository",
            return_value=(None, autoshare_repo),
        ),
        mock.patch(
            "odoo_tools.utils.git.setup_submodule_remotes"
        ) as mock_setup_remotes,
        mock.patch("odoo_tools.utils.git.get_pinned_sha", return_value=None),
    ):
        git_utils.submodule_update("odoo/external-src/account-closing")

    # setup_submodule_remotes should have been called for the autoshare cache.
    # The base branch comes from .gitmodules — fake-gitmodules sets it to "16.0".
    mock_setup_remotes.assert_called_once_with(
        str(cache_dir),
        "git@github.com:OCA/account-closing.git",
        "16.0",
        "1289",
        "camptocamp",
    )


@pytest.mark.project_setup(
    manifest=dict(odoo_version="18.0", project_id="1289"),
    proj_version="18.0.1.0.0",
    extra_files=GITMODULES,
)
def test_submodule_update_pins_commit_after_clone(project, tmp_path):
    """After git submodule update, pin the recorded commit in the submodule."""
    submodule_path = Path("odoo/external-src/account-closing")
    submodule_path.mkdir(parents=True)  # simulate cloned submodule

    mock_fn = MockSubprocessRun(
        [
            {"args": ["git", "submodule", "update", "--", SUBMODULE]},
        ]
    )
    pinned_sha = "deadbeef1234"
    with (
        mock_subprocess(mock_fn),
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository",
            return_value=(None, None),
        ),
        mock.patch(
            "odoo_tools.utils.git.setup_submodule_remotes"
        ) as mock_setup_remotes,
        mock.patch("odoo_tools.utils.git.get_pinned_sha", return_value=pinned_sha),
        mock.patch("odoo_tools.utils.git.pin_submodule_commit") as mock_pin,
    ):
        git_utils.submodule_update("odoo/external-src/account-closing")

    mock_setup_remotes.assert_called_once()
    mock_pin.assert_called_once()
    call_args = mock_pin.call_args[0]
    assert call_args[1] == pinned_sha


@with_submodules
def test_submodule_update_from_local_objects(project):
    """A commit already in the object store is checked out without fetching,
    and without touching the remotes either."""
    (Path(SUBMODULE) / ".git").mkdir(parents=True)  # simulate cloned submodule
    with (
        mock.patch("odoo_tools.utils.git.run") as mock_run,
        mock.patch("odoo_tools.utils.git.get_pinned_sha", return_value="abc123"),
        mock.patch("odoo_tools.utils.git.commit_exists", return_value=True),
        mock.patch("odoo_tools.utils.git.pin_submodule_commit") as mock_pin,
        mock.patch("odoo_tools.utils.git.find_autoshare_repository") as mock_find,
        mock.patch("odoo_tools.utils.git.setup_submodule_remotes") as mock_setup,
    ):
        git_utils.submodule_update(SUBMODULE)
    mock_pin.assert_called_once_with(Path(build_path(SUBMODULE)), "abc123")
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
        mock.patch("odoo_tools.utils.git.get_pinned_sha", return_value="abc123"),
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
        # the pin holds the commit checked out last: only being in the object
        # store is left to go by
        assert sub_repo.git.rev_parse("refs/c2c-sync/pinned") != commit_a
        git_utils.submodule_update("sub")
    assert sub_repo.head.commit.hexsha == commit_a
    assert sub_repo.git.rev_parse("refs/c2c-sync/pinned") == commit_a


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
        SUBMODULE, "git@github.com:OCA/account-closing.git", "16.0", False, False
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
    # only the submodule's own update: registering it is the caller's job, done
    # once for the whole set before any of this runs
    mock_run.assert_called_once_with(
        ["git", "submodule", "update", "--", SUBMODULE], cwd=root_path(), check=True
    )


# ── serialising what the superproject shares ─────────────────────────────────
#
# `.gitmodules`, `.git/config` and `.git/index` belong to the project repository
# rather than to any one submodule, and git fails outright on a lock it cannot
# take. So the commands writing them run one at a time -- and, just as
# importantly, the fetching and cloning around them does not.


def _submodules(count):
    return [
        git_utils.SubmoduleInfo(
            f"odoo/external-src/repo{i}",
            f"git@github.com:OCA/repo{i}.git",
            "16.0",
            False,
            False,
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
def test_the_autoshare_cache_is_prefetched_as_a_command(project, tmp_path):
    """AutoshareRepository.prefetch() would print and run git on our own file
    descriptors, which no capture can reach."""
    autoshare_repo = _make_autoshare_repo(tmp_path / "never-created")
    with (
        mock.patch("odoo_tools.utils.git.run") as mock_run,
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository",
            return_value=(None, autoshare_repo),
        ),
        mock.patch("odoo_tools.utils.git.setup_submodule_remotes"),
        mock.patch("odoo_tools.utils.git.get_pinned_sha", return_value=None),
    ):
        git_utils.submodule_update(SUBMODULE)
    autoshare_repo.prefetch.assert_not_called()
    assert (
        mock.call(
            [
                "git",
                "autoshare-prefetch",
                "-q",
                "git@github.com:OCA/account-closing.git",
            ],
            check=True,
        )
        in mock_run.call_args_list
    )


@with_submodules
def test_a_cache_that_is_already_there_is_not_prefetched(project, tmp_path):
    cache_dir = tmp_path / "autoshare-cache"
    cache_dir.mkdir()
    with (
        mock.patch("odoo_tools.utils.git.run") as mock_run,
        mock.patch(
            "odoo_tools.utils.git.find_autoshare_repository",
            return_value=(None, _make_autoshare_repo(cache_dir)),
        ),
        mock.patch("odoo_tools.utils.git.setup_submodule_remotes"),
        mock.patch("odoo_tools.utils.git.get_pinned_sha", return_value=None),
    ):
        git_utils.submodule_update(SUBMODULE)
    assert not any(
        "autoshare-prefetch" in call.args[0] for call in mock_run.call_args_list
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

# Copyright 2023 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

import os
import re
import subprocess
from functools import cache
from pathlib import Path

from . import git, ui
from .os_exec import Command, has_exec, run
from .proj import get_project_id

RE_GH_REMOTE_URL = re.compile(
    r"^(?:https?://github\.com/|git@github\.com:)"
    r"(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?$"
)


@cache
def get_token() -> str | None:
    """Return a GitHub token to authenticate API requests, if one is available.

    ``GITHUB_TOKEN`` wins when set, then ``GH_TOKEN`` (the GitHub CLI's own
    variable). Otherwise, the token of the GitHub CLI
    (``gh auth token``) is used, if ``gh`` is installed and logged in.
    """
    return (
        os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
        or _get_gh_cli_token()
    )


def _get_gh_cli_token() -> str | None:
    if not has_exec("gh"):
        return None
    # A non-zero exit means gh isn't logged in: an answer, not a failure.
    result = Command(["gh", "auth", "token", "--hostname", "github.com"]).run(
        quiet=True
    )
    if result.returncode:
        return None
    return result.stdout.strip() or None


def warn_missing_token():
    """Warn (on stderr) when no GitHub token is available.

    Unauthenticated GitHub API requests share a low rate limit and quickly
    start failing; commands that hit the API should call this up front.
    """
    if not get_token():
        ui.warn(
            "No GitHub token found (set GITHUB_TOKEN or log in with `gh auth login`); "
            "GitHub API requests are unauthenticated and may hit rate limits."
        )


def parse_remote_url(url: str) -> tuple[str, str]:
    """Parse a github remote URL and return ``(owner, repo)``.

    Supports both ``git@github.com:OWNER/repo.git`` and
    ``https://github.com/OWNER/repo`` forms (the ``.git`` suffix is
    optional).

    :raises ValueError: when ``url`` is empty or does not match a github
        remote URL.
    """
    if not url:
        raise ValueError("empty remote URL")
    match = RE_GH_REMOTE_URL.match(str(url))
    if not match:
        raise ValueError(f"Invalid github remote URL: {url}")
    return match.group("owner"), match.group("repo")


def parse_github_url(entity_spec):
    # "entity" is either a PR, commit or a branch
    # TODO: input validation

    # check if it's in a custom pull format // nmspc/repo#pull
    custom_parts = re.match(r"([\w-]+)/([\w-]+)#(\d+)", entity_spec)
    if custom_parts:
        entity_type = "pull"
        upstream, repo_name, entity_id = custom_parts.groups()
    else:
        # this is meant to be an web link then
        # Example:
        # https://github.com/namespace/repo/pull/1234/files#diff-deadbeef
        # parts 0, 1 and 2  /    p3   / p4 / p5 / p6 | part to trim
        #                    ========= ==== ==== ====
        # as we're not interested in parts 7 and beyond, we're just trimming it
        # this is done to allow passing link w/ trailing garbage to this task
        try:
            upstream, repo_name, entity_type, entity_id = entity_spec.split("/")[3:7]
        except ValueError:
            msg = (
                f"Could not parse: {entity_spec}.\n"
                "Accept formats are either:\n"
                "* Full PR URL: https://github.com/user/repo/pull/1234/files#diff-deadbeef\n"
                "* Short PR ref: user/repo#pull-request-id"
                "* Cherry-pick URL: https://github.com/user/repo/[tree]/<commit SHA>"
            )
            raise ValueError(msg) from None

    # GitHub owners are case-insensitive, but pending-merges files and the
    # checks on them use one spelling: ``OCA`` and ``odoo``
    if upstream.lower() == "oca":
        upstream = "OCA"
    elif upstream.lower() == "odoo":
        upstream = "odoo"

    # A ``.patch`` pull request URL points to the same PR, applied as a patch
    is_patch = entity_type == "pull" and entity_id.endswith(".patch")
    if is_patch:
        entity_id = entity_id.removesuffix(".patch")

    return {
        "upstream": upstream,
        "repo_name": repo_name,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "is_patch": is_patch,
    }


def get_current_rebase_branch():
    current_branch = None
    for rebase_file in ("rebase-merge", "rebase-apply"):
        # in case of rebase, the ref of the branch is in one of these
        # directories, in a file named "head-name"
        rebase_dir = run(f"git rev-parse --git-path {rebase_file}")
        rebase_dir = Path(rebase_dir)
        rebase_head_name = rebase_dir / "head-name"
        if rebase_head_name.exists():
            head_name = (rebase_dir / "head-name").read_text().strip()
            current_branch = head_name.replace("refs/heads/", "")
            break
    return current_branch


def get_target_branch(target_branch=None):
    """Gets the branch to push on and checks if we're overriding something.

    If target_branch is given only checks for the override.
    Otherwise create the branch name and check for the override.
    """
    current_branch = get_current_rebase_branch()
    if not current_branch:
        current_branch = git.get_current_branch()
    project_id = get_project_id()
    if not target_branch:
        commit = run("git rev-parse HEAD")[:8]
        target_branch = f"merge-branch-{project_id}-{current_branch}-{commit}"
    if current_branch == "master" or re.match(r"\d{1,2}.\d", target_branch):
        ui.ask_or_abort(
            f"You are on branch {current_branch}."
            f" Please confirm override of target branch {target_branch}"
        )
    return target_branch


def check_git_diff():
    """Check whether the working tree has staged or unstaged changes.

    Returns True if there are uncommitted changes, False otherwise.
    Git uses exit code 1 to signal differences; other non-zero codes
    (e.g. 128 when not in a git repository) are treated as no diff.
    """
    unstaged = subprocess.run(
        ["git", "diff", "--quiet", "--exit-code"],
        capture_output=True,
    )
    staged = subprocess.run(
        ["git", "diff", "--cached", "--quiet", "--exit-code"],
        capture_output=True,
    )
    return unstaged.returncode == 1 or staged.returncode == 1

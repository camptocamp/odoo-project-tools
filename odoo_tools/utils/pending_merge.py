# Copyright 2017 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

import logging
import re
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import click
import requests
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import MarkedYAMLError

from ..exceptions import InvalidMergesFile, PathNotFound
from ..utils.misc import get_docker_image_commit_hashes
from . import aggregation_failure as af
from . import gh, git, ui
from .config import config
from .os_exec import run
from .path import build_path
from .proj import get_project_id, get_project_manifest_key
from .yaml import (
    append_seq_item_with_comments,
    insert_seq_items_with_comments,
    remove_seq_item_with_comments,
    sequence_item_indent,
    yaml_dump,
    yaml_load,
)

logger = logging.getLogger(__name__)

#: A base merge ref that is a commit rather than a branch.
PINNED_REF_RE = re.compile(r"^[0-9a-f]{7,40}$", re.IGNORECASE)


@dataclass(kw_only=True)
class PendingPR:
    """A pending-merge pull request, derived from the local merges file.

    The fields below ``is_patch`` are populated by
    :meth:`enrich_with_github`; until then ``state`` is ``None``.
    """

    _repo: "Repo"
    owner: str
    pr: int
    is_patch: bool
    # The item of the merges file this pull request comes from: a ``merges``
    # line, or a ``shell_command_after`` line when ``is_patch``.
    line: str
    # GitHub repo name; can differ from the local submodule directory name
    # (``self._repo.name``). Defaults to it when unspecified.
    repo: str | None = None
    # Filled in by enrich_with_github(); ``state is None`` means not yet enriched.
    state: str | None = None
    merged: bool = False
    labels: list[str] = field(default_factory=list)
    number: int | None = None
    title: str | None = None
    updated_at: str | None = None

    def __post_init__(self):
        if self.repo is None:
            self.repo = self._repo.name

    @property
    def shortcut(self) -> str:
        return f"{self.owner}/{self.repo}#{self.pr}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/pull/{self.pr}"

    @property
    def is_enriched(self) -> bool:
        return self.state is not None

    def to_dict(self) -> dict:
        """Return a JSON-friendly dict (with computed properties)."""
        return {
            "repo": self.repo,
            "owner": self.owner,
            "pr": self.pr,
            "is_patch": self.is_patch,
            "state": self.state,
            "merged": self.merged,
            "labels": self.labels,
            "number": self.number,
            "title": self.title,
            "updated_at": self.updated_at,
            "shortcut": self.shortcut,
            "url": self.url,
        }

    def remove_from_merges_file(self) -> None:
        """Drop this pull request from its repo's pending-merges file."""
        key = "shell_command_after" if self.is_patch else "merges"
        self._repo.remove_merges_file_item(key, self.line)

    def enrich_with_github(self) -> None:
        """Fetch the PR's GitHub state and update this instance in place.

        Raises ``requests.RequestException`` (e.g. ``HTTPError`` on a rate-limit
        403, or a timeout/connection error) on failure; callers are expected to
        catch and decide how to surface it.
        """
        data = self._repo.api_get(
            f"/pulls/{self.pr}", upstream=self.owner, repo=self.repo
        )
        self.state = data.get("state") or ""
        self.merged = bool(data.get("merged"))
        self.labels = [label["name"] for label in data.get("labels") or []]
        self.number = data.get("number")
        self.title = data.get("title")
        self.updated_at = data.get("updated_at")


#: Guards the read-modify-write of a pending-merges file. Dropping a pull
#: request loads the whole document, edits it and writes it back, so two of
#: them at once lose one of the two edits -- and several pull requests of one
#: submodule are checked at the same time.
_merges_file_lock = threading.Lock()


class Repo:
    """Handle checked out repositories and their pending merges."""

    def __init__(self, name_or_path, path_check=True):
        self.template_version = config.template_version or 1
        self.company_git_remote = config.company_git_remote
        self.odoo_src_rel_path = config.odoo_src_rel_path
        self.ext_src_rel_path = config.ext_src_rel_path
        self.pending_merge_rel_path = config.pending_merge_rel_path
        self.pending_merge_abs_path = build_path(self.pending_merge_rel_path)
        self.path = self.make_repo_path(name_or_path)
        self.abs_path = build_path(self.path)
        # ensure that given submodule is a mature submodule
        self.abs_merges_path = self.make_repo_merges_path(self.path)
        self.merges_path = self.make_repo_merges_path(self.path, relative=True)
        if path_check:
            self._check_paths()
        self.name = self._safe_repo_name(name_or_path)

    def _check_paths(self):
        if not (self.abs_path / ".git").exists():
            raise PathNotFound(
                "GIT CONFIG NOT FOUND. "
                f"{self.abs_path} does not look like a mature repository. "
                "Aborting."
            )
        if not self.abs_merges_path.exists():
            raise PathNotFound(f"MERGES PATH NOT FOUND `{self.abs_merges_path}'.")

    @staticmethod
    def _safe_repo_name(name_or_path):
        name = Path(name_or_path).name
        # GitHub repo names are case-insensitive (eg. ``OCA/OCB``): spell the
        # ones holding Odoo's sources (and the v1 ``src`` submodule) in
        # lowercase, as every check against them expects
        if name.lower() in ("odoo", "ocb", "src", "enterprise"):
            return name.lower()
        return name

    def make_repo_path(self, name_or_path):
        """Return a submodule path by a submodule name."""
        submodule_name = self._safe_repo_name(name_or_path)
        if self.template_version == 1 and submodule_name in ("odoo", "ocb", "src"):
            return self.odoo_src_rel_path
        # TODO: proj_tmpl_ver=2 is deprecated
        elif self.template_version == 2 and submodule_name in ("odoo", "enterprise"):
            return self.odoo_src_rel_path / submodule_name
        return self._find_submodule_path(submodule_name) or (
            self.ext_src_rel_path / submodule_name
        )

    def _find_submodule_path(self, submodule_name):
        """Return the path of the external submodule named ``submodule_name``.

        GitHub repo names are case-insensitive, but the submodule directory is
        spelled one way (eg. ``OCA/Server-Tools`` lives in ``server-tools``):
        ``.gitmodules`` tells which.
        """
        for path in git.iter_gitmodules_paths():
            if (
                path.parent == self.ext_src_rel_path
                and path.name.lower() == submodule_name.lower()
            ):
                return path
        return None

    def make_repo_merges_path(self, path, relative=False):
        """Return the pending-merges file of the submodule at ``path``."""
        base_path = self.pending_merge_abs_path
        if relative:
            base_path = self.pending_merge_rel_path
        return (base_path / Path(path).name).with_suffix(".yml")

    @classmethod
    def repositories_from_pending_folder(cls, path=None, path_check=True):
        pending_merge_abs_path = build_path(config.pending_merge_rel_path)
        path = Path(path or pending_merge_abs_path)
        return [cls(pth.stem, path_check=path_check) for pth in path.rglob("*.yml")]

    def has_pending_merges(self):
        # either empty or commented out
        return bool(self.abs_merges_path.exists() and self.merges_config())

    def has_any_pr_left(self):
        if not self.has_pending_merges():
            return False
        config = self.merges_config()
        pr_refs = any("pull" in x for x in config.get("merges", []))
        # a commit patch is a pending change too, not only a pull request patch
        has_patches = bool(config.get("shell_command_after"))
        return pr_refs or has_patches

    def load_merges_file(self):
        """Return the whole merges file, parsed.

        :raises InvalidMergesFile: if it does not parse, naming the line and
            column where it breaks -- gitaggregate would only crash with a
            traceback, saying neither.
        """
        try:
            return yaml_load(self.abs_merges_path.read_text())
        except MarkedYAMLError as exc:
            where = ""
            if mark := exc.problem_mark or exc.context_mark:
                where = f":{mark.line + 1}:{mark.column + 1}"
            problem = exc.problem or exc.context or "invalid YAML"
            raise InvalidMergesFile(f"{self.merges_path}{where}: {problem}") from exc

    def merges_config(self):
        data = self.load_merges_file() or {}
        # FIXME: this should be relative
        # to the position of the pending merge folder
        repo_relpath = ".." / self.path
        return data.get(repo_relpath.as_posix(), {})

    def remotes(self) -> dict[str, str]:
        """The remotes the pending-merges file declares, by name."""
        if not self.abs_merges_path.exists():
            return {}
        # A file whose contents are commented out has no config at all.
        return dict((self.merges_config() or {}).get("remotes") or {})

    def update_merges_config(self, config):
        # get former config if any
        if self.abs_merges_path.exists():
            data = self.load_merges_file()
        else:
            data = {}
        data[(".." / self.path).as_posix()] = config
        with self.abs_merges_path.open("w") as fobj:
            yaml_dump(data, fobj)

    def api_url(self, upstream=None, repo=None):
        return f"https://api.github.com/repos/{upstream or self.company_git_remote}/{repo or self.name}"

    def api_get(self, path="", upstream=None, repo=None) -> dict:
        """Get ``path`` (eg. ``/pulls/1234``) under this repo's GitHub API
        endpoint and return the decoded JSON.

        Raises ``requests.RequestException`` (eg. ``HTTPError`` on a missing PR
        or a rate-limit 403, or a timeout/connection error) on failure; callers
        are expected to catch and decide how to surface it.
        """
        headers = {}
        if token := gh.get_token():
            headers["Authorization"] = f"token {token}"
        response = requests.get(
            self.api_url(upstream=upstream, repo=repo) + path,
            headers=headers,
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    def ssh_url(self, namespace=None):
        namespace = namespace or self.company_git_remote
        return self.build_ssh_url(namespace, self.name)

    @classmethod
    def build_ssh_url(cls, namespace, repo_name):
        return f"git@github.com:{namespace}/{repo_name}.git"

    def generate_pending_merges_file_template(self, upstream):
        """Create git-aggregator config for current repo"""
        # could be that this is the first PM ever added to this project
        self.pending_merge_abs_path.mkdir(parents=True, exist_ok=True)

        oca_ocb_remote = False
        # TODO: proj_tmpl_ver=2 is deprecated (v1 has OCA/OCB handling below)
        if (
            self.template_version == 1
            and upstream == "odoo"
            and self.path == self.odoo_src_rel_path
        ):
            oca_ocb_remote = not ui.ask_confirmation(
                "Use odoo:odoo instead of OCA/OCB?"
            )

        remote_upstream_url = self.ssh_url(upstream)
        remote_company_url = self.ssh_url()
        odoo_version = get_project_manifest_key("odoo_version")
        remotes = CommentedMap()
        remotes.insert(0, upstream, remote_upstream_url)

        if oca_ocb_remote:
            # use the oca remote as base even if we are adding an
            # odoo/odoo#123 pull request
            remotes.insert(0, "oca", self.build_ssh_url("OCA", "OCB"))

        if upstream != self.company_git_remote:
            # if origin is not the same: add company's one
            remotes.insert(0, self.company_git_remote, remote_company_url)
        config = CommentedMap()
        config.insert(0, "remotes", remotes)

        base_merge = f"{upstream} {odoo_version}"
        if self.template_version == 1:
            if oca_ocb_remote:
                base_merge = "{} {}".format("oca", odoo_version)
        # TODO: proj_tmpl_ver=2 is deprecated
        elif self.template_version == 2:
            if self.name in ("odoo", "enterprise"):
                odoo_hash, enterprise_hash = get_docker_image_commit_hashes()
                hashes = {"odoo": odoo_hash, "enterprise": enterprise_hash}
                base_merge = f"{upstream} {hashes[self.name]}"

        config.insert(2, "merges", CommentedSeq([base_merge]))
        self.update_merges_config(config)
        git.submodule_set_url(self.path, remote_company_url)

    def update_pending_merges_file_base_merge(self, skip_questions: bool = False):
        """Checks that the base merge for an odoo/enterprise repository us up-to-date"""
        # TODO: proj_tmpl_ver=2 is deprecated (this method is v2-only)
        if self.template_version == 1:
            return
        if self.name not in ("odoo", "enterprise"):
            return
        if not self.has_pending_merges():
            return
        # Get the image commit hashes
        odoo_hash, enterprise_hash = get_docker_image_commit_hashes()
        hashes = {"odoo": odoo_hash, "enterprise": enterprise_hash}
        # Get the pending merge base merge reference
        config = self.merges_config()
        base_merge = config["merges"][0]
        upstream, ref = base_merge.split()
        # Check if the base merge is up-to-date
        if upstream == "odoo" and ref == hashes[self.name]:
            return
        # Ask confirmation is required
        if not skip_questions and not ui.ask_confirmation(
            f"The base merge for {self.name} ({base_merge}) is not up-to-date.\n"
            f"The base image current hash is {hashes[self.name]}.\n"
            f"Do you want to update it?",
            default=True,
        ):
            return
        # Update it
        config["merges"][0] = f"{upstream} {hashes[self.name]}"
        self.update_merges_config(config)

    def _default_add_pull_request_as_patch(self):
        """Whether pull requests on this repository are applied as patches by default.

        An odoo/odoo pull request is usually a small fix on a branch that is
        not based on the pinned Odoo commit: merging that branch would bring in
        unrelated history and conflicts, applying its commits does not.
        """
        return self.path == self.odoo_src_rel_path and self.name == "odoo"

    def base_merge(self) -> tuple[str, str] | None:
        """Return the base merge as ``(remote, ref)``.

        The base merge is the first ``merges`` entry, the ref the consolidation
        branch is built on (e.g. ``OCA 19.0``).
        """
        if not self.abs_merges_path.exists():
            return None
        base_merge = next(iter(self.merges_config().get("merges") or []), None)
        parts = str(base_merge).split() if base_merge else []
        if len(parts) != 2:
            return None
        remote, ref = parts
        return remote, ref

    def pinned_base(self) -> str | None:
        """Return the commit the base merge is pinned to, if it is one.

        The base merge usually follows a branch (``OCA 19.0``), which every
        aggregation takes at its latest commit; pinned to a commit instead
        (``odoo 4f3a9c1...``), aggregating again rebuilds on the same one.

        Template v2 pins odoo and enterprise to the commits of the base Docker
        image, which :meth:`update_pending_merges_file_base_merge` keeps in
        line: those are not reported here.
        """
        # TODO: proj_tmpl_ver=2 is deprecated
        if self.template_version == 2 and self.name.lower() in ("odoo", "enterprise"):
            return None
        base_merge = self.base_merge()
        if not base_merge or not PINNED_REF_RE.match(base_merge[1]):
            return None
        # Lowercase, as git spells the commits it reports.
        return base_merge[1].lower()

    def get_base_branch_head(self, branch: str) -> str | None:
        """Return the commit ``branch`` points to on the base merge's remote.

        :return: the full sha, or None when the remote has no such branch.
        :raises ValueError: when there is no base merge, or its remote is not
            declared in the merges file.
        :raises subprocess.CalledProcessError: when the remote can't be reached.
        """
        base_merge = self.base_merge()
        if not base_merge:
            raise ValueError(f"No base merge found in {self.abs_merges_path}")
        remote = base_merge[0]
        url = (self.merges_config().get("remotes") or {}).get(remote)
        if not url:
            raise ValueError(f"Remote {remote} is not declared in {self.merges_path}")
        return git.get_remote_branch_head(url, branch)

    def set_base_ref(self, ref: str) -> None:
        """Point the base merge at ``ref``, on the remote it already uses."""
        base_merge = self.base_merge()
        if not base_merge:
            raise ValueError(f"No base merge found in {self.abs_merges_path}")
        remote, _ref = base_merge
        config = self.merges_config()
        config["merges"][0] = f"{remote} {ref}"
        self.update_merges_config(config)

    def add_pending_pull_request(self, upstream, pull_id, patch=False):
        """Add a pending pull request"""
        # TODO: proj_tmpl_ver=2 is deprecated
        if self.template_version == 2 and self.name in ("odoo", "enterprise"):
            ui.exit_msg(
                "Sorry, adding a pending Pull Request to Odoo repositories is not "
                "supported. Please add a pending commit instead."
            )
        if existing := self._find_pending_pull_requests(upstream, pull_id):
            if any(pull.is_patch == patch for pull in existing):
                ui.echo(f"{existing[0].shortcut} is already in {self.abs_merges_path}")
                return True
            current, requested = ("merge", "patch") if patch else ("patch", "merge")
            ui.ask_or_abort(
                f"{existing[0].shortcut} is already added as a {current}"
                f" in {self.abs_merges_path}. Switch it to a {requested}?"
            )
        if patch:
            self._add_pending_pull_request_patch(upstream, pull_id)
        else:
            self._add_pending_pull_request(upstream, pull_id)
        # The entries of the other mode go only once the new one is in, so
        # that aborting while adding it does not lose the pull request.
        for pull in existing:
            pull.remove_from_merges_file()
        return True

    def _prepare_pending_pull_request_comment_lines(
        self, upstream, pull_id
    ) -> list[str]:
        """Return the comment lines describing a pending pull request.

        The PR title and URL are fetched from GitHub to be written on the
        comment lines above the pending merge entry. The same call validates
        that the PR targets the project's major version; when it fails we
        simply skip the comment (and the branch validation).
        """
        try:
            data = self.api_get(f"/pulls/{pull_id}", upstream=upstream)
        except requests.RequestException as exc:
            ui.echo(
                f"Github API call failed ({exc}): skipping target branch validation."
            )
            return []
        base_branch = data.get("base", {}).get("ref")
        if base_branch and base_branch != get_project_manifest_key("odoo_version"):
            ui.ask_or_abort(
                "Requested PR targets branch different from"
                " current project's major version. Proceed?"
            )
        comment = []
        if title := data.get("title"):
            comment.append(title)
        if pr_url := data.get("html_url"):
            comment.append(pr_url)
        return comment

    def _add_pending_pull_request(self, upstream, pull_id):
        conf = self.merges_config()
        pending_mrg_line = f"{upstream} refs/pull/{pull_id}/head"
        comment = self._prepare_pending_pull_request_comment_lines(upstream, pull_id)

        known_remotes = conf["remotes"]
        if upstream not in known_remotes:
            known_remotes.insert(0, upstream, self.ssh_url(upstream))
        # Append the new pending merge at the end of the list, keeping the
        # comment blocks of the existing entries anchored to them, and aligning
        # the new comment with the merge items.
        append_seq_item_with_comments(
            conf["merges"],
            pending_mrg_line,
            comment=comment,
            comment_indent=sequence_item_indent(),
        )
        self.update_merges_config(conf)
        return True

    def _add_pending_pull_request_patch(self, upstream, pull_id):
        conf = self.merges_config()
        patch_url = f"https://github.com/{upstream}/{self.name}/pull/{pull_id}.patch"
        line = f"curl -sSL {patch_url} | git am -3 --keep-non-patch --exclude '*requirements.txt'"
        patches = conf.get("shell_command_after") or CommentedSeq()
        comment = self._prepare_pending_pull_request_comment_lines(upstream, pull_id)

        # Append the new patch at the end of the list, keeping the comment
        # blocks of the existing entries anchored to them, and aligning the new
        # comment with the shell command items.
        append_seq_item_with_comments(
            patches,
            line,
            comment=comment,
            comment_indent=sequence_item_indent(),
        )
        conf["shell_command_after"] = patches
        self.update_merges_config(conf)
        ui.echo(f"📋 patch {patch_url} has been added")
        return True

    def _get_pending_commit_lines(self, upstream: str, commit_sha: str):
        """Return the lines to add to the merges file for a given commit."""
        if self.template_version == 1:
            return [
                f"git fetch {upstream} {commit_sha}",
                f'git am "$(git format-patch -1 {commit_sha} -o ../patches)"',
            ]
        # TODO: proj_tmpl_ver=2 is deprecated
        if self.name in ("odoo", "enterprise"):
            # For Odoo repositories, we store the patch in a subdirectory
            # This patch will be applied when the image is built.
            patch_dir = f"../../patches/{self.name}"
            return [
                f"git fetch {upstream} {commit_sha}",
                f'git am "$(git format-patch -1 {commit_sha} -o {patch_dir})"',
            ]
        else:
            # For external repositories, we just cherry-pick the commit,
            # as we don't need to store the patch file.
            return [
                f"git fetch {upstream} {commit_sha}",
                f"git cherry-pick {commit_sha}",
            ]

    def add_pending_commit(self, upstream, commit_sha, skip_questions=True):
        conf = self.merges_config()
        # TODO search in local git history for full hash
        if len(commit_sha) < 40:
            ui.ask_or_abort(
                "You are about to add a patch referenced by a short commit SHA.\n"
                "It's recommended to use fully qualified 40-digit hashes though.\n"
                "Continue?"
            )
        fetch_commit_line, pending_mrg_line = self._get_pending_commit_lines(
            upstream, commit_sha
        )

        if pending_mrg_line in conf.get("shell_command_after", {}):
            ui.echo(
                f"Requested pending merge is mentioned in {self.abs_merges_path} already"
            )
            return True
        if "shell_command_after" not in conf:
            conf["shell_command_after"] = CommentedSeq()

        # TODO propose a default comment format
        comment = ""
        if not skip_questions:
            comment = ui.ask_question(
                "Comment? (would appear just above new pending merge, optional)",
                default="",
                show_default=False,
            )
        conf["shell_command_after"].extend([fetch_commit_line, pending_mrg_line])
        # Add a comment in the list of shell commands
        if comment:
            pos = conf["shell_command_after"].index(fetch_commit_line)
            conf["shell_command_after"].yaml_set_comment_before_after_key(
                pos, before=comment, indent=2
            )
        self.update_merges_config(conf)
        ui.echo(f"📋 cherry pick {upstream}/{commit_sha} has been added")
        return True

    def remove_pending_commit(self, upstream, commit_sha):
        conf = self.merges_config()
        lines_to_drop = self._get_pending_commit_lines(upstream, commit_sha)
        if lines_to_drop[0] not in conf.get(
            "shell_command_after", {}
        ) and lines_to_drop[1] not in conf.get("shell_command_after", {}):
            ui.exit_msg(
                f"No such reference found in {self.abs_merges_path},"
                " having troubles removing that:\n"
                f"Looking for:\n- {lines_to_drop[0]}\n- {lines_to_drop[1]}"
            )
        for line in lines_to_drop:
            if line in conf["shell_command_after"]:
                remove_seq_item_with_comments(conf["shell_command_after"], line)
        if not conf["shell_command_after"]:
            del conf["shell_command_after"]
        self.update_merges_config(conf)
        print(f"✨ cherry pick {upstream}/{commit_sha} has been removed")

    def _find_pending_pull_requests(self, upstream, pull_id) -> list[PendingPR]:
        """Return every entry of a pull request, as a merge and as a patch.

        ``self.name`` is the GitHub repo of the pull request: a submodule whose
        merges file gathers several GitHub repos (``src`` pulls from both
        ``OCA/OCB`` and ``odoo/odoo``) is reached through each of their names.
        """
        return [
            pull
            for pull in self._iter_pending_pull_requests()
            if pull.owner.lower() == upstream.lower()
            and (pull.repo or self.name).lower() == self.name.lower()
            and pull.pr == int(pull_id)
        ]

    def remove_pending_pull(self, upstream, pull_id):
        """Drop a pull request, whether it is merged as a ref, applied as a
        patch, or both."""
        pulls = self._find_pending_pull_requests(upstream, pull_id)
        if not pulls:
            ui.exit_msg(
                f"No pending merge or patch of {upstream}/{self.name}#{pull_id}"
                f" found in {self.abs_merges_path}"
            )
        for pull in pulls:
            pull.remove_from_merges_file()

    def remove_merges_file_item(self, key, item):
        """Drop ``item`` and its comments from the ``key`` list of the merges file."""
        with _merges_file_lock:
            conf = self.merges_config()
            items = conf.get(key) or []
            if item not in items:
                ui.exit_msg(
                    f"No such reference found in {self.abs_merges_path},"
                    " having troubles removing that:\n"
                    f"Looking for: {item}"
                )
            remove_seq_item_with_comments(items, item)
            conf[key] = items or None
            self.update_merges_config(conf)

    # aggregator API
    def run_aggregate(self, diagnose=True, **kwargs):
        """Aggregate the pending merges using the git-aggregator CLI.

        The aggregation happens on a local scratch branch.
        Pushing the result to a permanent, dynamically named remote branch is
        handled separately by :meth:`push_to_remote`.

        When a command can't be applied -- a cherry-pick or a patch that
        conflicts -- the operation it left in progress is aborted, and the
        failure raised as an :class:`~.aggregation_failure.AggregationConflict`
        saying what conflicted. With ``diagnose``, it also carries the commits
        the failing one seems to need, and whether applying them first makes
        the rest of the aggregation go through. Nothing here asks anything:
        this may run in a task of :func:`~.ui.run_tasks`; see
        :func:`handle_aggregation_conflicts` for what to do with it.

        Extra keyword arguments are passed through to :func:`run`.

        :raises InvalidMergesFile: if the merges file does not parse.
        :raises AggregationConflict: if a command could not be applied.
        :raises subprocess.CalledProcessError: if the aggregation failed for
            another reason (a fetch, say).
        """
        # Before anything is touched: gitaggregate crashes on a file that
        # doesn't parse without saying where.
        self.load_merges_file()
        # The merges file keys are paths relative to the pending-merges
        # folder (e.g. ``../odoo/external-src/<name>``), and gitaggregate
        # resolves them against the process working directory.
        kwargs.setdefault("cwd", self.pending_merge_abs_path)
        kwargs.setdefault("check", True)
        kwargs.setdefault("verbose", True)
        try:
            run(
                ["gitaggregate", "--config", str(self.abs_merges_path), "aggregate"],
                **kwargs,
            )
        except subprocess.CalledProcessError as exc:
            conflict = self._inspect_aggregation_failure(exc, diagnose=diagnose)
            if conflict is None:
                raise
            raise conflict from exc

    def _shell_commands(self) -> list[str]:
        return list(self.merges_config().get("shell_command_after") or [])

    def _inspect_aggregation_failure(self, exc, diagnose=True):
        """Clean up after a failed aggregation, and diagnose the failure."""
        shell_commands = self._shell_commands()
        output = "\n".join(part for part in (exc.stdout, exc.stderr) if part)
        conflict = af.inspect_failure(self.name, self.abs_path, output, shell_commands)
        if conflict is None:
            return None
        conflict.repo = self
        ui.echo(f"Aggregation stopped: {conflict}")
        if not (diagnose and conflict.command and conflict.command.kind == "shell"):
            return conflict
        ui.echo("Looking for the commits it needs")
        search_ref = self._fetch_search_ref(conflict)
        if af.is_shallow(self.abs_path):
            conflict.notes.append(
                "the submodule history is shallow: older commits were not searched"
            )
        conflict.candidates = af.find_prerequisites(
            self.abs_path, conflict, search_ref, exclude=af.shas_in(shell_commands)
        )
        lines = self.prerequisite_lines(conflict) if conflict.candidates else []
        if lines and conflict.command.index is not None:
            ui.echo("Checking that the aggregation applies with them")
            conflict.chain_ok, conflict.chain_failed_at = af.check_chain(
                self.abs_path, conflict, shell_commands, lines
            )
        return conflict

    def _fetch_search_ref(self, conflict) -> str | None:
        """Fetch the upstream branch the missing commits are searched on.

        That is the branch of the base merge or, when the base is pinned to a
        commit, the project's Odoo version branch on the same remote.
        """
        base = self.base_merge()
        if not base:
            conflict.notes.append(f"no base merge in {self.merges_path}")
            return None
        remote, ref = base
        branch = ref
        if PINNED_REF_RE.match(ref):
            branch = get_project_manifest_key("odoo_version")
        tracking = f"refs/remotes/{remote}/{branch}"
        git.fetch_targeted(self.abs_path, remote, f"+refs/heads/{branch}:{tracking}")
        if not af.resolve_commit(self.abs_path, tracking):
            conflict.notes.append(
                f"could not fetch {remote} {branch}: only the commits named in"
                " the commit message were looked for"
            )
            return None
        return tracking

    def prerequisite_lines(self, conflict) -> list[str]:
        """Return the merges file lines that would apply the candidates."""
        upstream = conflict.upstream
        if upstream is None:
            # No ``git fetch <remote> <sha>`` line before the failing command
            # (a patch): the candidates come from the base's upstream.
            base = self.base_merge()
            if base is None:
                return []
            upstream = base[0]
        existing = set(self._shell_commands())
        lines = []
        for candidate in conflict.candidates:
            for line in self._get_pending_commit_lines(upstream, candidate.sha):
                if line not in existing and line not in lines:
                    lines.append(line)
        return lines

    def insert_prerequisites(self, conflict) -> list[str]:
        """Insert the candidates of ``conflict`` before the failing command.

        :returns: the lines inserted.
        """
        with _merges_file_lock:
            lines = self.prerequisite_lines(conflict)
            conf = self.merges_config()
            commands = conf["shell_command_after"]
            insert_seq_items_with_comments(
                commands,
                af.insertion_index(conflict, list(commands)),
                lines,
                comment=[
                    f"prerequisite of {(conflict.sha or '')[:12]} (added by otools)"
                ],
                comment_indent=sequence_item_indent(),
            )
            self.update_merges_config(conf)
        return lines

    def _iter_pending_pull_requests(self) -> Iterator[PendingPR]:
        merges_config = self.merges_config()
        if not merges_config:
            return
        remotes = merges_config.get("remotes") or {}
        # Skip the first ``merges`` entry, which is the base ref (e.g. ``OCA 16.0``)
        for merge_line in list(merges_config.get("merges") or [])[1:]:
            parts = str(merge_line).split()
            if len(parts) != 2:
                continue
            remote, ref = parts
            pull_match = re.match(r"^(?:refs/)?pull/(\d+)/head$", ref)
            if not pull_match:
                continue
            try:
                owner, github_repo = gh.parse_remote_url(remotes.get(remote, ""))
            except ValueError:
                owner = remote
                github_repo = self.name
            yield PendingPR(
                _repo=self,
                owner=owner,
                repo=github_repo,
                pr=int(pull_match.group(1)),
                is_patch=False,
                line=str(merge_line),
            )
        for line in merges_config.get("shell_command_after") or []:
            if ".patch" not in line or "git am" not in line:
                continue
            url = line.split(".patch")[0]
            try:
                info = gh.parse_github_url(url)
            except ValueError:
                continue
            # a commit patch (``.../commit/<sha>.patch``) has no pull request
            if info["entity_type"] != "pull":
                continue
            yield PendingPR(
                _repo=self,
                owner=info["upstream"],
                repo=info["repo_name"],
                pr=int(info["entity_id"]),
                is_patch=True,
                line=str(line),
            )

    def purge_merged_prs(self) -> Iterator[PendingPR]:
        """Remove merged pull requests from the pending-merges file.

        Iterates the local pending-merges, enriches each one via the GitHub
        API, and yields the merged ones as soon as they are removed so that
        callers can report progress in real time.

        A PR whose GitHub status can't be fetched (rate limit, timeout, …) is
        left in place: we can't tell whether it was merged, so removing it
        would be unsafe.
        """
        for pr in self._iter_pending_pull_requests():
            try:
                pr.enrich_with_github()
            except requests.RequestException as exc:
                logger.warning("Could not get status of %s: %s", pr.shortcut, exc)
                continue
            if not pr.merged:
                continue
            pr.remove_from_merges_file()
            yield pr
        if not self.has_any_pr_left():
            self._handle_empty_merges_file()

    def _handle_empty_merges_file(self):
        """Reset the submodule to the upstream branch and drop the merges file.

        Called once the submodule has no pending merge left: its consolidation
        branch is not needed anymore, so the submodule goes back to tracking
        the upstream branch of the project's Odoo version.
        """
        odoo_version = get_project_manifest_key("odoo_version")
        # The first ``merges`` entry is the base ref the consolidation branch is
        # built on (e.g. ``odoo 19.0``): its remote is the upstream to go back to,
        # be it OCA, odoo or the company itself for a repository it owns.
        base_merge = next(iter(self.merges_config().get("merges") or []), None)
        if not base_merge:
            ui.exit_msg(f"No base merge found in {self.abs_merges_path}.")
        remote = str(base_merge).split()[0]
        new_remote_url = get_new_remote_url(repo=self, force_remote=remote)
        if remote not in git.get_remotes(self.abs_path):
            logger.debug("Adding missing remote: %s -> %s", remote, new_remote_url)
            git.set_remote_url(self.path, new_remote_url, remote=remote, add=True)
        else:
            # Sync submodule conf
            logger.debug("Updating submodule conf: %s -> %s", remote, new_remote_url)
            git.submodule_set_url(self.path, new_remote_url, remote=remote)
        git.checkout(odoo_version, remote=remote, cwd=self.abs_path)
        self.abs_merges_path.unlink(missing_ok=True)

    def push_to_remote(self, target_branch=None):
        """Push the aggregated HEAD to the company remote as ``target_branch``.

        The branch name embeds the project commit hash, giving the aggregated
        commit a permanent ref on the fork so that submodule pins referencing
        it always stay fetchable.
        """
        target_branch = target_branch or gh.get_target_branch()
        git.ensure_remote(
            self.abs_path,
            self.company_git_remote,
            self.ssh_url(self.company_git_remote),
        )
        run(
            f"git push --progress -f {self.company_git_remote} HEAD:refs/heads/{target_branch}",
            cwd=self.abs_path,
            check=True,
            verbose=True,
        )

    def rebuild_consolidation_branch(self, push=False, target_branch=None):
        self.run_aggregate()
        if push:
            self.push_to_remote(target_branch=target_branch)


def handle_aggregation_conflicts(
    conflicts, push=False, target_branch=None, interactive=None
):
    """Report aggregation conflicts, and offer to fix the ones that can be.

    A conflict is fixable when commits were found that make the rest of the
    aggregation apply: the user is asked whether to insert them in the merges
    file, before the failing command, and to aggregate (and push) again. For the
    others, the report says how to push a submodule fixed by hand.

    To be called outside of :func:`~.ui.run_tasks`: it asks questions.

    :param interactive: whether to ask; by default when there is a terminal to
        ask on. Without one, the lines to insert are only reported.
    :returns: the conflicts left unresolved.
    """
    if interactive is None:
        interactive = sys.stdin.isatty()
    unresolved = []
    for conflict in conflicts:
        repo = conflict.repo
        preview = []
        if conflict.fixable:
            sha = (conflict.sha or "")[:12]
            preview = [f"# prerequisite of {sha} (added by otools)"] + [
                f"- {line}" for line in repo.prerequisite_lines(conflict)
            ]
        ui.echo("")
        for line in af.report_lines(conflict, repo.merges_path, preview):
            ui.echo(line)
        if preview and interactive:
            if ui.ask_confirmation(
                f"Insert these lines in {repo.merges_path} and aggregate"
                f" {repo.name} again?"
            ):
                if _apply_prerequisites(repo, conflict, push, target_branch):
                    continue
                unresolved.append(conflict)
                continue
        if preview and not interactive:
            ui.echo("  Run the command in a terminal to be offered to insert them.")
        for line in af.push_hint_lines(repo.path, repo.merges_path, target_branch):
            ui.echo(line)
        unresolved.append(conflict)
    return unresolved


def _apply_prerequisites(repo, conflict, push, target_branch) -> bool:
    lines = repo.insert_prerequisites(conflict)
    ui.echo(f"📋 {len(lines)} line(s) added to {repo.merges_path}")
    try:
        repo.run_aggregate(diagnose=False)
        if push:
            repo.push_to_remote(target_branch=target_branch)
    except (af.AggregationConflict, subprocess.CalledProcessError) as exc:
        ui.echo(f"✗ {repo.name} still fails to aggregate: {exc}")
        return False
    ui.echo(f"✓ {repo.name} aggregated" + (" and pushed" if push else ""))
    return True


def aggregate_and_push(repo, push=True, target_branch=None):
    """Aggregate ``repo`` and push it, handling a conflict on the way.

    For a single repo, outside of :func:`~.ui.run_tasks`.

    :raises click.exceptions.Exit: if the aggregation could not be fixed.
    """
    try:
        repo.run_aggregate()
    except af.AggregationConflict as conflict:
        if handle_aggregation_conflicts(
            [conflict], push=push, target_branch=target_branch
        ):
            raise click.exceptions.Exit(1) from conflict
        return
    if push:
        repo.push_to_remote(target_branch=target_branch)


def add_pending(entity_url, aggregate=True, patch=None, push=True):
    """Add a pending merge using the given entity url.

    Adds the pending merge in the appropriate aggregation file (under pending-merges.d),
    creating a new file if necessary. Optionally run git aggregate using that file.

    :param entity_url: url of a pull request (e.g. https://github.com/<user>/<repo>/pull/<pr-index>)
    :param aggregate: if True, run git aggregate after editing the file
    :param patch: apply a pull request as a patch instead of merging its branch.
        When None, odoo/odoo pull requests are applied as patches, all others
        are merged.
    """
    # pattern, given an https://github.com/<user>/<repo>/pull/<pr-index>
    # # PR headline
    # # PR link as is
    # - refs/pull/<pr-index>/head
    parts = gh.parse_github_url(entity_url)
    upstream = parts.get("upstream")
    repo_name = parts.get("repo_name")
    entity_type = parts.get("entity_type")
    entity_id = parts.get("entity_id")

    repo = Repo(repo_name, path_check=False)
    if not repo.has_pending_merges():
        repo.generate_pending_merges_file_template(upstream)

    # TODO: proj_tmpl_ver=2 is deprecated
    if repo.template_version == 2:
        repo.update_pending_merges_file_base_merge()

    if entity_type == "pull":
        # A ``.patch`` URL implies --patch
        if parts["is_patch"]:
            patch = True
        elif patch is None:
            patch = repo._default_add_pull_request_as_patch()
        repo.add_pending_pull_request(upstream, entity_id, patch=patch)
    elif entity_type in ("commit", "tree"):
        repo.add_pending_commit(upstream, entity_id)
    if aggregate:
        aggregate_and_push(repo, push=push)
    return repo


def remove_pending(entity_url, aggregate=True, push=True):
    """Remove a pending merge using the given entity url.

    :param entity_url: url of a pull request or commit
    :param aggregate: if True, run git aggregate after editing the file
    :param push: if True, push the aggregated result to the company remote
    """
    parts = gh.parse_github_url(entity_url)
    upstream = parts.get("upstream")
    repo_name = parts.get("repo_name")
    repo = Repo(repo_name)
    entity_type = parts.get("entity_type")
    entity_id = parts.get("entity_id")

    if entity_type == "pull":
        repo.remove_pending_pull(upstream, entity_id)
    elif entity_type in ("tree", "commit"):
        repo.remove_pending_commit(upstream, entity_id)

    # check if that file is useless since it has an empty `merges` section
    # if it does - drop it instead of writing a new file version
    if not repo.has_any_pr_left():
        repo._handle_empty_merges_file()
    elif aggregate:
        aggregate_and_push(repo, push=push)
    return repo


def make_merge_branch_name(version):
    project_id = get_project_id()
    branch_name = f"merge-branch-{project_id}-{version}"
    return branch_name


def get_new_remote_url(repo: Repo, force_remote: str | bool = False):
    if repo.has_pending_merges():
        with repo.abs_merges_path.open() as pending_merges:
            # read everything we can reach
            # for reading purposes only
            data = yaml_load(pending_merges)
            submodule_pending_config = data[(Path("..") / repo.path).as_posix()]
            merges_in_action = submodule_pending_config["merges"]
            registered_remotes = submodule_pending_config["remotes"]

            if force_remote:
                new_remote_url = registered_remotes[force_remote]
            elif merges_in_action:
                new_remote_url = registered_remotes[repo.company_git_remote]
            else:
                new_remote_url = next(
                    remote
                    for remote in registered_remotes.values()
                    if remote != repo.company_git_remote
                )
    else:
        # resolve what's the parent repository
        # from which company remote consolidation was forked
        try:
            info = repo.api_get()
        except requests.RequestException:
            ui.echo(
                "Couldn't reach Github API to resolve submodule upstream."
                " Please provide it manually."
            )
            default_repo = repo.name.replace("_", "-")
            new_namespace = ui.ask_question("Namespace", default="OCA")
            new_repo = ui.ask_question("Repo name", default=default_repo)
            new_remote_url = Repo.build_ssh_url(new_namespace, new_repo)
        else:
            parent = info.get("parent", {})
            if parent:
                new_remote_url = parent.get("ssh_url")
            else:
                # not a forked repo (eg: camptocamp/connector-jira)
                new_remote_url = info.get("ssh_url")

    return new_remote_url

# Copyright 2023 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

import re
import subprocess
import threading
from collections.abc import Iterator
from os import PathLike
from pathlib import Path
from typing import NamedTuple

from git.config import GitConfigParser
from git_autoshare.core import config as autoshare_config
from git_autoshare.core import find_autoshare_repository
from git_autoshare.giturlparse import parse as parse_git_url

from . import ui
from .config import config as proj_config
from .os_exec import run, run_binary
from .path import build_path, root_path
from .proj import get_odoo_version, get_project_manifest

_superproject_lock = threading.Lock()


def run_in_superproject(cmd, **kwargs):
    """Run a git command that writes files the whole superproject shares.

    ``.gitmodules``, ``.git/config`` and ``.git/index`` belong to the project
    repository rather than to any one submodule, and git guards each of them
    with a lock file it never waits on: a second writer fails outright with
    ``Unable to create '....lock': File exists``. So these run one at a time.

    They also run *from* the project root, passed as ``cwd`` rather than
    chdir'd into: the working directory is process-global, so changing it would
    move it under the feet of whatever else is running.

    Use it for the commands that write that shared metadata, and plain
    :func:`~.os_exec.run` for the ones that only touch a single submodule --
    those are the ones that take the time, and serialising them would defeat
    handling several submodules at once.
    """
    with _superproject_lock:
        return run(cmd, cwd=root_path(), check=True, **kwargs)


def remote_exists(git_dir: str | Path, remote_name: str) -> bool:
    """Return True if the named remote exists in the repo at git_dir.

    Quiet: not having the remote is one of the answers, so git saying so is
    not worth putting in front of anybody.
    """
    try:
        run(
            ["git", "-C", str(git_dir), "remote", "get-url", remote_name],
            check=True,
            quiet=True,
        )
    except subprocess.CalledProcessError:
        return False
    return True


def get_remote_branch_head(url: str, branch: str) -> str | None:
    """Return the commit ``branch`` points to on the repository at ``url``.

    Asks the remote directly rather than fetching from it: no local clone is
    needed, and the answer is a single line.

    :return: the full sha, or None when the remote has no such branch.
    :raises subprocess.CalledProcessError: when the remote can't be reached.
    """
    output = run(
        ["git", "ls-remote", url, f"refs/heads/{branch}"], check=True, quiet=True
    )
    if not output:
        return None
    return output.split()[0]


def get_remotes(git_dir: str | Path) -> dict[str, str]:
    """Return the repo's remotes as a mapping of remote name to fetch URL."""
    # Quiet: a url can hold credentials, and the output is parsed, not shown.
    output = run(["git", "-C", str(git_dir), "remote", "-v"], check=True, quiet=True)
    remotes = {}
    for line in output.splitlines():
        name, url_and_kind = line.split("\t")
        url, _, kind = url_and_kind.rpartition(" ")
        if kind == "(fetch)":
            remotes[name] = url
    return remotes


def ensure_remote(git_dir: str | Path, remote_name: str, url: str) -> bool:
    """Add a named remote if it doesn't already exist.

    Returns True if the remote was added, False if it was already present.
    """
    if remote_exists(git_dir, remote_name):
        return False
    run(
        ["git", "-C", str(git_dir), "remote", "add", remote_name, url],
        check=True,
    )
    return True


def fetch_targeted(git_dir: str | Path, source: str, refspec: str) -> bool:
    """Fetch a single refspec from ``source``, a remote name or a url.

    Returns False, emitting a warning, on failure.
    """
    try:
        run(
            ["git", "-C", str(git_dir), "fetch", source, refspec],
            check=True,
        )
    except subprocess.CalledProcessError as e:
        ui.echo(
            f"WARNING: fetch {source} {refspec} in {git_dir} failed: {e}",
            fg="yellow",
        )
        return False
    return True


def pending_merge_remotes(path: str | PathLike) -> dict[str, str]:
    """The remotes the submodule's pending-merges file declares, by name.

    Empty for a submodule without one: it follows its ``origin`` alone.
    """
    # Imported here: pending_merge builds on this module.
    from .pending_merge import Repo

    return Repo(path, path_check=False).remotes()


def setup_submodule_remotes(repo_path: str | Path, remotes: dict[str, str]) -> None:
    """Add the given remotes to a submodule, those it does not have already.

    Added, not fetched: the submodule needs none of their branches to check out
    its commit, and whoever works in it fetches what they need.
    """
    if not remotes:
        return
    existing = get_remotes(repo_path)
    for remote_name, url in remotes.items():
        if remote_name not in existing:
            run(
                ["git", "-C", str(repo_path), "remote", "add", remote_name, url],
                check=True,
            )


def get_recorded_commit(
    submodule_path: str | PathLike, cwd: str | Path | None = None
) -> str | None:
    """Return the commit SHA the parent repo index records for this submodule.

    The index rather than HEAD: it is what ``git submodule update`` checks
    out, and the two differ when a submodule bump is staged. ``None`` when
    there is no such entry, or when there is a merge conflict.
    """
    try:
        output = run(
            ["git", "rev-parse", "--verify", "--quiet", f":{submodule_path}"],
            cwd=cwd,
            check=True,
            quiet=True,
        )
    except subprocess.CalledProcessError:
        return None
    return output.strip() or None


def commit_exists(repo_path: str | Path, sha: str) -> bool:
    """Return True if ``sha`` is a commit in the repo's object store.

    Alternates included, so a commit held only by the git-autoshare cache
    counts as here.
    """
    try:
        run(
            ["git", "-C", str(repo_path), "cat-file", "-e", f"{sha}^{{commit}}"],
            check=True,
            quiet=True,
        )
    except subprocess.CalledProcessError:
        return False
    return True


def fetch_commit_into_cache(
    cache_dir: str | Path, url: str, sha: str, base_branch: str
) -> bool:
    """Make sure the git-autoshare cache has a commit, fetching it from ``url``.

    Only that commit is fetched, by its sha: GitHub serves any commit a branch
    reaches, and the cache's own refs tell it what not to send. Its base
    branch comes along, for :func:`copy_borrowed_commit` to stop at: see
    :func:`_fetch_base_branch_into_cache`.

    Returns False, with a warning, when the fetch fails.
    """
    if not commit_exists(cache_dir, sha):
        ui.echo(f"Fetching {sha} into the git-autoshare cache")
        if not fetch_targeted(cache_dir, url, sha):
            return False
        _fetch_base_branch_into_cache(cache_dir, url, base_branch)
    return True


def _fetch_base_branch_into_cache(
    cache_dir: str | Path, url: str, base_branch: str
) -> None:
    """Bring the cache's copy of ``base_branch`` up to date from ``url``.

    The cache gets its branches when git-autoshare prefetches, so one created
    since, such as a new Odoo version's, is missing from it, and one moved
    since lags behind: :func:`copy_borrowed_commit` then has nothing to stop
    at, or copies more than it needs. Under the name git-autoshare gives it,
    ``refs/git-autoshare/<org>/heads/<branch>``, which its next prefetch
    keeps up to date.

    Its own fetch, after the commit's: a remote without the branch would fail
    the commit's along with it. Only done along with a commit the cache
    lacks, so that one it has keeps costing no network.

    A failure only warns: the copy has a fallback.
    """
    git_url = parse_git_url(url)
    if not git_url.valid:
        return
    fetch_targeted(
        cache_dir,
        url,
        f"+refs/heads/{base_branch}"
        f":refs/git-autoshare/{git_url.owner}/heads/{base_branch}",
    )


# An Odoo version branch in the git-autoshare cache: never rewritten.
_VERSION_BRANCH_REF = re.compile(r"refs/git-autoshare/[^/]+/heads/\d+\.\d+")


def copy_borrowed_commit(repo_path: str | Path, sha: str, base_branch: str) -> None:
    """Copy into ``repo_path`` the objects of ``sha`` it only borrows.

    A submodule cloned with ``--reference`` reads its objects from the
    git-autoshare cache, which knows nothing of it. A commit no ref of the
    cache reaches, such as one from a merge branch, is one the cache's
    ``git gc`` drops two weeks later, and the submodule is broken from then
    on: ``git status`` in the project fails with ``bad object HEAD``.

    So the submodule keeps its own copy of what the commit has that
    ``base_branch`` does not: the merge commits and the changes of the pull
    requests, usually little. The rest stays borrowed, safe in the cache as
    long as the base branch reaches it, and base branches are never rewritten.
    Without the base branch in the cache, the copy stops at the other Odoo
    version branches it has instead, of any org: no other ref is safe to stop
    at, as a merge branch is rewritten on every aggregation. In a cache with
    none of them, the whole history is copied.

    ``git fetch`` cannot make the copy: an object the submodule can borrow
    counts as one it has, so it transfers nothing.

    A failure only warns: the checkout is done by then.
    """
    cache = next(
        (
            repository
            for repository in _get_alternate_repositories(repo_path)
            if commit_exists(repository, sha)
        ),
        None,
    )
    if cache is None:
        # Not borrowed: the submodule holds the commit itself.
        return
    base_refs = run(
        [
            "git",
            "-C",
            str(cache),
            "for-each-ref",
            "--format=%(refname)",
            f"refs/git-autoshare/*/heads/{base_branch}",
        ],
        check=True,
        quiet=True,
    ).split()
    if not base_refs:
        base_refs = [
            ref
            for ref in run(
                [
                    "git",
                    "-C",
                    str(cache),
                    "for-each-ref",
                    "--format=%(refname)",
                    "refs/git-autoshare/",
                ],
                check=True,
                quiet=True,
            ).split()
            if _VERSION_BRANCH_REF.fullmatch(ref)
        ]
        ui.echo(
            f"WARNING: {cache} has no {base_branch} branch: copying what no "
            f"other version branch of it reaches of {sha} instead"
            + ("" if base_refs else ", which is its whole history")
            + ". Run `git autoshare-prefetch` to fetch the branch",
            fg="yellow",
        )
    # The revisions go to stdin, a ref to stop at in the ``^ref`` form rather
    # than after ``--not``, which `git rev-list --stdin` takes since Git 2.42
    # only: a cache without the base branch can have more refs than a command
    # line takes.
    revisions = "\n".join([sha, *(f"^{ref}" for ref in base_refs), ""]).encode()
    try:
        # None when the base branch reaches the commit: an empty pack is not
        # worth a file.
        if not int(
            run_binary(
                ["git", "-C", str(cache), "rev-list", "--count", "--stdin"],
                revisions,
            )
        ):
            return
        pack_dir = run(
            [
                "git",
                "-C",
                str(repo_path),
                "rev-parse",
                "--path-format=absolute",
                "--git-path",
                "objects/pack",
            ],
            check=True,
            quiet=True,
        ).strip()
        # Written straight into the submodule, indexed, rather than through
        # memory: without a ref in the cache to stop at, it is the whole
        # history.
        pack_names = run_binary(
            [
                "git",
                "-C",
                str(cache),
                "pack-objects",
                "--revs",
                "-q",
                f"{pack_dir}/pack",
            ],
            revisions,
        ).decode()
        # Kept out of the submodule's own `git gc`: it repacks only what the
        # cache does not provide, so it would drop the copy while the cache
        # still has the objects, before the cache's `git gc` drops them too.
        # One name per pack: `pack.packSizeLimit` can split the copy.
        for pack_name in pack_names.split():
            Path(pack_dir, f"pack-{pack_name}.keep").touch()
    except subprocess.CalledProcessError as e:
        # Bytes from run_binary, text from run.
        stderr = e.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        ui.echo(
            f"WARNING: copying {sha} from {cache} into {repo_path} failed: {e}: "
            f"{stderr.strip()}",
            fg="yellow",
        )


def _get_alternate_repositories(repo_path: str | Path) -> list[Path]:
    """The repositories ``repo_path`` borrows objects from.

    Those its ``objects/info/alternates`` lists: for a submodule cloned with
    ``--reference``, the git-autoshare cache.
    """
    alternates = Path(
        run(
            [
                "git",
                "-C",
                str(repo_path),
                "rev-parse",
                "--path-format=absolute",
                "--git-path",
                "objects/info/alternates",
            ],
            check=True,
        ).strip()
    )
    if not alternates.exists():
        return []
    # Each line is an objects directory, relative to ours: its parent is the
    # repository.
    objects_dir = alternates.parent.parent
    return [
        (objects_dir / line.strip()).parent
        for line in alternates.read_text().splitlines()
        if line.strip()
    ]


class SubmoduleInfo(NamedTuple):
    path: str
    url: str
    branch: str | None
    exists: bool
    cloned: bool
    name: str


def get_odoo_core(ref, dest="src/odoo", org="odoo"):
    _checkout_repo(org, "odoo", build_path(dest), ref)


def get_odoo_enterprise(ref, dest="src/enterprise", org="odoo"):
    _checkout_repo(org, "enterprise", build_path(dest), ref)


def _checkout_repo(org, repo, dest, ref, depth=None):
    repo_url = f"git@github.com:{org}/{repo}"
    __, autoshare_repo = find_autoshare_repository([repo_url])
    dest = Path(dest)
    # If the repository doesn't exist, clone it (without checkout)
    if not (dest / ".git").is_dir():
        ui.echo(f"Cloning {org}/{repo} on {ref}, be patient..")
        if autoshare_repo:
            command = "autoshare-clone"
        else:
            command = "clone"
        args = [
            "--quiet",
            "--no-checkout",
        ]
        if depth:
            args.extend(["--depth", str(depth)])
        args.extend([repo_url, str(dest)])
        subprocess.run(["git", command, *args], check=True)
    # Fetch the ref to checkout
    ui.echo(f"Fetching {org}/{repo} {ref}")
    args = ["--quiet"]
    if depth:
        args.extend(["--depth", str(depth)])
    args.extend(["origin", ref])
    subprocess.run(["git", "-C", str(dest), "fetch", *args], check=True)
    # Checkout
    ui.echo(f"Checking out {org}/{repo} {ref}..")
    # Check out `FETCH_HEAD` rather than `ref`: for a commit hash both are the
    # same, but a branch name would resolve to the local branch left behind by a
    # previous run instead of the revision we've just fetched.
    git_args = [
        "-C",
        str(dest),
        "-c",
        "advice.detachedHead=false",
    ]
    subprocess.run(["git", *git_args, "checkout", "--force", "FETCH_HEAD"], check=True)


def _get_gitmodules():
    return build_path(".gitmodules")


def iter_gitmodules_paths() -> Iterator[Path]:
    """Yields the submodule paths declared in `.gitmodules`

    Unlike :func:`iter_gitmodules`, a section without a ``path`` is skipped
    instead of raising: :func:`submodule_set_url` writes one with only a
    ``url`` for a submodule that isn't declared yet.
    """
    config = GitConfigParser(str(_get_gitmodules()), read_only=True)
    for section in config.sections():
        if submodule_path := dict(config.items(section)).get("path"):
            yield Path(submodule_path)


def iter_gitmodules(
    filter_path: str | PathLike | None = None,
) -> Iterator[SubmoduleInfo]:
    """Yields the submodules from `.gitmodules`

    :param filter_path: if provided, only yield the submodules on the given path
    """
    config = GitConfigParser(str(_get_gitmodules()), read_only=True)
    if filter_path:
        filter_path = Path(filter_path)
    for section in config.sections():
        info = dict(config.items(section))
        submodule_path = info.get("path")
        url = info.get("url")
        assert submodule_path, f"Missing `path` in {section}"
        assert url, f"Missing `url` in {section}"
        if filter_path and not Path(submodule_path).is_relative_to(filter_path):
            continue
        path = Path(build_path(submodule_path))
        exists = path.exists()
        cloned = exists and Path(path / ".git").exists()
        name = section.removeprefix('submodule "').removesuffix('"')
        yield SubmoduleInfo(
            submodule_path, url, info.get("branch"), exists, cloned, name
        )


def preload_submodule_state() -> None:
    """Fill the caches :func:`submodule_update` reads, on the calling thread.

    Each of them is computed on first use and reused afterwards -- but that
    first use has to happen before several submodules are handled at once:

    * git-autoshare ``print()``s when it cannot find its ``repos.yml``, and it
      does it in-process, where no capture can reach it. From a worker that
      line lands in the middle of the live display.
    * the project manifest is parsed with a shared YAML parser (see
      :mod:`~odoo_tools.utils.yaml`), so every worker missing the cache at once
      means doing the same parse N times, one after another, for one answer.

    Call it before fanning out. It is cheap, and doing it twice does nothing.
    """
    autoshare_config()
    get_project_manifest()
    proj_config.company_git_remote  # noqa: B018 -- a cached_property, filled by reading


def submodule_init(submodule: SubmoduleInfo) -> None:
    """Add a submodule, or bring it up to date if it is already there.

    The second case goes through :func:`submodule_update`, so the same applies:
    the submodule has to have been registered already.
    """
    if submodule.exists:
        submodule_update(submodule.path, submodule=submodule)
    else:
        submodule_add(submodule)


def init_autoshare_cache(cache_dir: str | Path) -> None:
    """Create an empty git-autoshare cache, as git-autoshare would before its
    prefetch, if there is none yet.

    The prefetch itself is left out: it fetches every branch of every org the
    repository is configured for, when only the recorded commit and its base
    branch are needed, and :func:`fetch_commit_into_cache` fetches those. It
    also fails on a case-insensitive filesystem for a repository with two
    branches that differ only by case, and git-autoshare then deletes the
    cache it created. The next ``git autoshare-prefetch`` fills the cache all
    the same: it takes one with an ``objects`` directory for an existing one.
    """
    if not Path(cache_dir, "objects").exists():
        run(["git", "init", "--bare", "-q", str(cache_dir)], check=True)


def submodule_add(submodule: SubmoduleInfo) -> None:
    """Add a submodule to the superproject.

    Serialised whole: ``git submodule add`` clones *and* writes ``.gitmodules``,
    the index and ``.git/config``, and it is not documented where in that
    sequence it takes which lock. So adding submodules stays sequential -- it
    is the rare path anyway, an existing checkout going through
    :func:`submodule_update`.
    """
    args = ["--force", submodule.url, str(submodule.path)]
    if submodule.branch:
        args = ["-b", submodule.branch, *args]
    # git-autoshare-submodule-add takes no -C: it shells out to `git submodule
    # add` in the working directory, hence the project root.
    run_in_superproject(["git", "autoshare-submodule-add", *args])


def sync_submodules(paths) -> None:
    """Point the submodules' remotes at the urls recorded in ``.gitmodules``.

    Every path in one command. See :func:`register_submodules` for why.
    """
    paths = [str(path) for path in paths]
    if paths:
        run_in_superproject(["git", "submodule", "sync", "--", *paths])


def register_submodules(paths) -> None:
    """Copy the submodules' urls from ``.gitmodules`` into ``.git/config``.

    The "init" half of ``git submodule update --init``, which the manual
    defines as exactly these two commands. Split out, and taking every path at
    once, because of what it costs: it writes only the superproject's shared
    metadata, so it has to be serialised, and it costs the same for thirty
    paths as for one -- around 70ms either way, nearly all of it ``git
    submodule`` start-up rather than the write itself. Left in the
    per-submodule path it would serialise 70ms times the number of submodules,
    however many workers were running, which on a large project is most of the
    time the command takes.

    So the callers do this once, up front, and then :func:`submodule_update`
    has nothing shared left to write and runs entirely in parallel.
    """
    paths = [str(path) for path in paths]
    if paths:
        run_in_superproject(["git", "submodule", "init", "--", *paths])


def submodule_update(
    path: str | PathLike, submodule: SubmoduleInfo | None = None
) -> None:
    """Bring a submodule's working tree to the commit the superproject records.

    Everything here writes that one submodule's own files, so any number of
    submodules can be done at once. It expects the submodule to be registered
    already: call :func:`register_submodules` for the whole set first, which is
    where the shared metadata gets written.

    :param submodule: the ``.gitmodules`` entry for ``path``, read back from
        the file when not given. A caller iterating over the submodules already
        has it, and passing it spares a re-parse per submodule.
    """
    root = root_path()
    if submodule is None:
        submodule = next(iter_gitmodules(filter_path=path), None)
    recorded_sha = get_recorded_commit(path, cwd=root)
    if not (recorded_sha and _submodule_update_from_local(path, root, recorded_sha)):
        _submodule_update_by_fetching(path, root, submodule, recorded_sha)
    submodule_dir = build_path(path)
    if recorded_sha and submodule_dir.exists():
        copy_borrowed_commit(submodule_dir, recorded_sha, _get_base_branch(submodule))


def _get_base_branch(submodule: SubmoduleInfo | None) -> str:
    """The branch a submodule follows: the one ``.gitmodules`` records for
    it, or else the project's Odoo version."""
    return (submodule.branch if submodule else None) or get_odoo_version()


def _submodule_update_from_local(
    path: str | PathLike, root: Path, recorded_sha: str
) -> bool:
    """Check out the recorded commit without fetching, if it is already here.

    ``git submodule update`` does not ask whether it has the commit, but
    whether a ref reaches it, and fetches when none does. A commit taken from a
    merge branch that has since been rebased is reached by none, so going back
    to a project branch would otherwise fetch everything again.

    Returns False, having done nothing, when the submodule is not cloned or
    the commit is not in its object store (alternates included).
    """
    submodule_dir = build_path(path)
    if not (submodule_dir / ".git").exists() or not commit_exists(
        submodule_dir, recorded_sha
    ):
        return False
    ui.echo(f"Updating submodule {path} from local objects")
    run(
        ["git", "submodule", "update", "--no-fetch", "--", str(path)],
        cwd=root,
        check=True,
    )
    return True


def _submodule_update_by_fetching(
    path: str | PathLike,
    root: Path,
    submodule: SubmoduleInfo | None,
    recorded_sha: str | None,
) -> None:
    """Fetch the recorded commit and check it out.

    Through the git-autoshare cache when there is one: see
    :func:`_submodule_update_from_cache`. Otherwise, or when the commit cannot
    be had there, with ``git submodule update``. Either way the submodule gets
    the remotes of its pending-merges file.
    """
    cache_dir = None
    if submodule:
        ui.echo(f"Updating submodule {submodule.path}")
        __, autoshare_repo = find_autoshare_repository([submodule.url])
        if autoshare_repo:
            cache_dir = autoshare_repo.repo_dir
            if not Path(cache_dir).exists():
                init_autoshare_cache(cache_dir)
        else:
            ui.echo(
                f"Auto-share conf not found for {submodule.url}. You may want to check your auto-share configuration."
            )
    updated_from_cache = bool(submodule and cache_dir and recorded_sha) and (
        _submodule_update_from_cache(submodule, root, cache_dir, recorded_sha)
    )
    if not updated_from_cache:
        reference = ["--reference", cache_dir] if cache_dir else []
        run(
            ["git", "submodule", "update", *reference, "--", str(path)],
            cwd=root,
            check=True,
        )
    if submodule and Path(build_path(submodule.path)).exists():
        setup_submodule_remotes(
            build_path(submodule.path), pending_merge_remotes(submodule.path)
        )


def _submodule_update_from_cache(
    submodule: SubmoduleInfo, root: Path, cache_dir: str, recorded_sha: str
) -> bool:
    """Check out the recorded commit from the git-autoshare cache.

    A commit the cache lacks is fetched into the cache, by its sha, not into
    the submodule: there, every new checkout of the project would fetch it
    again. A commit the cache already has costs no network at all. The
    submodule then gets it from the cache: see :func:`_checkout_through_cache`.

    The commit is fetched from the url the superproject's config has, which is
    the one git clones from: it differs from ``.gitmodules`` for a relative
    url, or one changed locally.

    Returns False, having checked out nothing, when the submodule is not
    registered, or the commit cannot be fetched into the cache, or from there
    into the submodule.
    """
    configured_url = _configured_submodule_url(submodule, root)
    if not configured_url:
        return False
    if not fetch_commit_into_cache(
        cache_dir, configured_url, recorded_sha, _get_base_branch(submodule)
    ):
        return False
    return _checkout_through_cache(submodule, root, cache_dir, configured_url)


def _configured_submodule_url(submodule: SubmoduleInfo, root: Path) -> str | None:
    """The submodule's url in the superproject's config, None if unregistered."""
    try:
        return (
            run(
                ["git", "config", "--get", f"submodule.{submodule.name}.url"],
                cwd=root,
                check=True,
                quiet=True,
            )
            or None
        )
    except subprocess.CalledProcessError:
        return None


def _checkout_through_cache(
    submodule: SubmoduleInfo,
    root: Path,
    cache_dir: str,
    configured_url: str,
) -> bool:
    """Check out the submodule's commit, getting it from the git-autoshare
    cache alone.

    ``git submodule update``, with the cache's url standing in for the
    submodule's for this one command: whatever git would get from the
    submodule's url, it gets from the cache. That is the clone of one not
    cloned yet, which ``--reference`` makes borrow the cache's objects, and
    the fetch of a commit one already cloned does not have.

    A ``file://`` url rather than a path: a local clone hardlinks or copies
    every object, where a transport copies none that the reference has. Git
    refuses the file transport inside ``git submodule`` unless told otherwise.

    ``insteadOf`` has to match the url git uses, ``configured_url``. A
    submodule whose ``origin`` was changed by hand fetches from there instead.

    Returns False, with a warning, when the update fails.
    """
    try:
        run(
            [
                "git",
                "-c",
                "protocol.file.allow=always",
                "-c",
                f"url.file://{cache_dir}.insteadOf={configured_url}",
                "submodule",
                "update",
                "--reference",
                cache_dir,
                "--",
                submodule.path,
            ],
            cwd=root,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        ui.echo(
            f"WARNING: updating {submodule.path} from the git-autoshare cache "
            f"failed: {e}",
            fg="yellow",
        )
        return False
    return True


def submodule_set_url(repo_path, url, remote="origin"):
    run_in_superproject(
        ["git", "config", "--file=.gitmodules", f"submodule.{repo_path}.url", url]
    )


def set_remote_url(repo_path, url, remote="origin", add=False):
    submodule_set_url(repo_path, url, remote=remote)
    cmd = ["git", "remote", "set-url", remote, url]
    if add:
        cmd = ["git", "remote", "add", remote, url]
    run(cmd, cwd=build_path(repo_path), check=True)


def checkout(branch_name, remote="origin", cwd=None):
    run(["git", "fetch", remote, branch_name], cwd=cwd)
    run(["git", "checkout", f"{remote}/{branch_name}"], cwd=cwd)


def get_current_branch():
    """Return the current branch name, or None when not on a branch."""
    try:
        return run(["git", "branch", "--show-current"], check=True) or None
    except subprocess.CalledProcessError:
        return None


def tag_signing_enabled(repo):
    """Return True if git is configured to sign tags.

    ``tag.gpgsign`` is authoritative when set (so an explicit ``false`` disables
    signing even if a signing key exists); otherwise we fall back to the
    presence of a ``user.signingkey``.
    """
    with repo.config_reader() as reader:
        try:
            return bool(reader.get_value("tag", "gpgsign"))
        except Exception:
            pass
        try:
            return bool(reader.get_value("user", "signingkey"))
        except Exception:
            return False


def delete_branch(branch_name):
    run(["git", "branch", "-D", branch_name])


def get_submodule_commit(path):
    """Return the current HEAD commit of a submodule, or None on error."""
    abs_path = str(build_path(path))
    try:
        return run(["git", "-C", abs_path, "rev-parse", "HEAD"])
    except subprocess.CalledProcessError:
        return None


def get_out_of_sync_submodules() -> set[str]:
    """Return submodules whose checked-out commit differs from HEAD.

    Git's ``submodule status`` uses a leading character to describe the
    relationship between the checked-out submodule commit and the commit
    recorded by the current parent repository:

    * `` `` - checked out at the recorded commit
    * ``+`` - checked out at a different commit
    * ``-`` - submodule is not initialized
    * ``U`` - submodule has merge conflicts

    Uninitialized submodules are considered out of sync because
    ``submodule_update()`` is responsible for initializing them.

    A submodule with merge conflicts is deliberately not considered out of sync:
    ``git submodule update`` should not silently interfere with a conflicted
    working tree.
    """
    output = run(["git", "submodule", "status"], cwd=root_path(), check=True)
    out_of_sync = set()
    for line in output.splitlines():
        if line and line[0] in {"+", "-"} and len(parts := line[1:].split()) > 1:
            out_of_sync.add(parts[1])
    return out_of_sync


def submodule_upgrade(path, url, branch=None):
    """Upgrade a submodule to the tip of the branch it tracks.

    The branch is fetched from ``url`` and exactly what came back is checked
    out. Deliberately not ``git submodule update --remote``, which decides for
    itself where the tip is: it resolves the branch against whichever *local*
    remote happens to match the recorded url, and does not fetch that remote --
    so a remote-tracking ref nobody has refreshed lately upgrades the submodule
    to a commit that old, and says nothing about it. Fetching by url and
    checking out ``FETCH_HEAD`` leaves nothing to guess.

    :param path: submodule path (relative to project root)
    :param url: submodule remote url, as recorded in ``.gitmodules``
    :param branch: the branch to move to; the submodule's own by default
    :returns: True if the submodule was upgraded, False otherwise
    """
    commit_before = get_submodule_commit(path)
    abs_path = str(build_path(path))
    if not branch:
        submodule = next(iter_gitmodules(filter_path=path), None)
        branch = _get_base_branch(submodule)
    # As `git submodule update --force` did: a submodule is not somewhere to
    # keep work, and the checkout below would refuse to move over it.
    run(["git", "-C", abs_path, "reset", "--hard", "HEAD"], check=True)
    try:
        run(["git", "-C", abs_path, "fetch", url, branch], check=True)
    except subprocess.CalledProcessError as exc:
        # The bare git error is "couldn't find remote ref", which says nothing
        # about where the branch name came from or how to change it.
        raise RuntimeError(
            f"no branch {branch!r} at {url} -- set `branch =` for {path} in"
            " .gitmodules if it tracks something else"
        ) from exc
    run(["git", "-C", abs_path, "checkout", "--detach", "FETCH_HEAD"], check=True)
    commit_after = get_submodule_commit(path)
    if commit_before != commit_after:
        ui.echo(f"UPGRADED {path}: {commit_before} -> {commit_after}")
        return True
    else:
        ui.echo(f"NOT UPGRADED {path}: already up to date ({commit_before})")
        return False

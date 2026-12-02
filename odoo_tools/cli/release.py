# Copyright 2023 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

from functools import partial

import click
from git import Repo as GitRepo
from rich.console import Console

from ..exceptions import ProjectConfigException
from ..utils import gh, ui
from ..utils.click import (
    DEFAULT_MAX_WORKERS,
    global_command_decorators,
    jobs_option,
)
from ..utils.config import config
from ..utils.git import get_current_branch, tag_signing_enabled
from ..utils.marabunta import MarabuntaFileHandler
from ..utils.os_exec import run
from ..utils.path import build_path
from ..utils.pending_merge import Repo, make_merge_branch_name
from ..utils.proj import get_current_version, get_project_bundle_addon_name
from .project import (
    TOWNCRIER_MARKER,
    can_convert_history_to_towncrier,
    is_towncrier_set_up,
    setup_towncrier,
)

console = Console()


def _resolve_version_target(
    rel_type: str | None = None, new_version: str | None = None
) -> tuple[str, str]:
    """Validates the version target and applies precedence.

    At least one of ``rel_type`` / ``new_version`` is required.
    If provided, ``new_version`` takes precedence and ``rel_type`` is ignored
    (backward compatibility).
    """
    if new_version:
        return "", new_version
    elif rel_type:
        return rel_type, ""
    raise ValueError("At least one of ``rel_type`` or ``new_version`` is required")


def get_new_release_notes(history_before, history_after):
    """Return the release notes just added to HISTORY.rst.

    Takes the block of lines added between both contents of HISTORY.rst
    (towncrier only inserts one) and drops the title (the ``<version> (<date>)`` line and its
    underline).
    """
    lines_before = history_before.splitlines()
    lines_after = history_after.splitlines()
    # The notes are a single block: what's left once the common head and tail
    # are trimmed
    head = 0
    while (
        head < min(len(lines_before), len(lines_after))
        and lines_before[head] == lines_after[head]
    ):
        head += 1
    tail = 0
    while (
        tail < min(len(lines_before), len(lines_after)) - head
        and lines_before[-1 - tail] == lines_after[-1 - tail]
    ):
        tail += 1
    added = lines_after[head : len(lines_after) - tail]
    # Drop blank seam lines, then the title line and its underline
    while added and not added[0].strip():
        added.pop(0)
    return "\n".join(added[2:]).strip()


def get_bumpversion_files():
    """Return the list of files that bump-my-version should update."""
    files = []
    # VERSION file
    if config.version_file_rel_path is not None:
        files.append(build_path(config.version_file_rel_path).as_posix())
    # Bundle addon
    local_src_path = build_path(config.local_src_rel_path)
    bundle_addon_name = get_project_bundle_addon_name()
    bundle_addon_path = local_src_path / bundle_addon_name
    bundle_addon_manifest = bundle_addon_path / "__manifest__.py"
    if bundle_addon_manifest.is_file():
        files.append(bundle_addon_manifest.as_posix())
    # pyproject.toml
    pyproject_toml = build_path("pyproject.toml")
    if pyproject_toml.is_file():
        files.append(pyproject_toml.as_posix())
    return files


def make_bumpversion_cmd(current_version, files, rel_type=None, new_version=None):
    rel_type, new_version = _resolve_version_target(rel_type, new_version)
    parse = (
        r"(?P<odoo_major>\d+)\.(?P<odoo_minor>\d+)"
        r"\.(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    )
    serialize = "{odoo_major}.{odoo_minor}.{major}.{minor}.{patch}"
    cmd = [
        "bump-my-version",
        "bump",
        "--current-version",
        current_version,
        "--parse",
        parse,
        "--serialize",
        serialize,
        "--ignore-missing-files",
        "--ignore-missing-version",
    ]
    if new_version:
        cmd.extend(["--new-version", new_version])
    # ``bump-my-version bump`` always parses the first positional argument as a
    # version component, even with ``--new-version``, so pass a placeholder value
    # (ignored when ``--new-version`` is set).
    cmd.append(rel_type or "patch")
    cmd.extend(files)
    return cmd


def make_towncrier_cmd(version):
    return f"towncrier build --yes --version={version}"


def update_marabunta_file(version):
    if config.marabunta_mig_file_rel_path is None:
        raise ProjectConfigException(
            "Configure the marabunta_mig_file_rel_path in the project configuration file."
        )
    marabunta_file = build_path(config.marabunta_mig_file_rel_path)
    handler = MarabuntaFileHandler(marabunta_file)
    handler.update(version)


def _warn_deprecated_bumpversion_cfg():
    """Warn if the deprecated .bumpversion.cfg file is present."""
    if build_path(".bumpversion.cfg").is_file():
        console.print(
            "Deprecated .bumpversion.cfg file found. It is not recommended to use it.\n"
            "Custom configuration is allowed, but it's recommended to do it in the "
            "pyproject.toml. See bump-my-version documentation for more details.",
            style="yellow",
        )


def _resolve_towncrier(use_towncrier=None):
    """Decide whether this release builds its notes with towncrier.

    A project without towncrier is offered to set it up, unless
    ``use_towncrier`` already answers.
    """
    if use_towncrier is None and not is_towncrier_set_up():
        use_towncrier = ui.ask_confirmation(
            "This project doesn't use towncrier for its release notes yet. "
            "Set it up now?",
            default=True,
        )
    return use_towncrier is not False


def _do_bump(rel_type=None, new_version=None, use_towncrier=True):
    """Run the file-modifying release steps.

    Bumps the version, regenerates the changelog (towncrier, unless
    ``use_towncrier`` is false; set up first if the project doesn't use it yet)
    and updates the marabunta migration file. Does not touch git: staging,
    commit, tag and push are left to the caller. Returns the new version, the
    list of files the release process modified and the content of HISTORY.rst
    before the release notes were added to it.
    """
    # Obtain the list of files where a version is written
    files = get_bumpversion_files()
    if not files:
        raise click.ClickException(
            "No files to bump. Configure a VERSION file or create a bundle addon."
        )
    history_path = build_path("HISTORY.rst")
    set_up_towncrier = use_towncrier and not is_towncrier_set_up()
    # Checked before any file is modified: without the marker the conversion
    # adds, towncrier writes the notes above the title of HISTORY.rst
    if set_up_towncrier and not can_convert_history_to_towncrier(history_path):
        raise click.ClickException(
            "HISTORY.rst has neither a 'latest (unreleased)' section nor the "
            f"'{TOWNCRIER_MARKER}' marker, so towncrier can't be set up on it. "
            "Add the marker where the release notes go, or release with "
            "--no-towncrier."
        )
    modified = []
    # Run bumpversion
    current_version = get_current_version()
    cmd = make_bumpversion_cmd(
        current_version, files, rel_type=rel_type, new_version=new_version
    )
    run(cmd, check=True, verbose=True)
    modified.extend(files)
    new_version = get_current_version()
    # Only now: bump-my-version refuses to run on a dirty tree, and the setup
    # rewrites HISTORY.rst
    if set_up_towncrier:
        ui.echo("Setting up towncrier..")
        modified.extend(path.as_posix() for path in setup_towncrier(backup=False))
    history_before = history_path.read_text() if history_path.is_file() else ""
    # Run towncrier. It rewrites HISTORY.rst and consumes the fragments in changes.d
    if use_towncrier:
        run(make_towncrier_cmd(new_version), check=True, verbose=True)
        modified.extend([history_path.as_posix(), build_path("changes.d").as_posix()])
    if config.marabunta_mig_file_rel_path:
        update_marabunta_file(new_version)
        modified.append(build_path(config.marabunta_mig_file_rel_path).as_posix())
    return new_version, modified, history_before


def _push_task(repo, branch_name, progress):
    progress.set_status("pushing")
    repo.push_to_remote(target_branch=branch_name)
    progress.set_outcome("pushed")


def _push_aggregated_branches(
    version=None, force=False, max_workers=DEFAULT_MAX_WORKERS
):
    """Push the local aggregated (pending-merge) branches to the company remote.

    The branch name is composed of the project id and the version number. It is
    done when closing a release, so a new patch branch can be rebuilt from the
    same commits if required. Repos are pushed ``max_workers`` at a time.
    """
    version = version or get_current_version()
    branch_name = make_merge_branch_name(version)
    if not force and gh.check_git_diff():
        ui.ask_or_abort(
            "Your repository has local changes, are you sure you want to continue?"
        )
    repos = Repo.repositories_from_pending_folder()
    if not repos:
        ui.echo("No repo to push")
        return
    ui.run_tasks(
        {
            repo.path.as_posix(): partial(_push_task, repo, branch_name)
            for repo in repos
        },
        max_workers=max_workers,
        console=console,
        title="Pushing the aggregated branches",
        # A branch that never reached the remote is a release that cannot be
        # rebuilt from the same commits later, so it does not get committed or
        # tagged as though it had.
        exit_on_failure=True,
    )


def _commit_release(repo, version, use_towncrier):
    """Commit the staged release files as the release commit."""
    history_path = build_path("HISTORY.rst")
    if not use_towncrier and history_path.is_file():
        # Release notes written by hand meanwhile belong to the release commit
        repo.index.add([history_path.as_posix()])
    # Everything modified by the release process must be staged at this point
    if repo.is_dirty(index=False, untracked_files=False):
        raise click.ClickException(
            "Unexpected changes left in the working tree after staging the "
            "release files; aborting."
        )
    repo.index.commit(f"Release {version}")
    click.echo(f'{ui.ok_mark()} Committed "Release {version}"')


def _print_next_steps(version, done_commit, done_tag, use_towncrier):
    """Print the commands that finish the release the tool did not do itself."""
    steps = []
    if not done_commit:
        if not use_towncrier:
            steps.append(
                "git add HISTORY.rst  # once the release notes are added to it by hand"
            )
        steps.append(f'git commit -m "Release {version}"')
    if not done_tag:
        steps.append(
            f"git tag -a {version}  "
            "# add -s to sign; use the HISTORY.rst notes as the message"
        )
    # bump never pushes the commit/tag itself
    steps.append(f"git push --tags && git push origin {get_current_branch() or ''}")
    click.echo("Please continue the release by running:")
    for step in steps:
        click.echo(f"\t{step}")


@click.group()
@global_command_decorators
def cli():
    pass


@cli.command(help="Increment version")
@click.argument(
    "rel_type",
    type=click.Choice(["major", "minor", "patch"], case_sensitive=False),
    required=False,
)
@click.option("--new-version", "new_version", help="explicit new version to create")
@click.option(
    "--commit/--no-commit",
    "do_commit",
    default=None,
    help="Create the release commit",
)
@click.option(
    "--tag/--no-tag",
    "do_tag",
    default=None,
    help="Create the <VERSION> tag. Implies commit.",
)
@click.option(
    "--push-aggregated-branches/--no-push-aggregated-branches",
    "push_aggregated_branches",
    default=None,
    help="Push the aggregated (pending-merge) branches to upstream.",
)
@click.option(
    "--towncrier/--no-towncrier",
    "use_towncrier",
    default=None,
    help="Build the release notes with towncrier. On a project that doesn't use "
    "towncrier yet, --towncrier sets it up first. Asked when not given.",
)
@jobs_option
def bump(
    rel_type=None,
    new_version=None,
    do_commit=None,
    do_tag=None,
    push_aggregated_branches=None,
    use_towncrier=None,
    jobs=DEFAULT_MAX_WORKERS,
):
    """Prepare a new release"""
    try:
        rel_type, new_version = _resolve_version_target(rel_type, new_version)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    # --tag requires --commit (only the explicit conflict is an error here;
    # the undecided None cases are resolved by prompting later)
    if do_tag is True and do_commit is False:
        raise click.UsageError(
            "--tag requires --commit; --tag --no-commit is not allowed."
        )
    repo = GitRepo(".")
    # Warn about deprecated .bumpversion.cfg file
    _warn_deprecated_bumpversion_cfg()
    # Fail early on a dirty tree when we (likely) intend to commit
    if do_commit is not False and repo.is_dirty(untracked_files=False):
        raise click.ClickException(
            "There are uncommitted changes in the working tree. "
            "Commit or stash them before running `bump`."
        )
    # Settle the release notes before touching any file
    use_towncrier = _resolve_towncrier(use_towncrier)
    # Run the file-modifying release steps (version, changelog, marabunta)
    new_version, modified_files, history_before = _do_bump(
        rel_type=rel_type, new_version=new_version, use_towncrier=use_towncrier
    )
    # Stage everything the release process touched
    repo.index.add(modified_files)
    if not use_towncrier:
        ui.warn(
            "towncrier is not used: HISTORY.rst was not updated. "
            "Add the release notes to it by hand."
        )
    # Push the aggregated (pending-merge) branches to upstream
    if push_aggregated_branches is None:
        push_aggregated_branches = ui.ask_confirmation(
            "Push aggregated branches?", default=True
        )
    if push_aggregated_branches:
        _push_aggregated_branches(version=new_version, force=True, max_workers=jobs)
    # Resolve the commit decision now that the release files are ready to review
    if do_commit is None:
        do_commit = ui.ask_confirmation("Create the release commit?", default=True)
    if do_commit:
        _commit_release(repo, new_version, use_towncrier)
        # The notes towncrier added, or those written by hand meanwhile
        history_path = build_path("HISTORY.rst")
        history_after = history_path.read_text() if history_path.is_file() else ""
        release_notes = get_new_release_notes(history_before, history_after)
        if not use_towncrier and not release_notes:
            ui.warn(
                "The release commit doesn't update HISTORY.rst: "
                "its release notes are still to be written by hand."
            )
        # Resolve the tag decision
        if do_tag is None:
            do_tag = ui.ask_confirmation("Create the release tag?", default=True)
        if do_tag:
            # If the tag already exists, ask before replacing it
            recreate = True
            if new_version in [tag.name for tag in repo.tags]:
                recreate = ui.ask_confirmation(
                    f'Tag "{new_version}" already exists. Re-create it?',
                    default=True,
                )
            if recreate:
                repo.create_tag(
                    new_version,
                    # An annotated tag needs a message, even without notes
                    message=release_notes or f"Release {new_version}",
                    sign=tag_signing_enabled(repo),
                    force=True,
                )
                click.echo(f'{ui.ok_mark()} Created tag "{new_version}"')
    _print_next_steps(new_version, do_commit, do_tag, use_towncrier)


if __name__ == "__main__":
    cli()

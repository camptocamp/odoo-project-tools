# Copyright 2023 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

import re
import uuid

import click
import jinja2
from git import Repo as GitRepo

from ..exceptions import ProjectConfigException
from ..utils import git, ui
from ..utils.click import global_command_decorators
from ..utils.config import PROJ_CFG_FILE, config
from ..utils.misc import (
    SmartDict,
    copy_file,
    get_docker_image_commit_hashes,
    get_template_path,
)
from ..utils.path import build_path
from ..utils.proj import (
    generate_odoo_config_file,
    get_odoo_version,
    setup_venv,
)


def find_section(content_lines, title) -> tuple[int | None, int | None]:
    """Finds the section in the content and returns the start and end line numbers"""
    start = None
    end = None
    max_idx = len(content_lines) - 1
    for i in range(len(content_lines)):
        # Identify the start of the section
        if (
            start is None
            and content_lines[i].strip() == title
            and i + 1 < max_idx
            and content_lines[i + 1].strip() == "+" * len(title)
        ):
            start = i
        # Identify the end of the section
        elif (
            start is not None
            and content_lines[i].strip()
            and i < max_idx
            and content_lines[i + 1].strip() == "+" * len(content_lines[i].strip())
        ):
            end = i - 1
            break
    # Handle case where end is simply the end of the file
    if start is not None and end is None:
        end = max_idx
    return start, end


TOWNCRIER_MARKER = ".. towncrier release notes start"
UNRELEASED_TITLE = "latest (unreleased)"


def can_convert_history_to_towncrier(history_path):
    """Tell whether setting up towncrier leaves ``history_path`` usable by it.

    It must be missing (the template replaces it), converted already, or have
    the unreleased section that the conversion replaces with the marker.
    """
    if not history_path.is_file():
        return True
    content_lines = history_path.read_text().splitlines()
    if TOWNCRIER_MARKER in content_lines:
        return True
    start, _end = find_section(content_lines, UNRELEASED_TITLE)
    return start is not None


def convert_history_to_towncrier(history_path):
    """Converts the history file from the deprecated format to the new towncrier format

    Essentially, it just removes the latests (unreleased) section, and moves each line
    to a new fragment file.
    """
    content = history_path.read_text()
    content_lines = content.splitlines()

    if TOWNCRIER_MARKER in content_lines:  # pragma: no cover
        return  # Already converted

    ui.echo("Converting history file to towncrier format..")

    start, end = find_section(content_lines, UNRELEASED_TITLE)
    if start is None or end is None:
        ui.echo(
            "No latest (unreleased) section found in history file. Skipping conversion.\n"
            "You will need to manually convert the history file to the towncrier format "
            "and create all the unreleased fragments in the changes.d directory.",
            fg="red",
        )
        return

    # Process each unreleased line and create a news fragment file for it
    section_map = {
        "Features and Improvements": "feat",
        "Bugfixes": "bug",
        "Documentation": "doc",
        "Build": "build",
    }
    section = None
    items: list[tuple[str | None, str, list[str]]] = []
    for line in content_lines[start + 2 : end + 1]:
        # Identify current section header
        if match := re.match(r"\*\*(.*?)\*\*", line.strip()):
            section = match.group(1)
        # If the line is an item, move to a news fragment file
        elif match := re.match(
            r"\* (?:(?P<name>[A-Z][A-Z\d]+-[1-9]\d*): )?(?P<description>.*)",
            line.strip(),
        ):
            fragment_type = section_map.get(section or "", "misc")
            items.append(
                (match.group("name"), fragment_type, [match.group("description")])
            )
        # An indented line continues the item above it (towncrier indents it
        # back under the item's bullet)
        elif items and line[:1].isspace() and line.strip():
            items[-1][2].append(line.strip())
    for name, fragment_type, description_lines in items:
        # "+" makes it an orphan fragment: towncrier doesn't print its name
        fragment_name = name or f"+{str(uuid.uuid4()).split('-')[0]}"
        fragment_path = build_path(f"./changes.d/{fragment_name}.{fragment_type}")
        # Another item of the same ticket gets a counter, as towncrier names it
        counter = 0
        while fragment_path.exists():
            counter += 1
            fragment_path = build_path(
                f"./changes.d/{fragment_name}.{fragment_type}.{counter}"
            )
        fragment_path.parent.mkdir(parents=True, exist_ok=True)
        fragment_path.write_text("\n".join(description_lines) + "\n")
        ui.echo(f"- Created fragment: {fragment_path.name}")

    # Remove the section and replace with the new lines
    template_content = get_template_path("HISTORY.tmpl.rst").read_text()
    template_content_lines = template_content.splitlines()

    # Replace everything up until the end of the last unreleased section with the new
    # lines coming from the template.
    new_content = (
        template_content_lines + [""] + content_lines[end + 1 :]
        if end + 1 < len(content_lines)
        else template_content_lines
    )

    # Write the new content
    history_path.write_text("\n".join(new_content) + "\n")


def get_towncrier_template_files():
    """Return the template files that set up towncrier in a project."""
    return [
        {
            "source": "towncrier.tmpl.toml",
            "destination": build_path("./towncrier.toml"),
            "check": lambda source_path, dest_path: not dest_path.exists(),
        },
        {
            "source": ".towncrier-template.tmpl.rst",
            "destination": build_path(".towncrier-template.rst"),
            "check": lambda source_path, dest_path: not dest_path.exists(),
        },
        {
            "source": "HISTORY.tmpl.rst",
            "destination": build_path("./HISTORY.rst"),
            "check": lambda source_path, dest_path: not dest_path.exists(),
            "fallback": lambda source_path, dest_path: convert_history_to_towncrier(
                dest_path
            ),
        },
    ]


def get_init_template_files(template_version):
    template_files = [
        {
            "source": f".proj.v{template_version}.cfg",
            "destination": build_path(f"./{PROJ_CFG_FILE}"),
            "check": lambda source_path, dest_path: not dest_path.exists(),
        },
    ]
    if template_version == "2":
        template_files.append(
            {
                "source": "docker-compose.override.tmpl.yml",
                "destination": build_path("./docker-compose.override.yml"),
            },
        )
    return template_files


def _backup(dest):
    backup_dest = dest.with_suffix(f"{dest.suffix}.bak")
    ui.echo(f"Backing up existing file {dest} to {backup_dest}")
    copy_file(dest, backup_dest)


def _write_template_files(template_files, template_version=None, backup=True, **opts):
    for item in template_files:
        source = get_template_path(item["source"])
        dest = item["destination"]
        check = item.get("check", lambda *p: True)
        if not check(source, dest):
            if "fallback" in item:
                item["fallback"](source, dest)
            continue
        if var_getter := item.get("variables_getter"):
            getter_opts = SmartDict(opts, version=template_version, backup=backup)
            jinja_template = jinja2.Template(source.read_text(), trim_blocks=True)
            content = jinja_template.render(var_getter(getter_opts))
        else:
            content = source.read_text()
        # Write the file, except if the target already matches the expected content
        if dest.exists() and dest.read_text() == content:
            continue
        elif backup and item.get("backup", True) and dest.exists():
            _backup(dest)
        dest.write_text(content)


def is_towncrier_set_up():
    """Tell whether the project builds its release notes with towncrier.

    Looks for a ``[tool.towncrier]`` table where towncrier itself looks for
    one: ``towncrier.toml``, then ``pyproject.toml``.
    """
    for file_name in ("towncrier.toml", "pyproject.toml"):
        path = build_path(file_name)
        if not path.is_file():
            continue
        if re.search(r"^\[tool\.towncrier\]", path.read_text(), re.MULTILINE):
            return True
    return False


def setup_towncrier(backup=True):
    """Set up towncrier: its configuration, ``HISTORY.rst`` and ``changes.d``.

    An existing ``HISTORY.rst`` is converted: its unreleased entries become
    fragments in ``changes.d``. Returns the paths this may have created or
    changed.
    """
    template_files = get_towncrier_template_files()
    _write_template_files(template_files, backup=backup)
    # towncrier stuff TODO: move to odoo-template?
    fragments_path = build_path("./changes.d")
    gitkeep_path = fragments_path / ".gitkeep"
    if not gitkeep_path.exists():
        fragments_path.mkdir(parents=True, exist_ok=True)
        gitkeep_path.touch()
    return [item["destination"] for item in template_files] + [fragments_path]


def bootstrap_files(template_version, backup=True, **opts):
    # Generate specific templated files
    _write_template_files(
        get_init_template_files(template_version),
        template_version=template_version,
        backup=backup,
        **opts,
    )
    setup_towncrier(backup=backup)


@click.group()
@global_command_decorators
def cli():
    pass


@cli.command()
# TODO: proj_tmpl_ver=2 is deprecated
@click.option(
    "-v",
    "--version",
    "version",
    type=click.Choice(["1", "2"]),
    envvar="PROJ_TMPL_VER",
    show_envvar=True,
    help="Use 1 for a project using the 'old image' format, and 2 for 'new image' (deprecated)",
)
@click.option(
    "-b",
    "--backup",
    "backup",
    help="Backup existing files before overriding them",
    is_flag=True,
    default=True,
)
def init(version, backup, **kw):
    """Initialize a project"""
    click.echo("Preparing project...")
    template_version = version
    if not template_version:
        try:
            template_version = config.template_version
        except ProjectConfigException:
            # `init` also runs on projects with a malformed `.proj.cfg`
            pass
    bootstrap_files(str(template_version or "1"), backup=backup, **kw)


@cli.command()
@click.option(
    "--odoo-hash",
    type=str,
    envvar="ODOO_HASH",
    show_envvar=True,
    help="the commit hash to use for Odoo core. If not provided the docker image will "
    "be introspected, falling back to the head of the project's Odoo version branch.",
)
@click.option(
    "--enterprise-hash",
    type=str,
    envvar="ENTERPRISE_HASH",
    show_envvar=True,
    help="the commit hash to use for Odoo Enterprise. If not provided the docker image "
    "will be introspected, falling back to the head of the project's Odoo version branch.",
)
@click.option(
    "--venv/--no-venv",
    type=bool,
    default=False,
    help="setup a virtual environment usable to work without docker",
)
@click.option(
    "--venv-path",
    type=str,
    default=".venv",
    help="Directory to use for the virtualenv",
)
def checkout_local_odoo(
    odoo_hash=None, enterprise_hash=None, venv=False, venv_path=".venv"
):
    """checkout odoo core and odoo enterprise in the working directory

    This can be used to test odoo core/enterprise patches inside docker (the tool will suggest how to change your
    docker-compose file to mount the checkouts inside the image), or to develop without Docker using the same version
    as the one used in the image.

    To develop without Docker you can call:
    `otools-project checkout-local-odoo --venv --venv-path=.venv`

    This will setup or update a virtual environment in the directory with the required tools installed to run Odoo
    locally (you will still need docker to get the correct versions of the source code, unless you pass the hashes
    on the command line).
    """
    # TODO: proj_tmpl_ver=2 is deprecated (this command is v2-only)
    if config.template_version == 1:
        ui.exit_msg("This command is not support on this project version;")
    odoo_src_dest = config.odoo_src_rel_path / "odoo"
    enterprise_src_dest = config.odoo_src_rel_path / "enterprise"
    if odoo_hash is None or enterprise_hash is None:
        image_odoo_hash, image_enterprise_hash = get_docker_image_commit_hashes()
        odoo_hash = odoo_hash or image_odoo_hash
        enterprise_hash = enterprise_hash or image_enterprise_hash

    # Fall back to the head of the project's odoo version branch
    odoo_version = get_odoo_version()
    fallback_warning = (
        "Unable to find the commit hash of %s; falling back to the head "
        f"of the {odoo_version} branch, which might not match the image."
    )
    if not odoo_hash:
        ui.warn(fallback_warning % "odoo core")
        odoo_hash = odoo_version
    if not enterprise_hash:
        ui.warn(fallback_warning % "odoo enterprise")
        enterprise_hash = odoo_version

    git.get_odoo_core(odoo_hash, dest=odoo_src_dest)
    git.get_odoo_enterprise(enterprise_hash, dest=enterprise_src_dest)

    # Apply odoo/enterprise patches
    # This matches the behavior of the `001_apply_patches` script in the odoo-template
    # https://github.com/camptocamp/odoo-template/blob/99931bbc/%7B%7Bcookiecutter.repo_name%7D%7D/build.d/001_apply_patches
    patches_dir = build_path("./patches")
    if patches_dir.is_dir():
        for patch in patches_dir.glob("**/*.patch"):
            patch_target = (
                config.odoo_src_rel_path / patch.relative_to(patches_dir).parent
            )
            ui.echo(f"Applying patch {patch.name} to {patch_target}")
            target_repo = GitRepo(build_path(patch_target))
            target_repo.git.am("--3way", patch)

    if venv:
        setup_venv(venv_path)
        generate_odoo_config_file(venv_path, odoo_src_dest, enterprise_src_dest)
        ui.echo("\nOdoo is now installed and available in `{venv}/bin/odoo`")
    else:
        ui.echo(
            "\nYou can add the following lines to docker-compose.override.yml, in the odoo service section:"
        )
        ui.echo("""
    volumes:
      - "./src/odoo:/odoo/src/odoo"
      - "./src/enterprise:/odoo/src/enterprise"
      """)
        ui.echo("""
Then run:

docker compose run --rm odoo pip install --user -e /odoo/src/odoo
""")


if __name__ == "__main__":
    cli()

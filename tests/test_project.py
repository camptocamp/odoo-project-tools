# Copyright 2023 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

import os
from pathlib import Path
from unittest import mock

import pytest

from odoo_tools.cli.project import (
    can_convert_history_to_towncrier,
    checkout_local_odoo,
    init,
    is_towncrier_set_up,
)
from odoo_tools.utils.config import config
from odoo_tools.utils.misc import get_template_path
from odoo_tools.utils.path import build_path

from .common import MockSubprocessRun, compare_line_by_line, get_fixture


@pytest.mark.parametrize(
    ("version"),
    [
        pytest.param(
            1,
            marks=pytest.mark.project_setup(proj_tmpl_ver=1),
        ),
        pytest.param(
            2,
            marks=pytest.mark.project_setup(proj_tmpl_ver=2, proj_version="16.0.1.1.0"),
        ),
    ],
)
def test_init(project, version):
    # Drop mocked cfg (necessary to make fake_project_root work before)
    Path(".proj.cfg").unlink()
    config._reload()
    with mock.patch.dict(os.environ, {"PROJ_TMPL_VER": str(version)}, clear=True):
        result = project.invoke(init, catch_exceptions=False)
    paths = (
        ".proj.cfg",
        "changes.d/.gitkeep",
        "towncrier.toml",
        ".towncrier-template.rst",
        "HISTORY.rst",
    )
    for path in paths:
        assert Path(path).exists(), f"`{path}` missing"
    assert Path("docker-compose.override.yml").exists() is (version == 2)

    content = Path(".proj.cfg").read_text()
    expected = get_fixture(f"expected.proj.v{version}.cfg")
    compare_line_by_line(content, expected)
    assert result.exit_code == 0

    autoshare_cache_dir = Path("./.cache/git-autoshare").absolute()
    autoshare_config_dir = Path("./.config/git-autoshare").absolute()
    os.environ["GIT_AUTOSHARE_CACHE_DIR"] = str(autoshare_cache_dir)
    os.environ["GIT_AUTOSHARE_CONFIG_DIR"] = str(autoshare_config_dir)


@pytest.mark.project_setup(proj_tmpl_ver=1)
def test_init_without_proj_cfg_nor_env_override(project):
    """`init` must work on a project that has no `.proj.cfg` yet.

    The template version falls back to the default configuration's: v1.
    """
    Path(".proj.cfg").unlink()
    config._reload()
    with mock.patch.dict(os.environ, {}, clear=True):
        result = project.invoke(init, catch_exceptions=False)
    assert result.exit_code == 0
    assert "template_version = 1" in Path(".proj.cfg").read_text()
    assert not Path("docker-compose.override.yml").exists()


@pytest.mark.project_setup(proj_tmpl_ver=1)
def test_init_proj_conf_already_existing(project):
    orig_content = get_fixture("expected.proj.v1.cfg")
    expected = orig_content + "\nfoo = baz"
    Path(".proj.cfg").write_text(expected)
    Path("docker-compose.override.yml").write_text(
        "version: '9.7'\nservices:\n  odoo:\n    image: odoo:16.0\n"
    )
    result = project.invoke(init, catch_exceptions=False)
    content = Path(".proj.cfg").read_text()
    # original cfg has been preserved
    assert content == expected
    assert not build_path("docker-compose.override.yml.bak").exists()
    assert result.exit_code == 0


@pytest.mark.project_setup(
    proj_tmpl_ver=1,
    extra_files={"HISTORY.rst": get_fixture("fake-deprecated-history.rst")},
)
def test_init_history_file_already_existing(project):
    result = project.invoke(init, catch_exceptions=False)
    assert (
        build_path("changes.d/BS-31.feat").read_text()
        == "Install the ``module_a`` and ``module_b`` modules\n"
    )
    assert (
        build_path("changes.d/BS-32.feat").read_text()
        == "Install the ``module_c`` module\n"
    )
    assert build_path("changes.d/BS-42.bug").read_text() == "Uninstall ``module_d``\n"
    assert not build_path("changes.d/BS-12.feat").exists()
    assert build_path("HISTORY.rst").read_text() == get_fixture(
        "fake-converted-history.rst"
    )
    assert result.exit_code == 0


@pytest.mark.project_setup(
    proj_tmpl_ver=1,
    extra_files={
        "HISTORY.rst": get_fixture("fake-deprecated-history-unreleased-only.rst")
    },
)
def test_init_history_file_unreleased_section_until_eof(project):
    result = project.invoke(init, catch_exceptions=False)
    assert (
        build_path("changes.d/BS-31.feat").read_text()
        == "Install the ``module_a`` module\n"
    )
    build_fragments = list(build_path("changes.d").glob("*.build"))
    assert len(build_fragments) == 1
    assert build_fragments[0].name.startswith("+")
    assert build_fragments[0].read_text() == "Project initialization\n"
    assert (
        build_path("HISTORY.rst").read_text()
        == get_template_path("HISTORY.tmpl.rst").read_text()
    )
    assert result.exit_code == 0


@pytest.mark.project_setup(
    proj_tmpl_ver=1,
    extra_files={
        "HISTORY.rst": (
            "Release History\n"
            "---------------\n\n"
            "latest (unreleased)\n"
            "+++++++++++++++++++\n\n"
            "**Features and Improvements**\n\n"
            "* BS-31: Install ``module_a``\n"
            "* BS-31: Configure ``module_a``, with a description\n"
            "  that goes on over two lines\n"
        )
    },
)
def test_init_history_file_keeps_every_unreleased_item(project):
    """Two items of the same ticket don't overwrite each other's fragment, and
    an item's continuation lines are kept."""
    result = project.invoke(init, catch_exceptions=False)
    assert result.exit_code == 0
    assert build_path("changes.d/BS-31.feat").read_text() == "Install ``module_a``\n"
    assert build_path("changes.d/BS-31.feat.1").read_text() == (
        "Configure ``module_a``, with a description\nthat goes on over two lines\n"
    )


@pytest.mark.project_setup(
    proj_tmpl_ver=1,
    extra_files={"HISTORY.rst": get_fixture("fake-converted-history.rst")},
)
def test_init_history_file_already_existing_but_already_converted(project):
    result = project.invoke(init, catch_exceptions=False)
    assert not build_path("changes.d/BS-31.feat").exists()
    assert not build_path("changes.d/BS-32.feat").exists()
    assert not build_path("changes.d/BS-42.bug").exists()
    assert not build_path("changes.d/BS-12.feat").exists()
    assert build_path("HISTORY.rst").read_text() == get_fixture(
        "fake-converted-history.rst"
    )
    assert result.exit_code == 0


@pytest.mark.project_setup(proj_tmpl_ver=1)
def test_init_version_option_takes_precedence(project):
    """`--version` selects the template version, over the `PROJ_TMPL_VER` env var."""
    Path(".proj.cfg").unlink()
    config._reload()
    with mock.patch.dict(os.environ, {"PROJ_TMPL_VER": "1"}, clear=True):
        result = project.invoke(init, ["--version", "2"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "template_version = 2" in Path(".proj.cfg").read_text()
    assert Path("docker-compose.override.yml").exists()


@pytest.mark.usefixtures("project")
def test_is_towncrier_set_up():
    assert not is_towncrier_set_up()
    # A pyproject.toml that configures other tools only
    Path("pyproject.toml").write_text("[tool.ruff]\nline-length = 88\n")
    assert not is_towncrier_set_up()
    Path("pyproject.toml").write_text('[tool.towncrier]\ndirectory = "changes.d"\n')
    assert is_towncrier_set_up()
    Path("pyproject.toml").unlink()
    Path("towncrier.toml").write_text(
        get_template_path("towncrier.tmpl.toml").read_text()
    )
    assert is_towncrier_set_up()


def test_can_convert_history_to_towncrier(tmp_path):
    history = tmp_path / "HISTORY.rst"
    # A missing HISTORY.rst comes from the template
    assert can_convert_history_to_towncrier(history)
    history.write_text(get_fixture("fake-deprecated-history.rst"))
    assert can_convert_history_to_towncrier(history)
    history.write_text(get_fixture("fake-converted-history.rst"))
    assert can_convert_history_to_towncrier(history)
    # Only released sections, or an unreleased title that isn't a section
    history.write_text("Release History\n---------------\n\n1.0 (2026-01-01)\n++++\n")
    assert not can_convert_history_to_towncrier(history)
    history.write_text("Release History\n---------------\n\nlatest (unreleased)\n")
    assert not can_convert_history_to_towncrier(history)


@pytest.mark.usefixtures("project")
@pytest.mark.project_setup(proj_tmpl_ver=2, proj_version="16.0.1.1.0")
def test_checkout_local_odoo(runner):
    odoo_src_path = build_path(config.odoo_src_rel_path)
    mock_fn = MockSubprocessRun(
        [
            {
                "args": [
                    "git",
                    "clone",
                    "--quiet",
                    "--no-checkout",
                    "git@github.com:odoo/odoo",
                    str(odoo_src_path / "odoo"),
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
            {
                "args": [
                    "git",
                    "-C",
                    str(odoo_src_path / "odoo"),
                    "fetch",
                    "--quiet",
                    "origin",
                    "12345",
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
            {
                "args": [
                    "git",
                    "-C",
                    str(odoo_src_path / "odoo"),
                    "-c",
                    "advice.detachedHead=false",
                    "checkout",
                    "--force",
                    "FETCH_HEAD",
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
            {
                "args": [
                    "git",
                    "clone",
                    "--quiet",
                    "--no-checkout",
                    "git@github.com:odoo/enterprise",
                    str(odoo_src_path / "enterprise"),
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
            {
                "args": [
                    "git",
                    "-C",
                    str(odoo_src_path / "enterprise"),
                    "fetch",
                    "--quiet",
                    "origin",
                    "56789",
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
            {
                "args": [
                    "git",
                    "-C",
                    str(odoo_src_path / "enterprise"),
                    "-c",
                    "advice.detachedHead=false",
                    "checkout",
                    "--force",
                    "FETCH_HEAD",
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
        ]
    )
    with mock.patch("subprocess.run", mock_fn):
        runner.invoke(
            checkout_local_odoo,
            ["--odoo-hash", "12345", "--enterprise-hash", "56789"],
            catch_exceptions=False,
        )


@pytest.mark.usefixtures("project")
@pytest.mark.project_setup(proj_tmpl_ver=2, proj_version="16.0.1.1.0")
def test_local_odoo_venv(runner):
    odoo_src_path = build_path(config.odoo_src_rel_path)
    config_file = build_path("odoo.cfg")

    def create_config():
        config_file.write_text("db_name=testdb\n")

    mock_fn = MockSubprocessRun(
        [
            {
                "args": [
                    "git",
                    "clone",
                    "--quiet",
                    "--no-checkout",
                    "git@github.com:odoo/odoo",
                    str(odoo_src_path / "odoo"),
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
            {
                "args": [
                    "git",
                    "-C",
                    str(odoo_src_path / "odoo"),
                    "fetch",
                    "--quiet",
                    "origin",
                    "12345",
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
            {
                "args": [
                    "git",
                    "-C",
                    str(odoo_src_path / "odoo"),
                    "-c",
                    "advice.detachedHead=false",
                    "checkout",
                    "--force",
                    "FETCH_HEAD",
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
            {
                "args": [
                    "git",
                    "clone",
                    "--quiet",
                    "--no-checkout",
                    "git@github.com:odoo/enterprise",
                    str(odoo_src_path / "enterprise"),
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
            {
                "args": [
                    "git",
                    "-C",
                    str(odoo_src_path / "enterprise"),
                    "fetch",
                    "--quiet",
                    "origin",
                    "56789",
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
            {
                "args": [
                    "git",
                    "-C",
                    str(odoo_src_path / "enterprise"),
                    "-c",
                    "advice.detachedHead=false",
                    "checkout",
                    "--force",
                    "FETCH_HEAD",
                ],
                # "sim_call": sim_touch,
                # "sim_call_args": ["foo"],
            },
            {
                "args": lambda a: (
                    Path(a[0]).name.startswith("python") and a[2] == "ensurepip"
                ),
            },
            {
                "args": lambda a: (
                    str(a[0]).endswith("pip")
                    and str(a[3]).endswith(f"{odoo_src_path}/requirements.txt")
                ),
            },
            {
                "args": lambda a: (
                    str(a[0]).endswith("pip")
                    and a[1:] == ["install", "-r", "local-requirements.txt"]
                )
            },
            {
                "args": lambda a: (
                    str(a[0]).endswith("pip")
                    and str(a[3]).endswith("/requirements.txt")
                )
            },
            {
                "args": lambda a: (
                    str(a[0]).endswith("pip") and a[1:] == ["install", "-e", "."]
                )
            },
            {
                "args": None,
                "sim_call": create_config,
            },  # odoo config file generation, tested elsewhere
        ]
    )
    with mock.patch("subprocess.run", mock_fn):
        runner.invoke(
            checkout_local_odoo,
            [
                "--odoo-hash",
                "12345",
                "--enterprise-hash",
                "56789",
                "--venv",
            ],
            catch_exceptions=False,
        )


def capture_checkout_refs(count=6):
    """Mock `subprocess.run`, capturing the last argument of the next `count` calls

    Returns a ``(refs, mock)`` tuple, where ``refs`` gets filled in as the mock
    is called.
    """
    refs = []

    def record(args):
        refs.append(args[-1])
        return True

    return refs, MockSubprocessRun([{"args": record} for __ in range(count)])


@pytest.mark.usefixtures("project")
@pytest.mark.project_setup(proj_tmpl_ver=2, proj_version="16.0.1.1.0")
def test_checkout_local_odoo_from_env(runner):
    """The hashes can be passed through the environment."""
    odoo_src_path = build_path(config.odoo_src_rel_path)
    refs, mock_fn = capture_checkout_refs()
    with (
        mock.patch("subprocess.run", mock_fn),
        mock.patch.dict(os.environ, {"ODOO_HASH": "12345", "ENTERPRISE_HASH": "56789"}),
    ):
        result = runner.invoke(checkout_local_odoo, [], catch_exceptions=False)
    assert result.exit_code == 0
    assert str(odoo_src_path / "odoo") in refs[0]  # clone
    assert refs[1] == "12345"  # fetch odoo
    assert refs[4] == "56789"  # fetch enterprise


@pytest.mark.usefixtures("project")
@pytest.mark.project_setup(proj_tmpl_ver=2, proj_version="16.0.1.1.0")
def test_checkout_local_odoo_fallback_to_branch(runner):
    """Without hashes, and with no usable image, fall back to the version branch."""
    refs, mock_fn = capture_checkout_refs()
    with (
        mock.patch("subprocess.run", mock_fn),
        mock.patch(
            "odoo_tools.cli.project.get_docker_image_commit_hashes",
            return_value=(None, None),
        ),
    ):
        result = runner.invoke(checkout_local_odoo, [], catch_exceptions=False)
    assert result.exit_code == 0
    # both repositories are fetched on the project's odoo version branch
    assert refs[1] == "16.0"
    assert refs[4] == "16.0"

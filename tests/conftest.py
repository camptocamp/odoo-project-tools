# Copyright 2024 Camptocamp SA (https://www.camptocamp.com).
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import pytest
from click.testing import CliRunner

from odoo_tools.utils import gh
from odoo_tools.utils.config import config
from odoo_tools.utils.proj import get_project_manifest

from .common import make_fake_project_root


@pytest.fixture()
def runner():
    """Fixture to create a Click runner."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        yield runner


@pytest.fixture()
def project(request, runner):
    """Fixture to create a fake project root.

    The options can be passed as a marker on the test function:

    .. code-block:: python

        @pytest.mark.project_setup(
            manifest=dict(odoo_version="16.0"),
            proj_version="16.0.1.1.0",
        )
        @pytest.mark.usefixtures("project")
        def test_something(project):
            pass
    """
    kwargs = {}
    for marker in reversed(list(request.node.iter_markers("project_setup"))):
        kwargs.update(marker.kwargs)
    make_fake_project_root(**kwargs)
    config._reload()
    return runner


@pytest.fixture(
    params=[
        pytest.param(1, marks=pytest.mark.project_setup(proj_tmpl_ver=1)),
        # TODO: proj_tmpl_ver=2 is deprecated
        pytest.param(2, marks=pytest.mark.project_setup(proj_tmpl_ver=2)),
    ],
    ids=[
        "proj_tmpl_ver=1",
        "proj_tmpl_ver=2",
    ],
)
def all_template_versions(project):
    """Fixture to test all versions

    .. code-block:: python

        @pytest.mark.project_setup(
            manifest=dict(odoo_version="16.0"),
            proj_version="16.0.1.1.0",
        )
        @pytest.mark.usefixtures("all_template_versions")
        def test_something(project):
            pass
    """
    return project


@pytest.fixture(autouse=True)
def clear_caches():
    get_project_manifest.cache_clear()


@pytest.fixture(autouse=True)
def skip_update_check(monkeypatch):
    """Disable the update check for every test.

    The tests that exercise the check itself opt in by clearing this
    environment variable in their own fixture.
    """
    monkeypatch.setenv("OTOOLS_SKIP_UPDATE_CHECK", "1")


@pytest.fixture(autouse=True)
def no_gh_cli(monkeypatch):
    """Keep the developer's own GitHub CLI login out of the tests.

    The tests that exercise the ``gh`` fallback patch it back in themselves.
    """
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(gh, "has_exec", lambda name: False)
    gh.get_token.cache_clear()


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch, tmp_path_factory):
    """Run git the same way on every machine, CI included.

    The developer's global and system git configuration is left out (so an
    identity, signing or hooks set there can't make a test pass or fail), and
    a fixed identity is given, for the commits made in repositories that
    don't set one -- such as the clones gitaggregate makes.
    """
    global_config = tmp_path_factory.getbasetemp() / "gitconfig"
    global_config.touch()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@test.com")

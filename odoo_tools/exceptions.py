# Copyright 2023 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)


from click.exceptions import ClickException
from click.exceptions import Exit as _Exit


class PathNotFound(IOError):
    pass


class ProjectRootFolderNotFound(Exception):
    pass


class ProjectConfigException(Exception):
    pass


class InvalidMergesFile(ClickException):
    """A pending-merges file that does not parse.

    A ``ClickException``, so that a command reports it as one line rather than
    a traceback, and a task of :func:`~odoo_tools.utils.ui.run_tasks` shows the
    same line on its row.
    """


class Exit(_Exit):
    def __init__(self, msg, exit_code=1):
        super().__init__(exit_code)
        self.message = msg
        print(self.message)


# TODO: manage exceptions globally and homogeneously.
# See https://stackoverflow.com/questions/45875930/is-there-a-way-to-handle-exceptions-automatically-with-python-click

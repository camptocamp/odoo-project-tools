# Copyright 2024 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

import io
from concurrent.futures import ThreadPoolExecutor
from textwrap import dedent

import pytest
from ruamel.yaml import YAML

from odoo_tools.utils.yaml import (
    append_seq_item_with_comments,
    insert_seq_items_with_comments,
    remove_seq_item_with_comments,
    sequence_item_indent,
    update_yml_file,
    yaml_dump,
    yaml_load,
)


class TestRemoveSeqItemWithComments:
    @staticmethod
    def _roundtrip(src, value):
        """Load ``src``, remove ``value`` from its top-level ``items`` sequence
        and return the re-dumped document."""
        yaml = YAML()
        data = yaml.load(src)
        remove_seq_item_with_comments(data["items"], value)
        buf = io.StringIO()
        yaml.dump(data, buf)
        return buf.getvalue()

    def test_remove_middle_item_keeps_following_comment(self):
        """Removing an item drops its own (preceding) comment block, not the
        next item's."""
        src = dedent(
            """\
            items:
            - a
            # comment for b
            - b
            # comment for c
            - c
            """
        )
        result = self._roundtrip(src, "b")
        expected = dedent(
            """\
            items:
            - a
            # comment for c
            - c
            """
        )
        assert result == expected

    def test_remove_last_item_drops_its_comment(self):
        src = dedent(
            """\
            items:
            - a
            # comment for b
            - b
            # comment for c
            - c
            """
        )
        result = self._roundtrip(src, "c")
        expected = dedent(
            """\
            items:
            - a
            # comment for b
            - b
            """
        )
        assert result == expected

    def test_remove_item_without_its_own_comment(self):
        """An item with no preceding comment is removed cleanly, leaving the
        other comments attached to their own items."""
        src = dedent(
            """\
            items:
            - a
            - b
            # comment for c
            - c
            """
        )
        result = self._roundtrip(src, "b")
        expected = dedent(
            """\
            items:
            - a
            # comment for c
            - c
            """
        )
        assert result == expected

    def test_remove_only_commented_item(self):
        """Removing the single commented item also removes its comment block."""
        src = dedent(
            """\
            items:
            - a
            # comment for b
            - b
            - c
            """
        )
        result = self._roundtrip(src, "b")
        expected = dedent(
            """\
            items:
            - a
            - c
            """
        )
        assert result == expected

    def test_remove_preserves_multiline_comment_blocks(self):
        """The whole multi-line block above the removed item is dropped, and the
        multi-line block above the survivor is kept verbatim."""
        src = dedent(
            """\
            items:
            - a
            # b line 1
            # b line 2
            - b
            # c line 1
            # c line 2
            - c
            """
        )
        result = self._roundtrip(src, "b")
        expected = dedent(
            """\
            items:
            - a
            # c line 1
            # c line 2
            - c
            """
        )
        assert result == expected

    def test_remove_with_blank_lines_between_comments(self):
        """Blank lines belong to the comment block and travel with it: the
        removed item's leading blank+comment go, the survivor's are kept."""
        src = dedent(
            """\
            items:
            - a

            # comment for b
            - b

            # comment for c
            - c
            """
        )
        result = self._roundtrip(src, "b")
        expected = dedent(
            """\
            items:
            - a

            # comment for c
            - c
            """
        )
        assert result == expected

    def test_remove_keeps_trailing_comment_block(self):
        """A comment block trailing the whole list is not anchored to any item
        and stays put when an earlier item is removed."""
        src = dedent(
            """\
            items:
            - a
            - b
            # trailing block
            """
        )
        result = self._roundtrip(src, "a")
        expected = dedent(
            """\
            items:
            - b
            # trailing block
            """
        )
        assert result == expected

    def test_remove_only_item_with_comment_below(self):
        """Removing the sole item empties the list; a comment that trailed it is
        kept (it survives as the emptied list's leading comment) rather than
        being silently dropped."""
        src = dedent(
            """\
            items:
            - a
            # comment below a
            """
        )
        result = self._roundtrip(src, "a")
        assert result == "items:\n# comment below a\n[]\n"

    def test_remove_absent_value_raises_value_error(self):
        yaml = YAML()
        data = yaml.load("items:\n- a\n- b\n")
        with pytest.raises(ValueError):
            remove_seq_item_with_comments(data["items"], "missing")

    def test_remove_first_item_promotes_next_comment_to_leading(self):
        """Removing the first item drops its own comment and the next item's
        block comment becomes the sequence's leading comment."""
        src = dedent(
            """\
            items:
            - a
            # comment for b
            - b
            # comment for c
            - c
            """
        )
        result = self._roundtrip(src, "a")
        expected = dedent(
            """\
            items:
            # comment for b
            - b
            # comment for c
            - c
            """
        )
        assert result == expected

    def test_remove_first_item_drops_its_own_leading_comment(self):
        """A comment above the first item describes it and is removed with it;
        the next item's comment is promoted to leading."""
        src = dedent(
            """\
            items:
            # leading for a
            - a
            # comment for b
            - b
            """
        )
        result = self._roundtrip(src, "a")
        expected = dedent(
            """\
            items:
            # comment for b
            - b
            """
        )
        assert result == expected

    def test_remove_first_item_clears_leading_when_nothing_follows(self):
        """Removing the only-commented first item leaves the survivor with no
        leading comment."""
        src = dedent(
            """\
            items:
            # leading for a
            - a
            - b
            """
        )
        result = self._roundtrip(src, "a")
        expected = dedent(
            """\
            items:
            - b
            """
        )
        assert result == expected

    def test_remove_non_first_item_keeps_leading_comment(self):
        """A leading comment that describes the first item is untouched when a
        later item is removed."""
        src = dedent(
            """\
            items:
            # leading for a
            - a
            # comment for b
            - b
            """
        )
        result = self._roundtrip(src, "b")
        expected = dedent(
            """\
            items:
            # leading for a
            - a
            """
        )
        assert result == expected

    def test_inline_eol_comments_stay_with_their_item(self):
        """Inline (end-of-line) comments belong to their own item; removing one
        item keeps the others' inline comments, indentation included."""
        src = dedent(
            """\
            items:
            - a  # inline a
            - b  # inline b
            - c  # inline c
            """
        )
        result = self._roundtrip(src, "b")
        expected = dedent(
            """\
            items:
            - a  # inline a
            - c  # inline c
            """
        )
        assert result == expected

    def test_inline_and_block_comments_combined(self):
        """An item may carry both an inline comment and a block comment above
        the next item; each is handled independently on removal."""
        src = dedent(
            """\
            items:
            - a  # inline a
            # block for b
            - b
            - c
            """
        )
        result = self._roundtrip(src, "b")
        expected = dedent(
            """\
            items:
            - a  # inline a
            - c
            """
        )
        assert result == expected


class TestInsertSeqItemsWithComments:
    @staticmethod
    def _roundtrip(src, index, values, comment=None):
        """Load ``src``, insert ``values`` at ``index`` of its top-level
        ``items`` sequence and return the re-dumped document."""
        loader = YAML()
        data = loader.load(src)
        insert_seq_items_with_comments(data["items"], index, values, comment=comment)
        buf = io.StringIO()
        loader.dump(data, buf)
        return buf.getvalue()

    def test_insert_keeps_the_block_comment_with_its_item(self):
        """The comment above the item at ``index`` describes that item: it
        stays above it, below the inserted values and their own comment."""
        src = dedent(
            """\
            items:
            - a  # inline a
            # comment for b
            - b
            """
        )
        result = self._roundtrip(src, 1, ["x", "y"], comment=["needed by b"])
        expected = dedent(
            """\
            items:
            - a  # inline a
            # needed by b
            - x
            - y
            # comment for b
            - b
            """
        )
        assert result == expected

    def test_insert_at_the_start_and_at_the_end(self):
        src = dedent(
            """\
            items:
            - a
            """
        )
        assert self._roundtrip(src, 0, ["x"]) == "items:\n- x\n- a\n"
        assert self._roundtrip(src, 1, ["x"]) == "items:\n- a\n- x\n"

    def test_insert_out_of_range(self):
        loader = YAML()
        data = loader.load("items:\n- a\n")
        with pytest.raises(IndexError):
            insert_seq_items_with_comments(data["items"], 2, ["x"])


class TestAppendSeqItemWithComments:
    @staticmethod
    def _roundtrip(src, value, comment=None, comment_indent=""):
        """Load ``src``, append ``value`` to its top-level ``items`` sequence
        and return the re-dumped document."""
        loader = YAML()
        data = loader.load(src)
        append_seq_item_with_comments(
            data["items"], value, comment=comment, comment_indent=comment_indent
        )
        buf = io.StringIO()
        loader.dump(data, buf)
        return buf.getvalue()

    def test_append_after_item_with_block_comment(self):
        """The new item lands at the end, after the previous item's comment
        block -- not in between the block and the item it describes."""
        src = dedent(
            """\
            items:
            - a
            # comment for b
            - b
            """
        )
        result = self._roundtrip(src, "c")
        expected = dedent(
            """\
            items:
            - a
            # comment for b
            - b
            - c
            """
        )
        assert result == expected

    def test_append_to_plain_list(self):
        src = dedent(
            """\
            items:
            - a
            - b
            """
        )
        result = self._roundtrip(src, "c")
        expected = dedent(
            """\
            items:
            - a
            - b
            - c
            """
        )
        assert result == expected

    def test_append_keeps_all_block_comments(self):
        """Every existing comment block stays anchored to its own item."""
        src = dedent(
            """\
            items:
            - a
            # comment for b
            - b
            # comment for c
            - c
            """
        )
        result = self._roundtrip(src, "d")
        expected = dedent(
            """\
            items:
            - a
            # comment for b
            - b
            # comment for c
            - c
            - d
            """
        )
        assert result == expected

    def test_append_keeps_inline_comments(self):
        """Inline (end-of-line) comments stay with their own item."""
        src = dedent(
            """\
            items:
            - a  # inline a
            - b  # inline b
            """
        )
        result = self._roundtrip(src, "c")
        expected = dedent(
            """\
            items:
            - a  # inline a
            - b  # inline b
            - c
            """
        )
        assert result == expected

    def test_append_preserves_multiline_comment_blocks(self):
        src = dedent(
            """\
            items:
            - a
            # b line 1
            # b line 2
            - b
            """
        )
        result = self._roundtrip(src, "c")
        expected = dedent(
            """\
            items:
            - a
            # b line 1
            # b line 2
            - b
            - c
            """
        )
        assert result == expected

    def test_append_with_comment_block(self):
        """A comment block is printed directly above the appended item, after the
        previous item."""
        src = dedent(
            """\
            items:
            - a
            - b
            """
        )
        result = self._roundtrip(src, "c", comment=["the title", "the url"])
        expected = dedent(
            """\
            items:
            - a
            - b
            # the title
            # the url
            - c
            """
        )
        assert result == expected

    def test_append_comment_honors_indent(self):
        """``comment_indent`` is used as the literal prefix of each comment
        line."""
        src = dedent(
            """\
            items:
            - a
            """
        )
        result = self._roundtrip(src, "b", comment=["title"], comment_indent="    ")
        expected = "items:\n- a\n    # title\n- b\n"
        assert result == expected

    def test_append_keeps_leading_comment_indentation(self):
        """The block comment above the *first* item keeps its indentation: it is
        the only one whose column ruamel stores on the token's mark rather than
        inside its value, so it has to be restored by hand."""
        src = dedent(
            """\
            pending:
              items:
                # comment for a
                - a
            """
        )
        loader = YAML()
        loader.indent(mapping=2, sequence=4, offset=2)
        data = loader.load(src)
        append_seq_item_with_comments(
            data["pending"]["items"],
            "b",
            comment=["comment for b"],
            comment_indent="    ",
        )
        buf = io.StringIO()
        loader.dump(data, buf)
        expected = dedent(
            """\
            pending:
              items:
                # comment for a
                - a
                # comment for b
                - b
            """
        )
        assert buf.getvalue() == expected

    def test_append_without_comment_unchanged(self):
        """``comment=None`` still appends with no comment block."""
        src = dedent(
            """\
            items:
            - a
            """
        )
        result = self._roundtrip(src, "b")
        expected = dedent(
            """\
            items:
            - a
            - b
            """
        )
        assert result == expected


def test_sequence_item_indent_matches_how_the_items_are_dumped():
    """A block sequence's dash sits at its parent key's indent, so a comment
    lines up with it two spaces in -- and this must not be worked out by
    configuring the shared dumper, which would re-indent every file written
    afterwards."""
    assert sequence_item_indent() == "  "


class TestRuamelUpstreamCanary:
    """Canaries for ruamel.yaml ticket #377 (mis-handling of block comments
    when removing a sequence item).

    These exercise *raw* ruamel (``CommentedSeq.remove``), NOT our
    ``remove_seq_item_with_comments`` helper, and assert the result we'd get if
    ruamel handled the comments itself. They are expected to FAIL today, so they
    are marked ``xfail(strict=True)``: the day upstream fixes the bug they flip
    to XPASS, which a strict xfail turns into a suite failure -- our signal to
    drop the custom helper and go back to plain ``seq.remove(...)``.

    (Inline end-of-line comments are intentionally not covered: raw ruamel
    already handles those correctly; only block comments are affected.)

    https://sourceforge.net/p/ruamel-yaml/tickets/377/
    """

    @staticmethod
    def _raw_remove(src, value):
        yaml = YAML()
        data = yaml.load(src)
        data["items"].remove(value)  # raw ruamel, no custom comment handling
        buf = io.StringIO()
        yaml.dump(data, buf)
        return buf.getvalue()

    @pytest.mark.xfail(
        strict=True,
        reason="ruamel #377: raw remove keeps the removed item's block comment "
        "and drops the next item's. When this passes, drop our helper.",
    )
    def test_raw_remove_middle_item_keeps_following_comment(self):
        src = dedent(
            """\
            items:
            - a
            # comment for b
            - b
            # comment for c
            - c
            """
        )
        result = self._raw_remove(src, "b")
        expected = dedent(
            """\
            items:
            - a
            # comment for c
            - c
            """
        )
        assert result == expected

    @pytest.mark.xfail(
        strict=True,
        reason="ruamel #377: raw remove of the first item drops the next item's "
        "block comment instead of promoting it. When this passes, drop our helper.",
    )
    def test_raw_remove_first_item_promotes_next_comment(self):
        src = dedent(
            """\
            items:
            - a
            # comment for b
            - b
            # comment for c
            - c
            """
        )
        result = self._raw_remove(src, "a")
        expected = dedent(
            """\
            items:
            # comment for b
            - b
            # comment for c
            - c
            """
        )
        assert result == expected


#: Big enough that two threads reliably interleave inside one parse.
_DOC = "\n".join(
    ["project_id: '1289'", "odoo_version: '16.0'"]
    + [f"key_{i}: value_{i}" for i in range(40)]
)


def _load(__):
    assert yaml_load(_DOC)["odoo_version"] == "16.0"


def _dump(__):
    buffer = io.StringIO()
    yaml_dump({"a": [1, 2, 3], "b": {"c": "d"}}, buffer)
    assert "c: d" in buffer.getvalue()


@pytest.mark.parametrize("operation", [_load, _dump], ids=["load", "dump"])
def test_the_shared_parser_survives_several_threads(operation):
    """ruamel keeps the parser's and the emitter's state on the ``YAML``
    object, so the one this module shares has to be used one thread at a time.

    Without that, `otools-submodule init` failed on whichever submodules
    happened to read the project manifest at the same moment, and said things
    like "'NoneType' object has no attribute 'anchor'" -- nothing that points
    at a shared parser.
    """
    with ThreadPoolExecutor(max_workers=8) as pool:
        # pulling the results re-raises whatever a worker hit
        list(pool.map(operation, range(200)))


def test_the_dump_configuration_does_not_depend_on_what_ran_before():
    """How a file comes out must not depend on what the process wrote earlier.

    The shared dumper is reached by every command; anything that configures it
    in passing decides the formatting of files it knows nothing about.
    """
    assert sequence_item_indent() == "  "


def test_a_pending_merges_file_round_trips_unchanged():
    """Loading and dumping one back must not reindent it.

    The dash of a block sequence sits at its parent key's indent in every one
    of these files. A dumper configured otherwise moves every item two columns,
    turning a one-line edit into a whole-file diff.
    """
    src = dedent(
        """\
        ../odoo/external-src/edi:
          remotes:
            camptocamp: git@github.com:camptocamp/edi.git
            OCA: git@github.com:OCA/edi.git
          target: camptocamp merge-branch-3644-master
          merges:
          - OCA 19.0
          # [19.0][FIX] sale_order_import: propagate line currency
          # https://github.com/OCA/edi/pull/1385
          - OCA refs/pull/1385/head
        """
    )
    buffer = io.StringIO()
    yaml_dump(yaml_load(src), buffer)
    assert buffer.getvalue() == src


def test_writing_a_manifest_does_not_reindent_the_next_file(tmp_path):
    """`update_yml_file` indents its own file; it must not leave the shared
    dumper configured that way for whatever is written next."""
    manifest = tmp_path / "manifest.yml"
    manifest.write_text("langs:\n  - de\n")
    update_yml_file(manifest, {"extra": "y"})
    buffer = io.StringIO()
    yaml_dump(yaml_load("merges:\n- OCA 19.0\n"), buffer)
    assert buffer.getvalue() == "merges:\n- OCA 19.0\n"


def test_writing_a_manifest_does_not_wrap_a_long_line(tmp_path):
    """The shared dumper widens itself because these files hold URLs and patch
    commands; a dumper of its own has to say so too, or a one-line edit comes
    back as a whole-file diff."""
    manifest = tmp_path / "manifest.yml"
    manifest.write_text("langs:\n  - de\n")
    patch = (
        "https://github.com/camptocamp/some-rather-long-repository-name/"
        "pull/12345.patch | git am -3 --keep-non-patch"
    )
    update_yml_file(manifest, {"shell_command_after": [patch]})
    assert f"  - {patch}\n" in manifest.read_text()

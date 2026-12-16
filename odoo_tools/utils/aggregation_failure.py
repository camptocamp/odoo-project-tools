# Copyright 2026 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)
"""Diagnose an aggregation that failed: what failed, why, and what would fix it.

gitaggregate stops at the first command that fails, and leaves the submodule
as that command left it: in the middle of a cherry-pick, of a ``git am`` or of
a merge. The usual reason, for the commits and patches of
``shell_command_after``, is a commit that builds on others the pinned base
doesn't have. This module cleans up after the failure, says what conflicted,
looks for those missing commits and checks that applying them first makes the
rest of the aggregation go through.
"""

import ast
import re
import shlex
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import git
from .os_exec import Command, run

#: How gitaggregate reports the command it gave up on, before re-raising.
_ERROR_CALLING_RE = re.compile(r"> error calling (.+)$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_SHA = r"[0-9a-f]{7,40}"
_SHA_RE = re.compile(rf"\b{_SHA}\b")
#: Commits a commit message points at: "follows up on revision abc123",
#: "(cherry picked from commit abc123)", "X-original-commit: abc123", ...
_MESSAGE_REF_RES = (
    re.compile(rf"\b(?:revision|commit|rev\.?)\s+({_SHA})\b", re.IGNORECASE),
    re.compile(rf"\bX-original-commit:\s*({_SHA})\b", re.IGNORECASE),
)
#: Lines shorter than this are too common to tell which commit added them.
MIN_LINE_LENGTH = 8
#: Missing lines searched per file of a commit: each search walks the history.
MAX_LINES_PER_FILE = 5
#: Prerequisites of prerequisites are looked for this deep.
MAX_DEPTH = 2
MAX_CANDIDATES = 10
#: Lines of the conflict diff kept for the report, per file.
MAX_DIFF_LINES = 40


@dataclass
class FailedCommand:
    """The command gitaggregate gave up on."""

    #: ``shell`` for a line of ``shell_command_after``, ``merge`` for a merge
    #: of the ``merges`` list, ``other`` for anything else (a fetch, a reset).
    kind: str
    text: str
    #: Its position in ``shell_command_after``, for a ``shell`` command.
    index: int | None = None


@dataclass
class Candidate:
    """A commit the failing one may need."""

    sha: str
    subject: str
    reason: str


@dataclass(eq=False)
class AggregationConflict(Exception):
    """An aggregation that stopped on a command that could not be applied.

    Raised once the submodule has been cleaned up: the operation the command
    left in progress has been aborted, so the submodule is back to the state
    just before that command.
    """

    repo_name: str
    command: FailedCommand | None
    #: What was in progress: ``cherry-pick``, ``am`` or ``merge``.
    state: str
    #: The commit that could not be applied, when there is one.
    sha: str | None = None
    subject: str = ""
    files: list[str] = field(default_factory=list)
    diff: str = ""
    #: HEAD once aborted: the state the failing command was applied on.
    head: str = ""
    #: The diff and message of the failing commit, to search prerequisites with.
    patch: str = ""
    message: str = ""
    #: The whole series ``git am`` was applying, to apply it again without
    #: fetching it again (a pull request's ``.patch``).
    mbox: str = ""
    #: The remote the failing commit is fetched from, for the lines to insert.
    upstream: str | None = None
    candidates: list[Candidate] = field(default_factory=list)
    #: Whether the chain (candidates, then the rest of the aggregation) applies;
    #: None when it was not tested.
    chain_ok: bool | None = None
    chain_failed_at: str | None = None
    notes: list[str] = field(default_factory=list)
    #: The :class:`~.pending_merge.Repo` that failed, set by whoever raises it.
    repo: Any = field(default=None, repr=False)

    def __post_init__(self):
        super().__init__(str(self))

    def __str__(self):
        if self.sha:
            what = self.sha[:12]
            if self.subject:
                what += f" ({self.subject})"
            return f"{self.repo_name}: cannot apply {what}"
        if self.command:
            return f"{self.repo_name}: {self.command.text} failed"
        return f"{self.repo_name}: aggregation failed during a {self.state}"

    @property
    def fixable(self) -> bool:
        """Whether inserting the candidates is known to fix the aggregation."""
        return bool(
            self.candidates
            and self.chain_ok
            and self.command
            and self.command.kind == "shell"
            and self.command.index is not None
        )


def parse_failed_command(output: str, shell_commands=()) -> FailedCommand | None:
    """Return the command gitaggregate reports it failed on, from its output.

    gitaggregate logs ``<cwd>> error calling <repr of the command>`` before
    re-raising, in colour: the repr is evaluated back into the command, a
    string for a ``shell_command_after`` line, a tuple for the git commands of
    its own.
    """
    found = None
    for line in _ANSI_RE.sub("", output or "").splitlines():
        if match := _ERROR_CALLING_RE.search(line.strip()):
            found = match.group(1)
    if found is None:
        return None
    try:
        cmd = ast.literal_eval(found)
    except (ValueError, SyntaxError):
        return FailedCommand("other", found)
    if isinstance(cmd, str):
        shell_commands = list(shell_commands)
        index = shell_commands.index(cmd) if cmd in shell_commands else None
        return FailedCommand("shell", cmd, index)
    cmd = [str(part) for part in cmd]
    kind = "merge" if cmd[:2] == ["git", "pull"] else "other"
    return FailedCommand(kind, shlex.join(cmd))


def _git(repo_path, *args, check=True) -> str:
    return run(["git", "-C", str(repo_path), *args], check=check, quiet=True)


def _git_ok(repo_path, *args) -> bool:
    result = Command(["git", "-C", str(repo_path), *args]).run(quiet=True)
    return result.returncode == 0


def _git_path(repo_path, name) -> Path:
    path = Path(_git(repo_path, "rev-parse", "--git-path", name))
    return path if path.is_absolute() else Path(repo_path) / path


def resolve_commit(repo_path, ref) -> str | None:
    """Return the full sha of ``ref`` if it is a commit we have, else None."""
    if not git.commit_exists(repo_path, ref):
        return None
    return _git(repo_path, "rev-parse", "--verify", f"{ref}^{{commit}}")


def is_ancestor(repo_path, ancestor, descendant) -> bool:
    return _git_ok(repo_path, "merge-base", "--is-ancestor", ancestor, descendant)


def inspect_failure(
    repo_name, repo_path, output, shell_commands=()
) -> AggregationConflict | None:
    """Clean up after a failed aggregation and say what failed.

    :param output: what gitaggregate printed, to tell which command failed.
    :returns: the conflict, once the operation in progress has been aborted;
        None when nothing was in progress -- a fetch that failed, say -- for
        the caller to report the original error instead.
    """
    repo_path = Path(repo_path)
    if not (repo_path / ".git").exists():
        return None
    command = parse_failed_command(output, shell_commands)
    cherry_pick_head = _git_path(repo_path, "CHERRY_PICK_HEAD")
    rebase_apply = _git_path(repo_path, "rebase-apply")
    merge_head = _git_path(repo_path, "MERGE_HEAD")
    if cherry_pick_head.exists():
        state = "cherry-pick"
    elif (rebase_apply / "applying").exists() or (rebase_apply / "next").exists():
        state = "am"
    elif merge_head.exists():
        state = "merge"
    else:
        return None
    conflict = AggregationConflict(repo_name=repo_name, command=command, state=state)
    conflict.files = _git(
        repo_path, "diff", "--name-only", "--diff-filter=U"
    ).splitlines()
    conflict.diff = _cap_diff(_git(repo_path, "diff", check=False))
    if state == "cherry-pick":
        conflict.sha = cherry_pick_head.read_text().strip()
        conflict.patch = _git(repo_path, "show", "--format=", conflict.sha)
        conflict.message = _git(repo_path, "log", "-1", "--format=%B", conflict.sha)
        conflict.subject = conflict.message.splitlines()[0] if conflict.message else ""
        _git(repo_path, "cherry-pick", "--abort", check=False)
    elif state == "am":
        _read_am_state(conflict, rebase_apply)
        _git(repo_path, "am", "--abort", check=False)
    else:
        _git(repo_path, "merge", "--abort", check=False)
    conflict.head = _git(repo_path, "rev-parse", "HEAD")
    if command and command.kind == "shell":
        conflict.upstream = _fetch_remote_of(command, shell_commands, conflict.sha)
    return conflict


def _read_am_state(conflict, rebase_apply: Path):
    """Read the patch ``git am`` stopped on, and the series it belongs to."""
    current = int((rebase_apply / "next").read_text().strip())
    last = int((rebase_apply / "last").read_text().strip())
    series = [rebase_apply / f"{number:04d}" for number in range(1, last + 1)]
    conflict.mbox = "".join(p.read_text() for p in series if p.exists())
    patch_file = rebase_apply / f"{current:04d}"
    if not patch_file.exists():
        return
    text = patch_file.read_text()
    if match := re.match(rf"From ({_SHA}) ", text):
        conflict.sha = match.group(1)
    headers, _, body = text.partition("\n\n")
    if match := re.search(r"^Subject: (?:\[PATCH[^\]]*\] )?(.*)$", headers, re.M):
        conflict.subject = match.group(1).strip()
    # The message ends on a ``---`` line, which is the body's first line when
    # the commit has nothing but a subject.
    message, _, diff = f"\n{body}".partition("\n---\n")
    conflict.message = message.strip()
    conflict.patch = diff


def _cap_diff(diff: str) -> str:
    """Keep the head of each file's diff: enough to see the conflict."""
    kept, count = [], 0
    for line in diff.splitlines():
        if line.startswith("diff "):
            count = 0
        count += 1
        if count <= MAX_DIFF_LINES:
            kept.append(line)
        elif count == MAX_DIFF_LINES + 1:
            kept.append("[...]")
    return "\n".join(kept)


def _fetch_remote_of(command, shell_commands, sha) -> str | None:
    """Return the remote of the ``git fetch <remote> <sha>`` line before the
    failing command, if there is one: where the failing commit comes from."""
    if not command.index:
        return None
    previous = list(shell_commands)[command.index - 1].split()
    if previous[:2] != ["git", "fetch"] or len(previous) < 4:
        return None
    if sha and not any(sha.startswith(part) for part in previous[3:]):
        return None
    return previous[2]


def shas_in(lines) -> set[str]:
    """Return the sha-looking words of ``lines``."""
    return {match.group(0) for line in lines for match in _SHA_RE.finditer(line)}


def find_prerequisites(
    repo_path, conflict: AggregationConflict, search_ref: str | None, exclude=()
) -> list[Candidate]:
    """Look for the commits the failing commit needs and the base lacks.

    Two sources, searched for the failing commit and then, up to
    :data:`MAX_DEPTH`, for what they find:

    * the commits its message points at ("follows up on revision ...");
    * for the lines its diff removes or keeps as context but that are absent
      from the file on HEAD, the upstream commit that added them, searched with
      ``git log -S`` between HEAD and ``search_ref``.

    Commits already in HEAD, or already among the pending commits
    (``exclude``), are left out. So are the commits a message points at that
    are not on ``search_ref``: typically the same fix on another branch
    (another Odoo version), which would not apply on this one; its
    counterpart on ``search_ref`` is found through its lines. They are listed
    in the conflict's notes.

    :returns: the candidates, oldest first.
    """
    excluded = set(exclude)
    if conflict.sha:
        excluded.add(conflict.sha)
    found: dict[str, Candidate] = {}
    queue = [(conflict.patch, conflict.message, 0)]
    while queue and len(found) < MAX_CANDIDATES:
        patch, message, depth = queue.pop(0)
        sources = list(_referenced(repo_path, message)) + list(
            _introducing(repo_path, patch, conflict.head, search_ref)
        )
        for sha, reason in sources:
            if sha in found or any(sha.startswith(e) for e in excluded):
                continue
            if conflict.head and is_ancestor(repo_path, sha, conflict.head):
                continue
            if search_ref and not is_ancestor(repo_path, sha, search_ref):
                # Only a message reference can be off the branch: the lines
                # are searched on it.
                excluded.add(sha)
                conflict.notes.append(
                    f"{sha[:12]} ({_subject(repo_path, sha)}), named in a commit"
                    f" message, is not on {_branch_name(search_ref)}: left out"
                )
                continue
            found[sha] = Candidate(sha, _subject(repo_path, sha), reason)
            if depth + 1 < MAX_DEPTH:
                queue.append(
                    (
                        _git(repo_path, "show", "--format=", sha),
                        _git(repo_path, "log", "-1", "--format=%B", sha),
                        depth + 1,
                    )
                )
            if len(found) >= MAX_CANDIDATES:
                break
    return _sorted_oldest_first(
        repo_path, list(found.values()), search_ref, conflict.head
    )


def _branch_name(ref) -> str:
    """``refs/remotes/odoo/16.0`` → ``odoo/16.0``."""
    return ref.removeprefix("refs/remotes/")


def _subject(repo_path, sha) -> str:
    return _git(repo_path, "log", "-1", "--format=%s", sha)


def _referenced(repo_path, message):
    for regex in _MESSAGE_REF_RES:
        for match in regex.finditer(message or ""):
            if sha := resolve_commit(repo_path, match.group(1)):
                yield sha, f"referenced in the message ({match.group(0).strip()})"


def _missing_lines(repo_path, patch, head):
    """Yield ``(path, line)`` for the lines a diff needs that HEAD lacks."""
    for path, lines in _lines_needed(patch).items():
        try:
            current = _git(repo_path, "show", f"{head}:{path}")
        except subprocess.CalledProcessError:
            current = ""
        present = set(current.splitlines())
        missing = [line for line in lines if line not in present]
        for line in missing[:MAX_LINES_PER_FILE]:
            yield path, line


def _lines_needed(patch: str) -> dict[str, list[str]]:
    """Return, per file, the lines a diff removes or keeps as context.

    Those are the lines the file has to hold for the diff to apply.
    """
    needed: dict[str, list[str]] = {}
    path: str | None = None
    in_hunk = False
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            path, in_hunk = None, False
        elif line.startswith("--- "):
            source = line[4:].strip()
            path = source[2:] if source.startswith("a/") else None
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = path is not None
        elif in_hunk and path and line[:1] in ("-", " "):
            text = line[1:]
            if len(text.strip()) >= MIN_LINE_LENGTH:
                lines = needed.setdefault(path, [])
                if text not in lines:
                    lines.append(text)
    return needed


def _introducing(repo_path, patch, head, search_ref):
    """Yield the upstream commits that added the lines HEAD lacks."""
    if not search_ref or not head:
        return
    for path, line in _missing_lines(repo_path, patch, head):
        shas = _git(
            repo_path,
            "log",
            "--format=%H",
            f"-S{line}",
            f"{head}..{search_ref}",
            "--",
            path,
            check=False,
        ).split()
        for sha in shas:
            added = _git(repo_path, "show", "--format=", sha, "--", path, check=False)
            if f"\n+{line}\n" in f"\n{added}\n":
                yield sha, f"adds `{line.strip()[:60]}` to {path}"


def _sorted_oldest_first(repo_path, candidates, search_ref, head=None):
    """Sort the candidates in upstream order, the ones off it by date."""
    positions = {}
    if search_ref and candidates:
        ancestry = _git(
            repo_path,
            "rev-list",
            "--topo-order",
            "--reverse",
            search_ref,
            # Candidates are never in HEAD: no need to walk the history below.
            *([f"^{head}"] if head else []),
            check=False,
        ).splitlines()
        positions = {sha: index for index, sha in enumerate(ancestry)}

    def key(candidate):
        if candidate.sha in positions:
            return (0, positions[candidate.sha])
        timestamp = _git(repo_path, "log", "-1", "--format=%ct", candidate.sha)
        return (1, int(timestamp or 0))

    return sorted(candidates, key=key)


#: The commits of the chain test are thrown away: make them with an identity
#: of their own and unsigned, so that it works whatever the user's git
#: configuration (none at all, or signing that would ask for a passphrase).
_CHAIN_ENV = {
    "GIT_AUTHOR_NAME": "otools",
    "GIT_AUTHOR_EMAIL": "otools@localhost",
    "GIT_COMMITTER_NAME": "otools",
    "GIT_COMMITTER_EMAIL": "otools@localhost",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "commit.gpgsign",
    "GIT_CONFIG_VALUE_0": "false",
}


def check_chain(
    repo_path, conflict: AggregationConflict, shell_commands=(), lines_to_insert=()
):
    """Check that inserting the lines makes the rest of the aggregation apply.

    In a temporary worktree on the state the failing command was run on: run
    ``lines_to_insert`` -- the very lines that would go in the merges file, so
    that a chain found to apply also applies once inserted (a ``git am`` can
    fail where a ``git cherry-pick`` would merge) -- then the failing command
    and every one after it, as gitaggregate does. The worktree sits in a
    directory of its own, so a ``../patches`` the commands write lands in
    there, not in the project.

    :returns: ``(ok, failed_at)``, ``failed_at`` being the line that did not
        apply.
    """
    shell_commands = list(shell_commands)
    command = conflict.command
    if command is None or command.index is None:
        remaining = []
    else:
        remaining = shell_commands[command.index :]
    with tempfile.TemporaryDirectory(prefix="otools-chain-") as tmp:
        worktree = Path(tmp) / "wt"
        _git(repo_path, "worktree", "add", "--detach", str(worktree), conflict.head)
        try:
            for line in lines_to_insert:
                if not _run_in(worktree, line):
                    return False, line
            mbox = Path(tmp) / "series.mbox"
            for position, line in enumerate(remaining):
                if position == 0 and conflict.mbox and "format-patch" not in line:
                    # The series the failing ``git am`` was applying, kept from
                    # its run: applying it again needs no network.
                    mbox.write_text(conflict.mbox)
                    line = f"git am -3 {shlex.quote(str(mbox))}"
                if not _run_in(worktree, line):
                    return False, line
            return True, None
        finally:
            _git(repo_path, "worktree", "remove", "--force", str(worktree), check=False)
            _git(repo_path, "worktree", "prune", check=False)


def _run_in(worktree, line) -> bool:
    """Run a merges file command in ``worktree``, as gitaggregate does."""
    result = Command(["sh", "-c", line], cwd=worktree, env=_CHAIN_ENV).run(quiet=True)
    return result.returncode == 0


def insertion_index(conflict: AggregationConflict, shell_commands) -> int:
    """Where the candidates go: before the failing command, and its fetch."""
    shell_commands = list(shell_commands)
    assert conflict.command and conflict.command.index is not None
    index = conflict.command.index
    if index and conflict.sha:
        previous = shell_commands[index - 1].split()
        if previous[:2] == ["git", "fetch"] and any(
            conflict.sha.startswith(p) for p in previous[3:]
        ):
            index -= 1
    return index


def report_lines(conflict: AggregationConflict, merges_path, lines_to_insert=()):
    """Return the report of a conflict, as plain text lines."""
    out = [f"✗ {conflict}"]
    if conflict.command:
        out.append(f"  Failing line ({merges_path}): {conflict.command.text}")
    if conflict.files:
        out.append(f"  Conflicting files: {', '.join(conflict.files)}")
    if conflict.diff:
        out.extend(f"    {line}" for line in conflict.diff.splitlines())
    for note in conflict.notes:
        out.append(f"  Note: {note}")
    if conflict.candidates:
        out.append("  Missing commits found:")
        out.extend(
            f"    {c.sha[:12]} {c.subject}  ({c.reason})" for c in conflict.candidates
        )
        if conflict.chain_ok:
            out.append(
                "  Chain test: the rest of the aggregation applies on top of them."
            )
        elif conflict.chain_ok is False:
            out.append(f"  Chain test: still fails, at {conflict.chain_failed_at}.")
    elif conflict.command and conflict.command.kind == "shell":
        out.append("  No missing commit found.")
    if lines_to_insert:
        out.append(f"  Lines to insert in {merges_path}:")
        out.extend(f"    {line}" for line in lines_to_insert)
    return out


def push_hint_lines(repo_path, merges_path, target_branch=None):
    """What to do when the conflict is fixed by hand."""
    command = f"otools-submodule push {repo_path}"
    if target_branch:
        command += f" --target-branch {target_branch}"
    return [
        "  Once fixed by hand in the submodule, push it with:",
        f"    {command}",
        f"  {merges_path} is unchanged: the next aggregation will fail again"
        " until it is fixed.",
    ]


def is_shallow(repo_path) -> bool:
    return _git(repo_path, "rev-parse", "--is-shallow-repository") == "true"

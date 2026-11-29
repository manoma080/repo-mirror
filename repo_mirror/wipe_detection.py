"""Detect a destructive source rewrite using commits already in a local Git repository.

The caller supplies a Git runner that accepts an argument list (without ``git``)
 and returns stdout as bytes, raising on failure. It must run in the repository
containing both snapshots and every source ref, with no lazy network fetching.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import tempfile

CONFIG_KEY = 'wipe_detection'
DEFAULT_FILE_LOSS_PERCENT = 75
DEFAULT_COMMIT_LOSS_PERCENT = 75
_FIELDS = frozenset({'file_loss_percent', 'commit_loss_percent'})


class WipeThresholds:
    """How much of the default branch must vanish before a push counts as a wipe.

    Both conditions are percentages of the previous default-branch state: the
    share of that tree's files that must disappear, and the share of its commits
    that must become unreachable from every current source ref.
    """

    __slots__ = ('file_loss_percent', 'commit_loss_percent')

    def __init__(self, file_loss_percent=DEFAULT_FILE_LOSS_PERCENT,
                 commit_loss_percent=DEFAULT_COMMIT_LOSS_PERCENT):
        for value in (file_loss_percent, commit_loss_percent):
            if type(value) is not int or not 1 <= value <= 100:
                raise ValueError('invalid wipe detection thresholds')
        self.file_loss_percent = file_loss_percent
        self.commit_loss_percent = commit_loss_percent

    @classmethod
    def from_config(cls, config):
        """Validate the optional top-level ``wipe_detection`` block, or use defaults."""
        if config is None:
            return cls()
        if not isinstance(config, dict) or set(config) - _FIELDS:
            raise ValueError('invalid wipe detection thresholds')
        values = {}
        for key in sorted(config):
            value = config[key]
            if type(value) is not int or not 1 <= value <= 100:
                raise ValueError('invalid wipe detection thresholds')
            values[key] = value
        return cls(**values)

    def as_dict(self):
        return {'file_loss_percent': self.file_loss_percent,
                'commit_loss_percent': self.commit_loss_percent}

    def __eq__(self, other):
        return isinstance(other, WipeThresholds) and self.as_dict() == other.as_dict()

    def __hash__(self):
        return hash((self.file_loss_percent, self.commit_loss_percent))

    def __repr__(self):
        return f'WipeThresholds(file_loss_percent={self.file_loss_percent}, commit_loss_percent={self.commit_loss_percent})'


@dataclass(frozen=True)
class WipeDetection:
    old_file_count: int
    lost_file_count: int
    old_commit_count: int
    unreachable_commit_count: int
    thresholds: WipeThresholds = field(default_factory=WipeThresholds)

    @property
    def is_wipe(self) -> bool:
        thresholds = self.thresholds
        return bool(self.old_file_count and self.old_commit_count) and (
            self.lost_file_count * 100 >= self.old_file_count * thresholds.file_loss_percent
            and self.unreachable_commit_count * 100 >= self.old_commit_count * thresholds.commit_loss_percent
        )


def detect_wipe(
    run: Callable[[list[str]], bytes],
    old_commit: str,
    new_commit: str,
    source_refs: Iterable[str],
    thresholds=None,
) -> WipeDetection:
    """Compare default trees and old history against all current source refs.

    Pass explicit old/new default commit IDs and the complete source branch/tag
    ref names. Missing objects or invalid refs raise rather than silently
    undercount. Annotated tags are peeled; refs to trees/blobs do not protect
    any commit. File loss is the net drop in default-tree file count.
    """

    if thresholds is None:
        thresholds = WipeThresholds()
    if not isinstance(thresholds, WipeThresholds):
        raise ValueError('invalid wipe detection thresholds')

    def commit_id(value: str) -> str:
        return run(["rev-parse", "--verify", "--end-of-options", value + "^{commit}"]).strip().decode("ascii")

    old = commit_id(old_commit)
    new = commit_id(new_commit)

    def files(commit: str) -> set[bytes]:
        return set(
            filter(None, run(["ls-tree", "-r", "-z", "--name-only", "--full-tree", commit]).split(b"\0"))
        )

    old_files = files(old)
    new_files = files(new)
    old_commits = set(run(["rev-list", old]).splitlines())
    exclusions = set()
    for ref in source_refs:
        if not (ref.startswith("refs/heads/") or ref.startswith("refs/tags/")):
            raise ValueError(f"not a source branch or tag ref: {ref!r}")
        peeled = run(["rev-parse", "--verify", "--end-of-options", ref + "^{}"]).strip().decode("ascii")
        if run(["cat-file", "-t", peeled]).strip() == b"commit":
            exclusions.add(peeled)
    # The runner only accepts argv, not stdin. A private temporary input file and
    # a fixed Git shell alias bridge that interface without hitting ARG_MAX. Only
    # Git-resolved object IDs enter the file; the path is passed as an argument.
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii") as revisions:
        revisions.write(old + "\n")
        revisions.writelines("^" + oid + "\n" for oid in sorted(exclusions))
        revisions.flush()
        lost_commits = run([
            "-c", 'alias.wipe-rev-list=!f() { git rev-list --stdin < "$1"; }; f',
            "wipe-rev-list", revisions.name,
        ]).splitlines()
    return WipeDetection(
        len(old_files), max(0, len(old_files) - len(new_files)), len(old_commits), len(lost_commits), thresholds
    )

import unittest
from unittest.mock import patch

from repo_mirror import repository as mirror

_SOURCE = {"type": "github", "base_url": "https://github.com", "owner": "alice", "name": "demo"}

# The destination is read twice before the switch (existence check and marker
# check), so the switch's own read is the third one. The fake keeps the earlier
# reads stable and varies what the switch and its verification observe.
_SWITCH_READ = 2


class _Src:
    """Minimal source: metadata lookup plus an empty release list."""

    def request(self, method, url, data=None):
        return {
            "id": 11,
            "default_branch": "trunk",
            "clone_url": "https://github.com/alice/demo.git",
        }

    def pages(self, url):
        return []

    def download(self, url, output):
        pass


class _Dst:
    """Destination that lags the push the way GitHub actually does.

    ``absent_at``/``absent_reads``: report no default branch for those reads, as
    a freshly created repository does until the first push is reflected.
    ``stale_reads``: after a PATCH, keep reporting the old default for N reads.
    ``settled`` is the value reported once neither lag applies.
    """

    def __init__(self, *, baseline="main", post_push=None, post_patch="trunk", absent_at=None, absent_reads=0, stale_reads=0):
        self.baseline = baseline
        self.post_push = baseline if post_push is None else post_push
        self.post_patch = post_patch
        self.absent_at = absent_at
        self.absent_reads = absent_reads
        self.stale_reads = stale_reads
        self.reads = 0
        self.post_patch_reads = 0
        self.patches = 0

    def _default(self):
        self.reads += 1
        if self.reads < _SWITCH_READ:
            return self.baseline
        if self.absent_at is not None and self.absent_at <= self.reads < self.absent_at + self.absent_reads:
            return None
        if self.patches:
            self.post_patch_reads += 1
            if self.post_patch_reads <= self.stale_reads:
                return self.baseline
            return self.post_patch
        # Before the patch the reported value is whatever the push left behind:
        # unchanged, selected by the first push, or altered by someone else.
        return self.post_push

    def request(self, method, url, data=None):
        if method == "PATCH":
            self.patches += 1
            return {}
        if method != "GET":
            return {}
        return {
            "id": 22,
            "default_branch": self._default(),
            "description": mirror.source_marker(_SOURCE, "demo"),
        }

    def pages(self, url):
        return []

    def download(self, url, output):
        pass

    def upload(self, *args, **kwargs):
        raise AssertionError("no upload expected")


def _run(dst, *, initial_refs=None, slept=None):
    """Drive mirror_repository with mirror_git replaced by a default-branch switch."""

    def fake_git(clone_url, dest_url, token, update_default, **kwargs):
        kwargs["safety"]["switch_default"]("refs/heads/trunk", initial_refs=initial_refs)

    patches = [
        patch.object(mirror, "mirror_git", fake_git),
        patch.object(mirror, "mirror_releases", lambda *a, **k: None),
        patch.object(mirror.time, "sleep", (slept if slept is not None else (lambda seconds: None))),
    ]
    for p in patches:
        p.start()
    try:
        return mirror.mirror_repository(_SOURCE, "demo", "dest", _Src(), dst, "token")
    finally:
        for p in patches:
            p.stop()


class DefaultBranchSwitchTests(unittest.TestCase):
    def test_absent_default_right_after_the_first_push_is_not_a_change(self):
        """The real bug: a brand-new destination reports no default for a moment."""
        dst = _Dst(post_push="trunk", post_patch="trunk", absent_at=_SWITCH_READ, absent_reads=2)
        slept = []
        _run(dst, initial_refs={"refs/heads/trunk": "a" * 40}, slept=lambda seconds: slept.append(seconds))
        self.assertEqual(dst.patches, 0, "the pushed branch is already the default; nothing to patch")
        self.assertTrue(slept, "an absent default should be re-read, not treated as a change")

    def test_absent_default_on_a_destination_that_had_refs_is_still_a_change(self):
        """Without an empty-destination snapshot there is an earlier state to protect."""
        dst = _Dst(post_push="other", absent_at=_SWITCH_READ, absent_reads=2)
        with self.assertRaisesRegex(RuntimeError, "destination default branch changed; refusing to switch"):
            _run(dst, initial_refs=None)

    def test_stale_read_after_patch_does_not_fail_the_run(self):
        dst = _Dst(stale_reads=2)
        slept = []
        _run(dst, slept=lambda seconds: slept.append(seconds))
        self.assertEqual(dst.patches, 1, "the default should be patched exactly once")
        self.assertTrue(slept, "a stale read should back off before re-reading")

    def test_branch_that_never_converges_still_fails(self):
        dst = _Dst(post_patch="other", stale_reads=10_000)
        with self.assertRaisesRegex(RuntimeError, "destination default branch change not verified"):
            _run(dst)


if __name__ == "__main__":
    unittest.main()

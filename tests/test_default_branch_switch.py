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

    def __init__(self, *, default_branch="trunk"):
        self.default_branch = default_branch

    def request(self, method, url, data=None):
        return {
            "id": 11,
            "default_branch": self.default_branch,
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

    def __init__(
        self,
        *,
        baseline="main",
        post_push=None,
        post_patch="trunk",
        absent_at=None,
        absent_reads=0,
        stale_reads=0,
        placeholder=None,
        placeholder_reads=0,
        switch_read=_SWITCH_READ,
        created_default=None,
    ):
        self.baseline = baseline
        self.post_push = baseline if post_push is None else post_push
        self.post_patch = post_patch
        self.absent_at = absent_at
        self.absent_reads = absent_reads
        self.stale_reads = stale_reads
        self.placeholder = placeholder
        self.placeholder_reads = placeholder_reads
        self.switch_read = switch_read
        self.created_default = created_default
        self.reads = 0
        self.pre_patch_reads = 0
        self.post_patch_reads = 0
        self.patches = 0
        self.patch_payloads = []

    def _default(self):
        self.reads += 1
        if self.reads < self.switch_read:
            return self.baseline
        if self.absent_at is not None and self.absent_at <= self.reads < self.absent_at + self.absent_reads:
            return None
        if self.patches:
            self.post_patch_reads += 1
            if self.post_patch_reads <= self.stale_reads:
                return self.baseline
            return self.post_patch
        self.pre_patch_reads += 1
        if self.pre_patch_reads <= self.placeholder_reads:
            return self.placeholder
        # Before the patch the reported value is whatever the push left behind:
        # unchanged, selected by the first push, or altered by someone else.
        return self.post_push

    def request(self, method, url, data=None):
        if method == "PATCH":
            self.patches += 1
            self.patch_payloads.append(data)
            return {}
        if method == "POST":
            return {
                "id": 22,
                "full_name": f"dest/{data['name']}",
                "default_branch": self.created_default,
                "description": (data or {}).get("description", ""),
            }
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


def _run(dst, *, ref="refs/heads/trunk", initial_refs=None, slept=None, existing_repo=mirror._UNSET, src=None):
    """Drive mirror_repository with mirror_git replaced by a default-branch switch."""

    def fake_git(clone_url, dest_url, token, update_default, **kwargs):
        kwargs["safety"]["switch_default"](ref, initial_refs=initial_refs)

    patches = [
        patch.object(mirror, "mirror_git", fake_git),
        patch.object(mirror, "mirror_releases", lambda *a, **k: None),
        patch.object(mirror.time, "sleep", (slept if slept is not None else (lambda seconds: None))),
    ]
    for p in patches:
        p.start()
    try:
        return mirror.mirror_repository(
            _SOURCE,
            "demo",
            "dest",
            src or _Src(),
            dst,
            "token",
            existing_repo=existing_repo,
        )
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

    def test_placeholder_default_converges_after_first_push(self):
        """A pre-created empty destination may briefly report the account placeholder."""
        src = _Src(default_branch="master")
        existing_repo = {
            "id": 22,
            "default_branch": None,
            "description": mirror.source_marker(_SOURCE, "demo"),
        }
        dst = _Dst(
            baseline=None,
            placeholder="main",
            placeholder_reads=1,
            post_push="master",
            post_patch="master",
            switch_read=1,
        )
        slept = []
        _run(
            dst,
            ref="refs/heads/master",
            initial_refs={"refs/heads/master": "a" * 40},
            slept=slept.append,
            existing_repo=existing_repo,
            src=src,
        )
        self.assertEqual(dst.patches, 0, "placeholder converged to pushed default; nothing to patch")
        self.assertTrue(slept, "a placeholder default should be re-read with backoff")

    def test_placeholder_default_that_never_converges_patches_once(self):
        """If the placeholder stays stale on an empty destination, PATCH once to the pushed branch."""
        src = _Src(default_branch="master")
        existing_repo = {
            "id": 22,
            "default_branch": None,
            "description": mirror.source_marker(_SOURCE, "demo"),
        }
        dst = _Dst(
            baseline="main",
            placeholder="main",
            placeholder_reads=10_000,
            post_push="main",
            post_patch="master",
            switch_read=1,
        )
        slept = []
        _run(
            dst,
            ref="refs/heads/master",
            initial_refs={"refs/heads/master": "a" * 40},
            slept=slept.append,
            existing_repo=existing_repo,
            src=src,
        )
        self.assertEqual(dst.patches, 1)
        self.assertEqual(dst.patch_payloads, [{"default_branch": "master"}])
        self.assertTrue(slept)

    def test_changed_default_on_existing_destination_still_refuses_to_switch(self):
        """A non-empty destination whose default changed elsewhere must still fail."""
        dst = _Dst(baseline="main", post_push="other", post_patch="trunk")
        with self.assertRaisesRegex(RuntimeError, "destination default branch changed; refusing to switch"):
            _run(dst, initial_refs=None)
        self.assertEqual(dst.patches, 0)

    def test_created_destination_placeholder_converges_after_first_push(self):
        """A destination created in the same run may briefly report the placeholder default."""
        src = _Src(default_branch="master")
        dst = _Dst(
            created_default="main",
            placeholder="main",
            placeholder_reads=1,
            post_push="master",
            post_patch="master",
            switch_read=1,
        )
        slept = []
        _run(
            dst,
            ref="refs/heads/master",
            initial_refs={"refs/heads/master": "a" * 40},
            slept=slept.append,
            existing_repo=None,
            src=src,
        )
        default_patches = [p for p in dst.patch_payloads if "default_branch" in (p or {})]
        self.assertEqual(default_patches, [], "placeholder converged to pushed default; nothing to patch")
        self.assertTrue(slept, "a placeholder default should be re-read with backoff")

    def test_created_destination_placeholder_that_never_converges_patches_once(self):
        """If a created destination's placeholder stays stale, PATCH once to the pushed branch."""
        src = _Src(default_branch="master")
        dst = _Dst(
            created_default="main",
            baseline="main",
            placeholder="main",
            placeholder_reads=10_000,
            post_push="main",
            post_patch="master",
            switch_read=1,
        )
        slept = []
        _run(
            dst,
            ref="refs/heads/master",
            initial_refs={"refs/heads/master": "a" * 40},
            slept=slept.append,
            existing_repo=None,
            src=src,
        )
        default_patches = [p for p in dst.patch_payloads if "default_branch" in (p or {})]
        self.assertEqual(default_patches, [{"default_branch": "master"}])
        self.assertTrue(slept)

    def test_created_destination_unexpected_branch_is_refused(self):
        """A created destination reporting an unpushed non-placeholder branch must still fail."""
        src = _Src(default_branch="master")
        dst = _Dst(
            created_default="main",
            post_push="rogue",
            switch_read=1,
        )
        with self.assertRaisesRegex(RuntimeError, "destination default branch changed; refusing to switch"):
            _run(
                dst,
                ref="refs/heads/master",
                initial_refs={"refs/heads/master": "a" * 40},
                existing_repo=None,
                src=src,
            )
        self.assertEqual(dst.patches, 0)


if __name__ == "__main__":
    unittest.main()

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from test_auto_discoveries_onboarding import FakeDestinationAPI, FakeSourceAPI, FakeStore, _http_error

from repo_mirror import cli
from repo_mirror.auto_discoveries_onboarding import (
    ForgejoDestinationOnboardingAdapter,
    GitHubDestinationOnboardingAdapter,
)
from repo_mirror.source_recreate_recovery import (
    LineageCheckResult,
    check_commit_lineage,
    recover_recreated_sources,
)


def _encode(doc):
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True).stdout


def _init_bare_with_commits(root, name, messages, *, base_repo=None):
    bare = Path(root) / f"{name}.git"
    _git(root, "init", "--bare", "-q", str(bare))
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
    work = Path(root) / f"{name}-work"
    if base_repo is not None:
        _git(root, "clone", "-q", str(base_repo), str(work))
    else:
        _git(root, "init", "-q", str(work))
        _git(work, "checkout", "-q", "-b", "main")
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@example.com")
    for msg in messages:
        (work / "file.txt").write_text(msg, encoding="utf-8")
        _git(work, "add", "file.txt")
        _git(work, "commit", "-qm", msg)
    _git(work, "push", "-q", str(bare), "HEAD:refs/heads/main")
    return str(bare)


def _explicit_doc(
    *,
    source_id=101,
    dest_id=5001,
    owner="alice",
    name="demo",
    visibility=None,
    legacy=None,
    extra_repos=(),
    graphql=False,
):
    mirror_cfg = {}
    if dest_id is not None:
        mirror_cfg["id"] = dest_id
    if visibility is not None:
        mirror_cfg["visibility"] = visibility
    if legacy is not None:
        mirror_cfg["legacy"] = legacy
    repos = [
        {
            "source": {"url": f"https://github.com/{owner}/{name}", "id": source_id},
            "mirrors": {"main": mirror_cfg},
        },
        *extra_repos,
    ]
    return {
        "graphql": graphql,
        "destinations": {"main": {"account_type": "personal"}},
        "repositories": repos,
    }


def _live_meta(owner="alice", name="demo", new_id=202, default_branch="main"):
    return {
        "id": new_id,
        "name": name,
        "full_name": f"{owner}/{name}",
        "clone_url": f"https://github.com/{owner}/{name}.git",
        "html_url": f"https://github.com/{owner}/{name}",
        "default_branch": default_branch,
    }


def _dest_repo(dest_owner="dest", dest_name="mirror-alice-demo", dest_id=5001, src_owner="alice", src_name="demo", default_branch="main", marker_override=None):
    marker = marker_override if marker_override is not None else f"[repo-mirror: github:https://github.com/{src_owner}/{src_name}]"
    return {
        "id": dest_id,
        "name": dest_name,
        "full_name": f"{dest_owner}/{dest_name}",
        "private": True,
        "description": marker,
        "default_branch": default_branch,
    }


class CommitLineageTests(unittest.TestCase):
    def _run_lineage(self, dst_url, dst_branch, src_url, src_branch):
        real_run = subprocess.run

        def allow_local_fetch(cmd, *args, **kwargs):
            patched = ["protocol.file.allow=always" if part == "protocol.file.allow=never" else part for part in cmd]
            return real_run(patched, *args, **kwargs)

        with patch("repo_mirror.source_recreate_recovery.subprocess.run", side_effect=allow_local_fetch):
            return check_commit_lineage(dst_url, dst_branch, src_url, src_branch, "tok")

    def test_shared_and_disjoint_and_invalid_branch_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst_bare = _init_bare_with_commits(tmp, "dst", ["c1", "c2"])
            src_shared = _init_bare_with_commits(tmp, "src-shared", ["c3"], base_repo=dst_bare)
            src_disjoint = _init_bare_with_commits(tmp, "src-disjoint", ["other1"])

            ok = self._run_lineage(dst_bare, "main", src_shared, "main")
            self.assertTrue(ok.proven)
            self.assertIsNone(ok.reason)

            disjoint = self._run_lineage(dst_bare, "main", src_disjoint, "main")
            self.assertFalse(disjoint.proven)
            self.assertEqual(disjoint.reason, "recreated source has no shared commit lineage; manual re-pin required")

            missing_branch = self._run_lineage(dst_bare, None, src_shared, "main")
            self.assertFalse(missing_branch.proven)
            self.assertEqual(missing_branch.reason, "recreated source has no default branch; manual re-pin required")

            bad_branch = self._run_lineage(dst_bare, "main", src_shared, "-bad")
            self.assertFalse(bad_branch.proven)
            self.assertEqual(bad_branch.reason, "recreated source has no default branch; manual re-pin required")

            real_run = subprocess.run

            def timeout_on_fetch(cmd, *args, **kwargs):
                if "fetch" in cmd:
                    raise subprocess.TimeoutExpired(cmd, 60)
                return real_run(cmd, *args, **kwargs)

            with patch(
                "repo_mirror.source_recreate_recovery.subprocess.run",
                side_effect=timeout_on_fetch,
            ):
                timed_out = check_commit_lineage(dst_bare, "main", src_shared, "main", "tok")
            self.assertFalse(timed_out.proven)
            self.assertEqual(timed_out.reason, "recreated source lineage check failed; manual re-pin required")


class SourceRecreateRecoveryTests(unittest.TestCase):
    def setUp(self):
        secret = patch.dict("os.environ", {"MIRROR_TIMESTAMP_SECRET": "synthetic-test-only-secret"})
        secret.start()
        self.addCleanup(secret.stop)

    def _run_recovery(
        self,
        doc,
        src_api,
        dst_api,
        *,
        selected_urls=None,
        stamp="20261205T010203Z",
        github_metadata_token="tok",
    ):
        raw = _encode(doc)
        store = FakeStore(raw)
        stream = io.StringIO()
        adapter = GitHubDestinationOnboardingAdapter(dst_api, "dest", "personal")
        creds = {"https://github.com": ("x-access-token", "tok")} if github_metadata_token else {}
        result = recover_recreated_sources(
            raw,
            store,
            lambda _s: src_api,
            adapter,
            creds,
            github_metadata_token=github_metadata_token,
            use_graphql=False,
            selected_urls=selected_urls,
            archive_timestamp=stamp,
            stream=stream,
        )
        return result, store, stream.getvalue()

    def test_recreate_with_lineage_archives_creates_and_repins_pinned_dest(self):
        doc = _explicit_doc(source_id=101, dest_id=5001)
        src = FakeSourceAPI(routes={"https://api.github.com/repos/alice/demo": _live_meta()})
        dst = FakeDestinationAPI(existing={"mirror-alice-demo": _dest_repo()})
        with patch(
            "repo_mirror.source_recreate_recovery.check_commit_lineage",
            return_value=LineageCheckResult(True),
        ):
            result, store, logs = self._run_recovery(doc, src, dst)
        self.assertEqual(len(result.recovered), 1)
        self.assertEqual(result.conflicts, ())
        rec = result.recovered[0]
        self.assertEqual((rec.old_id, rec.new_id), (101, 202))
        self.assertEqual(rec.archive_name, "mirror-alice-demo-wipe-20261205T010203Z")
        self.assertIn("source recreated source_id=101 new_id=202 archive=mirror-alice-demo-wipe-20261205T010203Z", logs)
        self.assertEqual(store.publish_calls, 1)
        published = json.loads(result.config_bytes)
        self.assertEqual(published["repositories"][0]["source"]["id"], 202)
        new_dest_id = published["repositories"][0]["mirrors"]["main"]["id"]
        self.assertNotEqual(new_dest_id, 5001)
        self.assertIn("mirror-alice-demo-wipe-20261205t010203z", dst.repos)
        self.assertIn("mirror-alice-demo", dst.repos)
        self.assertFalse(dst.actions["mirror-alice-demo"])

    def test_recreate_without_destination_pin_records_d11_conflict(self):
        doc = _explicit_doc(source_id=101, dest_id=None)
        src = FakeSourceAPI(routes={"https://api.github.com/repos/alice/demo": _live_meta()})
        dst = FakeDestinationAPI(existing={"mirror-alice-demo": _dest_repo()})
        result, store, _ = self._run_recovery(doc, src, dst)
        self.assertEqual(result.recovered, ())
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(
            result.conflicts[0].reason,
            "recreated source requires pinned destination id; manual re-pin required",
        )
        self.assertEqual(store.publish_calls, 0)
        self.assertEqual(dst.calls, [])

    def test_retired_unpinned_dest_returns_d11_conflict_not_rename(self):
        doc = _explicit_doc(source_id=101, dest_id=None)
        src = FakeSourceAPI(routes={"https://api.github.com/repos/alice/demo": _live_meta()})
        dst = FakeDestinationAPI(existing={})
        result, store, _ = self._run_recovery(doc, src, dst)
        self.assertEqual(result.recovered, ())
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(
            result.conflicts[0].reason,
            "recreated source requires pinned destination id; manual re-pin required",
        )
        self.assertEqual(store.publish_calls, 0)
        self.assertEqual(dst.calls, [])

    def test_recreate_without_lineage_records_conflict_and_makes_no_writes(self):
        doc = _explicit_doc(source_id=101, dest_id=5001)
        src = FakeSourceAPI(routes={"https://api.github.com/repos/alice/demo": _live_meta()})
        dst = FakeDestinationAPI(existing={"mirror-alice-demo": _dest_repo()})
        with patch(
            "repo_mirror.source_recreate_recovery.check_commit_lineage",
            return_value=LineageCheckResult(False, "recreated source has no shared commit lineage; manual re-pin required"),
        ):
            result, store, _ = self._run_recovery(doc, src, dst)
        self.assertEqual(result.recovered, ())
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].reason, "recreated source has no shared commit lineage; manual re-pin required")
        self.assertEqual(store.publish_calls, 0)
        self.assertFalse(any(m in ("PATCH", "POST", "PUT") for m, _, _ in dst.calls))

    def test_recreate_missing_default_branch_or_git_timeout_records_conflict(self):
        for reason in (
            "recreated source has no default branch; manual re-pin required",
            "recreated source lineage check failed; manual re-pin required",
        ):
            with self.subTest(reason=reason):
                doc = _explicit_doc(source_id=101, dest_id=5001)
                src = FakeSourceAPI(routes={"https://api.github.com/repos/alice/demo": _live_meta(default_branch=None)})
                dst = FakeDestinationAPI(existing={"mirror-alice-demo": _dest_repo(default_branch=None)})
                with patch(
                    "repo_mirror.source_recreate_recovery.check_commit_lineage",
                    return_value=LineageCheckResult(False, reason),
                ):
                    result, store, _ = self._run_recovery(doc, src, dst)
                self.assertEqual(len(result.conflicts), 1)
                self.assertEqual(result.conflicts[0].reason, reason)
                self.assertEqual(store.publish_calls, 0)

    def test_pinned_source_still_alive_leaves_entry_for_hard_error(self):
        doc = _explicit_doc(source_id=101, dest_id=5001)
        src = FakeSourceAPI(
            routes={
                "https://api.github.com/repos/alice/demo": _live_meta(),
                "https://api.github.com/repositories/101": {"id": 101, "full_name": "alice/old"},
            }
        )
        dst = FakeDestinationAPI(existing={"mirror-alice-demo": _dest_repo()})
        result, store, _ = self._run_recovery(doc, src, dst)
        self.assertEqual(result.recovered, ())
        self.assertEqual(result.conflicts, ())
        self.assertEqual(store.publish_calls, 0)

    def test_deleted_check_non_404_error_records_conflict(self):
        doc = _explicit_doc(source_id=101, dest_id=5001)
        src = FakeSourceAPI(
            routes={
                "https://api.github.com/repos/alice/demo": _live_meta(),
                "https://api.github.com/repositories/101": _http_error("https://api.github.com/repositories/101", 500),
            }
        )
        dst = FakeDestinationAPI(existing={"mirror-alice-demo": _dest_repo()})
        result, store, _ = self._run_recovery(doc, src, dst)
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].reason, "could not confirm upstream repository deletion")
        self.assertEqual(store.publish_calls, 0)

    def test_publication_failure_leaves_archive_and_keeps_old_pin(self):
        doc = _explicit_doc(
            source_id=101,
            dest_id=5001,
            extra_repos=[
                {
                    "source": {"url": "https://github.com/alice/other", "id": 102},
                    "mirrors": {"main": {"id": 5002}},
                }
            ],
        )
        raw = _encode(doc)

        class FailFirstPublishStore(FakeStore):
            def publish(self, expected_sha, replacement):
                self.publish_calls += 1
                if self.publish_calls == 1:
                    raise ValueError("conflict")
                return super().publish(expected_sha, replacement)

        store = FailFirstPublishStore(raw)
        src = FakeSourceAPI(
            routes={
                "https://api.github.com/repos/alice/demo": _live_meta(name="demo", new_id=202),
                "https://api.github.com/repos/alice/other": _live_meta(name="other", new_id=203),
            }
        )
        dst = FakeDestinationAPI(
            existing={
                "mirror-alice-demo": _dest_repo(),
                "mirror-alice-other": _dest_repo(dest_name="mirror-alice-other", dest_id=5002, src_name="other"),
            }
        )
        with patch(
            "repo_mirror.source_recreate_recovery.check_commit_lineage",
            return_value=LineageCheckResult(True),
        ):
            result = recover_recreated_sources(
                raw,
                store,
                lambda _s: src,
                GitHubDestinationOnboardingAdapter(dst, "dest", "personal"),
                {"https://github.com": ("x-access-token", "tok")},
                github_metadata_token="tok",
                use_graphql=False,
                archive_timestamp="20261205T010203Z",
                stream=io.StringIO(),
            )
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(
            result.conflicts[0].reason,
            "recreated source publication failed; archived destination left in place; reconcile manually",
        )
        self.assertEqual(len(result.recovered), 1)
        self.assertEqual(result.recovered[0].name, "other")
        self.assertIn("mirror-alice-demo-wipe-20261205t010203z", dst.repos)
        published = json.loads(result.config_bytes)
        self.assertEqual(published["repositories"][0]["source"]["id"], 101)
        self.assertEqual(published["repositories"][1]["source"]["id"], 203)

    def test_retry_idempotent_when_dest_already_renamed_pinned_dest(self):
        doc = _explicit_doc(source_id=101, dest_id=5001)
        src = FakeSourceAPI(routes={"https://api.github.com/repos/alice/demo": _live_meta()})
        archived = _dest_repo(dest_name="mirror-alice-demo-wipe-20261205T000000Z", dest_id=5001)

        class ArchiveLookupDestAPI(FakeDestinationAPI):
            def request(self, method, url, data=None):
                if method == "GET" and url == "https://api.github.com/repositories/5001":
                    return dict(archived)
                return super().request(method, url, data)

        dst = ArchiveLookupDestAPI(existing={"mirror-alice-demo-wipe-20261205t000000z": archived})
        with patch(
            "repo_mirror.source_recreate_recovery.check_commit_lineage",
            return_value=LineageCheckResult(True),
        ):
            result, store, _ = self._run_recovery(doc, src, dst)
        self.assertEqual(len(result.recovered), 1)
        self.assertEqual(result.recovered[0].archive_name, "mirror-alice-demo-wipe-20261205T000000Z")
        self.assertFalse(any(m == "PATCH" for m, _, _ in dst.calls))
        self.assertEqual(store.publish_calls, 1)

    def test_retry_fails_closed_when_unpinned_new_dest_exists_after_partial_publish(self):
        doc = _explicit_doc(source_id=101, dest_id=5001)
        src = FakeSourceAPI(routes={"https://api.github.com/repos/alice/demo": _live_meta()})
        dst = FakeDestinationAPI(existing={"mirror-alice-demo": _dest_repo(dest_id=9999)})
        result, store, _ = self._run_recovery(doc, src, dst)
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].reason, "recreated source destination identity mismatch")
        self.assertEqual(store.publish_calls, 0)

    def test_archive_name_collision_refuses_before_rename_or_publish(self):
        doc = _explicit_doc(source_id=101, dest_id=5001)
        src = FakeSourceAPI(routes={"https://api.github.com/repos/alice/demo": _live_meta()})
        dst = FakeDestinationAPI(
            existing={
                "mirror-alice-demo": _dest_repo(),
                "mirror-alice-demo-wipe-20261205t010203z": _dest_repo(
                    dest_name="mirror-alice-demo-wipe-20261205T010203Z", dest_id=5999
                ),
            }
        )
        with patch(
            "repo_mirror.source_recreate_recovery.check_commit_lineage",
            return_value=LineageCheckResult(True),
        ):
            result, store, _ = self._run_recovery(doc, src, dst)
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].reason, "recreated source archive name already exists")
        self.assertEqual(store.publish_calls, 0)
        self.assertFalse(any(m == "PATCH" for m, _, _ in dst.calls))

    def test_legacy_binding_entry_refuses_auto_recovery(self):
        doc = _explicit_doc(
            source_id=101,
            dest_id=5001,
            legacy={
                "source_owner": "old",
                "source_name": "demo",
                "destination_name": "mirror-alice-demo",
                "signature": "a" * 64,
            },
        )
        src = FakeSourceAPI(routes={"https://api.github.com/repos/alice/demo": _live_meta()})
        dst = FakeDestinationAPI(existing={"mirror-alice-demo": _dest_repo()})
        result, store, _ = self._run_recovery(doc, src, dst)
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].reason, "recreated source with legacy binding requires manual reconciliation")
        self.assertEqual(store.publish_calls, 0)

    def test_marker_mismatch_refuses_archive_rename(self):
        doc = _explicit_doc(source_id=101, dest_id=5001)
        src = FakeSourceAPI(routes={"https://api.github.com/repos/alice/demo": _live_meta()})
        dst = FakeDestinationAPI(existing={"mirror-alice-demo": _dest_repo(marker_override="unrelated")})
        result, store, _ = self._run_recovery(doc, src, dst)
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].reason, "destination collision: repository has no matching source marker")
        self.assertEqual(store.publish_calls, 0)
        self.assertFalse(any(m == "PATCH" for m, _, _ in dst.calls))

    def test_gitlab_unaffected_and_forgejo_explicit_entries_recover(self):
        doc = {
            "graphql": False,
            "destinations": {"main": {"account_type": "personal"}},
            "repositories": [
                {"source": {"type": "gitlab", "url": "https://gitlab.com/alice/gl", "id": 11}, "mirrors": {"main": {"id": 21}}},
                {"source": {"type": "forgejo", "url": "https://codeberg.org/alice/fj", "id": 12}, "mirrors": {"main": {"id": 22}}},
            ],
        }
        src = FakeSourceAPI(
            routes={
                "https://codeberg.org/api/v1/repos/alice/fj": {
                    "id": 99,
                    "name": "fj",
                    "full_name": "alice/fj",
                    "clone_url": "https://codeberg.org/alice/fj.git",
                    "default_branch": "main",
                },
            }
        )
        dst = FakeDestinationAPI(
            existing={
                "mirror-alice-fj": _dest_repo(
                    dest_name="mirror-alice-fj",
                    dest_id=22,
                    src_owner="alice",
                    src_name="fj",
                    marker_override="[repo-mirror: forgejo:https://codeberg.org/alice/fj]",
                )
            }
        )
        with patch(
            "repo_mirror.source_recreate_recovery.check_commit_lineage",
            return_value=LineageCheckResult(True),
        ):
            result, store, out = self._run_recovery(doc, src, dst)
        self.assertEqual(len(result.recovered), 1)
        self.assertEqual(result.recovered[0].source_type, "forgejo")
        self.assertEqual(result.recovered[0].old_id, 12)
        self.assertEqual(result.recovered[0].new_id, 99)
        self.assertEqual(result.conflicts, ())
        self.assertEqual(store.publish_calls, 1)
        self.assertFalse(any("gitlab" in url for url in src.requests))
        self.assertIn("source recreated source_id=12 new_id=99", out)

    def test_no_github_token_skips_github_sweep_logs_once_and_still_sweeps_forgejo(self):
        doc = {
            "graphql": False,
            "destinations": {"main": {"account_type": "personal"}},
            "repositories": [
                {"source": {"url": "https://github.com/alice/gh", "id": 11}, "mirrors": {"main": {"id": 21}}},
                {"source": {"type": "forgejo", "url": "https://codeberg.org/alice/fj", "id": 12}, "mirrors": {"main": {"id": 22}}},
            ],
        }
        src = FakeSourceAPI(
            routes={
                "https://codeberg.org/api/v1/repos/alice/fj": {
                    "id": 99,
                    "name": "fj",
                    "full_name": "alice/fj",
                    "clone_url": "https://codeberg.org/alice/fj.git",
                    "default_branch": "main",
                },
            }
        )
        dst = FakeDestinationAPI(
            existing={
                "mirror-alice-fj": _dest_repo(
                    dest_name="mirror-alice-fj",
                    dest_id=22,
                    src_owner="alice",
                    src_name="fj",
                    marker_override="[repo-mirror: forgejo:https://codeberg.org/alice/fj]",
                )
            }
        )
        with patch(
            "repo_mirror.source_recreate_recovery.check_commit_lineage",
            return_value=LineageCheckResult(True),
        ):
            result, store, out = self._run_recovery(doc, src, dst, github_metadata_token=None)
        self.assertEqual(len(result.recovered), 1)
        self.assertEqual(result.recovered[0].source_type, "forgejo")
        self.assertEqual(result.conflicts, ())
        self.assertEqual(store.publish_calls, 1)
        self.assertFalse(any("api.github.com" in url for url in src.requests))
        self.assertEqual(
            out.count("source recreate recovery skipped for github sources: no GitHub token available"),
            1,
        )

    def test_forgejo_destination_rename_readback_mismatch_leaves_pin_untouched(self):
        from test_auto_discoveries_forgejo import FakeForgejoAPI

        doc = {
            "destinations": {"local": {}},
            "repositories": [
                {"source": {"type": "forgejo", "url": "https://codeberg.org/alice/demo", "id": 101}, "mirrors": {"local": {"id": 7001}}},
            ],
        }
        raw = _encode(doc)
        store = FakeStore(raw)
        src = FakeSourceAPI(
            routes={
                "https://codeberg.org/api/v1/repos/alice/demo": {
                    "id": 202,
                    "name": "demo",
                    "full_name": "alice/demo",
                    "clone_url": "https://codeberg.org/alice/demo.git",
                    "default_branch": "main",
                },
            }
        )
        fj_dst = FakeForgejoAPI(
            owner="dest",
            existing={
                "demo": {
                    "id": 7001,
                    "name": "demo",
                    "full_name": "dest/demo",
                    "private": True,
                    "description": "repo-mirror-source: codeberg.org/alice/demo",
                    "default_branch": "main",
                }
            },
        )
        fj_dst.rename_readback_override = {"id": 9999}
        adapter = ForgejoDestinationOnboardingAdapter(fj_dst, "dest")
        with patch("repo_mirror.source_recreate_recovery.check_commit_lineage", return_value=LineageCheckResult(True)):
            result = recover_recreated_sources(
                raw,
                store,
                lambda _s: src,
                adapter,
                {"http://127.0.0.1:3000": ("oauth2", fj_dst.token)},
                archive_timestamp="20261205T010203Z",
                stream=io.StringIO(),
            )
        self.assertEqual(result.recovered, ())
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].reason, "recreated source destination rename verification failed")
        self.assertFalse(any(m == "POST" for m, _, _ in fj_dst.calls))
        self.assertEqual(store.publish_calls, 0)

    def test_forgejo_destination_initialized_marker_accepted_and_retry_idempotent(self):
        from test_auto_discoveries_forgejo import FakeForgejoAPI

        for suffix in ("", " [repo-mirror:initializing:v1]", " [repo-mirror:initialized:v1]"):
            with self.subTest(suffix=suffix):
                doc = {
                    "destinations": {"local": {}},
                    "repositories": [
                        {"source": {"type": "forgejo", "url": "https://codeberg.org/alice/demo", "id": 101}, "mirrors": {"local": {"id": 7001}}},
                    ],
                }
                raw = _encode(doc)
                store = FakeStore(raw)
                src = FakeSourceAPI(
                    routes={
                        "https://codeberg.org/api/v1/repos/alice/demo": {
                            "id": 202,
                            "name": "demo",
                            "full_name": "alice/demo",
                            "clone_url": "https://codeberg.org/alice/demo.git",
                            "default_branch": "main",
                        },
                    }
                )
                fj_dst = FakeForgejoAPI(
                    owner="dest",
                    existing={
                        "demo-wipe-20261205T000000Z": {
                            "id": 7001,
                            "name": "demo-wipe-20261205T000000Z",
                            "full_name": "dest/demo-wipe-20261205T000000Z",
                            "private": True,
                            "description": "repo-mirror-source: codeberg.org/alice/demo" + suffix,
                            "default_branch": "main",
                        }
                    },
                )
                adapter = ForgejoDestinationOnboardingAdapter(fj_dst, "dest")
                with patch("repo_mirror.source_recreate_recovery.check_commit_lineage", return_value=LineageCheckResult(True)):
                    result = recover_recreated_sources(
                        raw,
                        store,
                        lambda _s, s=src: s,
                        adapter,
                        {"http://127.0.0.1:3000": ("oauth2", fj_dst.token)},
                        archive_timestamp="20261205T010203Z",
                        stream=io.StringIO(),
                    )
                self.assertEqual(len(result.recovered), 1)
                self.assertEqual(result.recovered[0].archive_name, "demo-wipe-20261205T000000Z")
                self.assertFalse(any(m == "PATCH" for m, _, _ in fj_dst.calls))
                self.assertEqual(store.publish_calls, 1)

    def test_forgejo_source_with_custom_port_recovers_on_forgejo_runner(self):
        from test_auto_discoveries_forgejo import FakeForgejoAPI

        doc = {
            "destinations": {"local": {}},
            "repositories": [
                {"source": {"type": "forgejo", "url": "https://forge.example:8443/alice/demo", "id": 101}, "mirrors": {"local": {"id": 7001}}},
            ],
        }
        raw = _encode(doc)
        store = FakeStore(raw)
        src = FakeSourceAPI(
            routes={
                "https://forge.example:8443/api/v1/repos/alice/demo": {
                    "id": 202,
                    "name": "demo",
                    "full_name": "alice/demo",
                    "clone_url": "https://forge.example:8443/alice/demo.git",
                    "default_branch": "main",
                },
            }
        )
        fj_dst = FakeForgejoAPI(
            owner="dest",
            existing={
                "demo": {
                    "id": 7001,
                    "name": "demo",
                    "full_name": "dest/demo",
                    "private": True,
                    "description": "repo-mirror-source: forge.example:8443/alice/demo",
                    "default_branch": "main",
                }
            },
        )
        adapter = ForgejoDestinationOnboardingAdapter(fj_dst, "dest")
        with patch("repo_mirror.source_recreate_recovery.check_commit_lineage", return_value=LineageCheckResult(True)):
            result = recover_recreated_sources(
                raw,
                store,
                lambda _s: src,
                adapter,
                {"http://127.0.0.1:3000": ("oauth2", fj_dst.token)},
                archive_timestamp="20261205T010203Z",
                stream=io.StringIO(),
            )
        self.assertEqual(len(result.recovered), 1)
        self.assertEqual(result.recovered[0].new_id, 202)
        self.assertEqual(store.publish_calls, 1)

    def test_selected_urls_scopes_recovery_to_matching_entries(self):
        doc = _explicit_doc(
            source_id=101,
            dest_id=5001,
            extra_repos=[
                {
                    "source": {"url": "https://github.com/alice/other", "id": 102},
                    "mirrors": {"main": {"id": 5002}},
                }
            ],
        )
        src = FakeSourceAPI(
            routes={
                "https://api.github.com/repos/alice/demo": _live_meta(name="demo", new_id=202),
                "https://api.github.com/repos/alice/other": _live_meta(name="other", new_id=203),
            }
        )
        dst = FakeDestinationAPI(
            existing={
                "mirror-alice-demo": _dest_repo(),
                "mirror-alice-other": _dest_repo(dest_name="mirror-alice-other", dest_id=5002, src_name="other"),
            }
        )
        with patch(
            "repo_mirror.source_recreate_recovery.check_commit_lineage",
            return_value=LineageCheckResult(True),
        ):
            result, _, _ = self._run_recovery(
                doc,
                src,
                dst,
                selected_urls="https://github.com/alice/other",
            )
        self.assertEqual(len(result.recovered), 1)
        self.assertEqual(result.recovered[0].name, "other")
        published = json.loads(result.config_bytes)
        self.assertEqual(published["repositories"][0]["source"]["id"], 101)
        self.assertEqual(published["repositories"][1]["source"]["id"], 203)


class CliRecreateRecoveryTests(unittest.TestCase):
    def setUp(self):
        secret = patch.dict("os.environ", {"MIRROR_TIMESTAMP_SECRET": "synthetic-test-only-secret"})
        secret.start()
        self.addCleanup(secret.stop)

    def test_cli_no_store_local_run_keeps_fail_closed_behavior(self):
        doc = _explicit_doc(source_id=101, dest_id=5001)
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(doc, f)
            f.flush()
            env = {
                "GH_TOKEN": "tok",
                "DESTINATION_OWNER": "dest",
                "MIRROR_TIMESTAMP_SECRET": "synthetic-test-only-secret",
            }
            stderr = io.StringIO()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "get_existing", return_value=_dest_repo()),
                patch.object(cli, "mirror_repository", side_effect=ValueError("source repository id mismatch")),
                redirect_stderr(stderr),
                self.assertRaises(RuntimeError) as exited,
            ):
                cli.main(["--config", f.name])
        self.assertIn("1 repositories failed", str(exited.exception))
        self.assertIn("source repository id mismatch", stderr.getvalue())

    def test_cli_recreate_recovery_without_auto_discoveries_mirrors_in_same_run(self):
        doc = _explicit_doc(
            source_id=101,
            dest_id=5001,
            extra_repos=[
                {
                    "source": {"url": "https://github.com/alice/healthy", "id": 102},
                    "mirrors": {"main": {"id": 5002}},
                }
            ],
        )
        raw = _encode(doc)
        store = FakeStore(raw)
        src = FakeSourceAPI(
            routes={
                "https://api.github.com/repos/alice/demo": _live_meta(name="demo", new_id=202),
                "https://api.github.com/repos/alice/healthy": _live_meta(name="healthy", new_id=102),
            }
        )
        dst = FakeDestinationAPI(
            existing={
                "mirror-alice-demo": _dest_repo(),
                "mirror-alice-healthy": _dest_repo(dest_name="mirror-alice-healthy", dest_id=5002, src_name="healthy"),
            }
        )
        mirrored = []

        def fake_mirror(source, name, *_args, **_kwargs):
            mirrored.append((name, source.get("mirror", {}).get("source_id")))

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "wb") as f:
                f.write(raw)
            env = {
                "GH_TOKEN": "tok",
                "DESTINATION_OWNER": "dest",
                "MIRROR_MANAGEMENT_REPOSITORY": "dest/mgmt",
                "MIRROR_TIMESTAMP_SECRET": "synthetic-test-only-secret",
            }
            stderr = io.StringIO()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "SourceAPI", return_value=src),
                patch.object(cli, "API", side_effect=[FakeSourceAPI(), dst]),
                patch("repo_mirror.github_migration.store_from_environment", return_value=store),
                patch("repo_mirror.github_migration.transaction_from_environment", return_value=None),
                patch("repo_mirror.source_recreate_recovery.check_commit_lineage", return_value=LineageCheckResult(True)),
                patch.object(cli, "mirror_repository", side_effect=fake_mirror),
                redirect_stderr(stderr),
            ):
                cli.main(["--config", cfg_path])
        self.assertEqual(sorted(mirrored), [("demo", 202), ("healthy", 102)])
        self.assertIn("recovered=1", stderr.getvalue())

    def test_cli_one_conflicted_explicit_entry_does_not_abort_healthy_sibling(self):
        doc = _explicit_doc(
            source_id=101,
            dest_id=5001,
            extra_repos=[
                {
                    "source": {"url": "https://github.com/alice/healthy", "id": 102},
                    "mirrors": {"main": {"id": 5002}},
                }
            ],
        )
        raw = _encode(doc)
        store = FakeStore(raw)
        src = FakeSourceAPI(
            routes={
                "https://api.github.com/repos/alice/demo": _live_meta(name="demo", new_id=202),
                "https://api.github.com/repos/alice/healthy": _live_meta(name="healthy", new_id=102),
            }
        )
        dst = FakeDestinationAPI(
            existing={
                "mirror-alice-demo": _dest_repo(),
                "mirror-alice-healthy": _dest_repo(dest_name="mirror-alice-healthy", dest_id=5002, src_name="healthy"),
            }
        )
        mirrored = []

        def fake_mirror(source, name, *_args, **_kwargs):
            mirrored.append(name)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "wb") as f:
                f.write(raw)
            env = {
                "GH_TOKEN": "tok",
                "DESTINATION_OWNER": "dest",
                "MIRROR_MANAGEMENT_REPOSITORY": "dest/mgmt",
                "MIRROR_TIMESTAMP_SECRET": "synthetic-test-only-secret",
            }
            stderr = io.StringIO()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "SourceAPI", return_value=src),
                patch.object(cli, "API", side_effect=[FakeSourceAPI(), dst]),
                patch("repo_mirror.github_migration.store_from_environment", return_value=store),
                patch("repo_mirror.github_migration.transaction_from_environment", return_value=None),
                patch(
                    "repo_mirror.source_recreate_recovery.check_commit_lineage",
                    return_value=LineageCheckResult(
                        False, "recreated source has no shared commit lineage; manual re-pin required"
                    ),
                ),
                patch.object(cli, "mirror_repository", side_effect=fake_mirror),
                redirect_stderr(stderr),
                self.assertRaises(RuntimeError) as exited,
            ):
                cli.main(["--config", cfg_path])
        self.assertIn("1 repositories failed", str(exited.exception))
        self.assertEqual(mirrored, ["healthy"])
        self.assertIn("recreated source has no shared commit lineage; manual re-pin required", stderr.getvalue())
        self.assertIn("succeeded=1 failed=1", stderr.getvalue())

    def test_cli_rest_metadata_500_does_not_abort_healthy_sibling(self):
        doc = _explicit_doc(
            source_id=101,
            dest_id=5001,
            extra_repos=[
                {
                    "source": {"url": "https://github.com/alice/healthy", "id": 102},
                    "mirrors": {"main": {"id": 5002}},
                }
            ],
        )
        raw = _encode(doc)
        store = FakeStore(raw)
        src = FakeSourceAPI(
            routes={
                "https://api.github.com/repos/alice/demo": _http_error(
                    "https://api.github.com/repos/alice/demo", 500
                ),
                "https://api.github.com/repos/alice/healthy": _live_meta(name="healthy", new_id=102),
            }
        )
        dst = FakeDestinationAPI(
            existing={
                "mirror-alice-demo": _dest_repo(),
                "mirror-alice-healthy": _dest_repo(
                    dest_name="mirror-alice-healthy", dest_id=5002, src_name="healthy"
                ),
            }
        )
        mirrored = []

        def fake_mirror(_source, name, *_args, **_kwargs):
            if name == "demo":
                raise _http_error("https://api.github.com/repos/alice/demo", 500)
            mirrored.append(name)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "wb") as f:
                f.write(raw)
            env = {
                "GH_TOKEN": "tok",
                "DESTINATION_OWNER": "dest",
                "MIRROR_MANAGEMENT_REPOSITORY": "dest/mgmt",
                "MIRROR_TIMESTAMP_SECRET": "synthetic-test-only-secret",
            }
            stderr = io.StringIO()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "SourceAPI", return_value=src),
                patch.object(cli, "API", side_effect=[FakeSourceAPI(), dst]),
                patch("repo_mirror.github_migration.store_from_environment", return_value=store),
                patch("repo_mirror.github_migration.transaction_from_environment", return_value=None),
                patch.object(cli, "mirror_repository", side_effect=fake_mirror),
                redirect_stderr(stderr),
                self.assertRaises(RuntimeError) as exited,
            ):
                cli.main(["--config", cfg_path])
        self.assertIn("1 repositories failed", str(exited.exception))
        self.assertEqual(mirrored, ["healthy"])
        self.assertEqual(store.publish_calls, 0)
        self.assertFalse(any(method in ("PATCH", "POST", "PUT") for method, _, _ in dst.calls))
        self.assertIn("HTTP 500", stderr.getvalue())
        self.assertIn("succeeded=1 failed=1", stderr.getvalue())

    def test_cli_store_read_502_does_not_abort_healthy_sibling(self):
        doc = _explicit_doc(
            source_id=101,
            dest_id=5001,
            extra_repos=[
                {
                    "source": {"url": "https://github.com/alice/healthy", "id": 102},
                    "mirrors": {"main": {"id": 5002}},
                }
            ],
        )
        raw = _encode(doc)

        class FailingReadStore(FakeStore):
            def read(self):
                raise _http_error("https://api.github.com/repos/dest/mgmt/contents/config.json", 502)

        store = FailingReadStore(raw)
        src = FakeSourceAPI(
            routes={
                "https://api.github.com/repos/alice/demo": _live_meta(name="demo", new_id=202),
                "https://api.github.com/repos/alice/healthy": _live_meta(name="healthy", new_id=102),
            }
        )
        dst = FakeDestinationAPI(
            existing={
                "mirror-alice-demo": _dest_repo(),
                "mirror-alice-healthy": _dest_repo(
                    dest_name="mirror-alice-healthy", dest_id=5002, src_name="healthy"
                ),
            }
        )
        mirrored = []

        def fake_mirror(_source, name, *_args, **_kwargs):
            if name == "demo":
                raise ValueError("source repository id mismatch")
            mirrored.append(name)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "wb") as f:
                f.write(raw)
            env = {
                "GH_TOKEN": "tok",
                "DESTINATION_OWNER": "dest",
                "MIRROR_MANAGEMENT_REPOSITORY": "dest/mgmt",
                "MIRROR_TIMESTAMP_SECRET": "synthetic-test-only-secret",
            }
            stderr = io.StringIO()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "SourceAPI", return_value=src),
                patch.object(cli, "API", side_effect=[FakeSourceAPI(), dst]),
                patch("repo_mirror.github_migration.store_from_environment", return_value=store),
                patch("repo_mirror.github_migration.transaction_from_environment", return_value=None),
                patch.object(cli, "mirror_repository", side_effect=fake_mirror),
                redirect_stderr(stderr),
                self.assertRaises(RuntimeError) as exited,
            ):
                cli.main(["--config", cfg_path])
        self.assertIn("1 repositories failed", str(exited.exception))
        self.assertEqual(mirrored, ["healthy"])
        self.assertIn("source repository id mismatch", stderr.getvalue())
        self.assertIn("succeeded=1 failed=1", stderr.getvalue())

    def test_cli_shared_owner_recreate_conflict_exits_nonzero_and_mirrors_sibling(self):
        doc = {
            "graphql": False,
            "destinations": {"main": {"account_type": "personal"}},
            "auto_discoveries": [
                {"url": "https://github.com/Alice", "destination_name_prefix": "mirror-alice", "id": 1}
            ],
            "repositories": [
                {
                    "source": {"url": "https://github.com/Alice/explicit", "id": 101},
                    "mirrors": {"main": {"id": 5001}},
                },
                {
                    "source": {"url": "https://github.com/Alice/healthy", "id": 102},
                    "mirrors": {"main": {"id": 5002}},
                },
            ],
        }
        raw = _encode(doc)
        store = FakeStore(raw)
        src = FakeSourceAPI(
            routes={
                "https://api.github.com/users/Alice": {"id": 1, "login": "Alice", "type": "User"},
                "https://api.github.com/repos/Alice/explicit": _live_meta(
                    owner="Alice", name="explicit", new_id=202
                ),
                "https://api.github.com/repos/Alice/healthy": _live_meta(
                    owner="Alice", name="healthy", new_id=102
                ),
            },
            pages_routes={
                "https://api.github.com/users/Alice/repos?type=owner": [
                    {
                        "id": 202,
                        "name": "explicit",
                        "full_name": "Alice/explicit",
                        "clone_url": "https://github.com/Alice/explicit.git",
                        "private": False,
                    },
                    {
                        "id": 102,
                        "name": "healthy",
                        "full_name": "Alice/healthy",
                        "clone_url": "https://github.com/Alice/healthy.git",
                        "private": False,
                    },
                ]
            },
        )
        dst = FakeDestinationAPI(
            existing={
                "mirror-alice-explicit": _dest_repo(
                    dest_name="mirror-alice-explicit", dest_id=5001, src_owner="Alice", src_name="explicit"
                ),
                "mirror-alice-healthy": _dest_repo(
                    dest_name="mirror-alice-healthy", dest_id=5002, src_owner="Alice", src_name="healthy"
                ),
            }
        )
        mirrored = []

        def fake_mirror(_source, name, *_args, **_kwargs):
            mirrored.append(name)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "wb") as f:
                f.write(raw)
            env = {
                "GH_TOKEN": "tok",
                "DESTINATION_OWNER": "dest",
                "MIRROR_MANAGEMENT_REPOSITORY": "dest/mgmt",
                "MIRROR_TIMESTAMP_SECRET": "synthetic-test-only-secret",
            }
            stderr = io.StringIO()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "SourceAPI", return_value=src),
                patch.object(cli, "API", side_effect=[FakeSourceAPI(), dst]),
                patch("repo_mirror.github_migration.store_from_environment", return_value=store),
                patch("repo_mirror.github_migration.transaction_from_environment", return_value=None),
                patch(
                    "repo_mirror.source_recreate_recovery.check_commit_lineage",
                    return_value=LineageCheckResult(
                        False, "recreated source has no shared commit lineage; manual re-pin required"
                    ),
                ),
                patch.object(cli, "mirror_repository", side_effect=fake_mirror),
                redirect_stderr(stderr),
                self.assertRaises(RuntimeError) as exited,
            ):
                cli.main(["--config", cfg_path])
        self.assertIn("1 repositories failed", str(exited.exception))
        self.assertEqual(mirrored, ["healthy"])
        self.assertIn("recreated source has no shared commit lineage; manual re-pin required", stderr.getvalue())
        self.assertIn("succeeded=1 failed=1", stderr.getvalue())
        self.assertNotIn("recovered=", stderr.getvalue())

    def test_token_callable_raising_maps_to_conflict_and_continues_batch(self):
        def failing_token():
            raise RuntimeError("token provider unavailable")

        lineage = check_commit_lineage(
            "https://github.com/dest/mirror-alice-demo.git",
            "main",
            "https://github.com/alice/demo.git",
            "main",
            failing_token,
        )
        self.assertFalse(lineage.proven)
        self.assertEqual(lineage.reason, "recreated source lineage check failed; manual re-pin required")

        doc = _explicit_doc(
            source_id=101,
            dest_id=5001,
            extra_repos=[
                {
                    "source": {"url": "https://github.com/alice/healthy", "id": 102},
                    "mirrors": {"main": {"id": 5002}},
                }
            ],
        )
        raw = _encode(doc)
        store = FakeStore(raw)
        src = FakeSourceAPI(
            routes={
                "https://api.github.com/repos/alice/demo": _live_meta(name="demo", new_id=202),
                "https://api.github.com/repos/alice/healthy": _live_meta(name="healthy", new_id=102),
            }
        )
        dst = FakeDestinationAPI(
            existing={
                "mirror-alice-demo": _dest_repo(),
                "mirror-alice-healthy": _dest_repo(
                    dest_name="mirror-alice-healthy", dest_id=5002, src_name="healthy"
                ),
            }
        )
        result = recover_recreated_sources(
            raw,
            store,
            lambda _s: src,
            GitHubDestinationOnboardingAdapter(dst, "dest", "personal"),
            {"https://github.com": ("x-access-token", failing_token)},
            github_metadata_token="tok",
            use_graphql=False,
        )
        self.assertEqual(result.config_bytes, raw)
        self.assertEqual(result.recovered, ())
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(
            result.conflicts[0].reason,
            "recreated source lineage check failed; manual re-pin required",
        )
        self.assertEqual(store.publish_calls, 0)
        self.assertFalse(any(method in ("PATCH", "POST", "PUT") for method, _, _ in dst.calls))

        mirrored = []

        def fake_mirror(_source, name, *_args, **_kwargs):
            mirrored.append(name)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "wb") as f:
                f.write(raw)
            env = {
                "GH_TOKEN": "tok",
                "DESTINATION_OWNER": "dest",
                "MIRROR_MANAGEMENT_REPOSITORY": "dest/mgmt",
                "MIRROR_TIMESTAMP_SECRET": "synthetic-test-only-secret",
            }
            stderr = io.StringIO()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(cli, "SourceAPI", return_value=src),
                patch.object(cli, "API", side_effect=[FakeSourceAPI(), dst]),
                patch("repo_mirror.github_migration.store_from_environment", return_value=store),
                patch("repo_mirror.github_migration.transaction_from_environment", return_value=None),
                patch.object(cli, "AppTokenProvider", side_effect=AssertionError("unused")),
                patch.object(cli, "mirror_repository", side_effect=fake_mirror),
                redirect_stderr(stderr),
                self.assertRaises(RuntimeError) as exited,
            ):
                # Simulate callable token raising inside cli.main via recover_recreated_sources
                original_recover = recover_recreated_sources

                def recover_with_raising_token(cfg_b, st, sc, adapter, _creds, **kw):
                    return original_recover(
                        cfg_b,
                        st,
                        sc,
                        adapter,
                        {"https://github.com": ("x-access-token", failing_token)},
                        **kw,
                    )

                with patch("repo_mirror.source_recreate_recovery.recover_recreated_sources", side_effect=recover_with_raising_token):
                    cli.main(["--config", cfg_path])
        self.assertIn("1 repositories failed", str(exited.exception))
        self.assertEqual(mirrored, ["healthy"])
        self.assertIn("recreated source lineage check failed; manual re-pin required", stderr.getvalue())
        self.assertIn("succeeded=1 failed=1", stderr.getvalue())

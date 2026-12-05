"""Tests for multiple destinations, named authentications, and runner parity."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from repo_mirror import adhoc, cli, forgejo_dispatch, forgejo_schedule, forgejo_sync
from repo_mirror.authentications import resolve_destination_credentials
from repo_mirror.auto_discoveries_onboarding import onboard_auto_discoveries
from repo_mirror.config_named import normalize_config
from repo_mirror.logging_utils import SAFE_ERROR_MESSAGES, error_detail
from scheduler.auto_update import valid_manifest


def _github_doc(
    *,
    auths=None,
    destinations=None,
    default_destination=None,
    repositories=None,
    include_auths=True,
):
    doc = {
        "destinations": destinations
        or {
            "gh-primary": {
                "type": "github",
                "url": "https://github.com",
                "owner": "mirror-owner",
                "auth": "mirrorbot",
            }
        },
        "repositories": repositories if repositories is not None else [],
    }
    if include_auths:
        doc["authentications"] = (
            auths
            if auths is not None
            else {
                "mirrorbot": {
                    "type": "github-app",
                    "app_id": {"from_env": "MIRROR_APP_ID"},
                    "private_key": {"from_env": "MIRROR_APP_PRIVATE_KEY"},
                }
            }
        )
    if default_destination is not None:
        doc["default_destination"] = default_destination
    return doc


def _forgejo_doc(
    *,
    auths=None,
    destinations=None,
    default_destination=None,
    repositories=None,
    include_auths=True,
):
    doc = {
        "destinations": destinations
        or {
            "fj-primary": {
                "type": "forgejo",
                "url": "http://127.0.0.1:3000",
                "owner": "local-owner",
                "auth": "forgejo-local",
            }
        },
        "repositories": repositories if repositories is not None else [],
    }
    if include_auths:
        doc["authentications"] = (
            auths
            if auths is not None
            else {
                "forgejo-local": {
                    "type": "forgejo-token",
                    "token": {"from_env": "FORGEJO_DEST_TOKEN"},
                }
            }
        )
    if default_destination is not None:
        doc["default_destination"] = default_destination
    return doc


class _FakeSourceAPI:
    def __init__(self, token=None):
        self.token = token

    def restrict_origin(self, origin):
        pass

    def request(self, method, url, payload=None):
        if "/repos/alice/one" in url:
            return {"id": 1, "full_name": "alice/one", "default_branch": "main", "private": False}
        return {}


class _FakeGitHubAPI:
    def __init__(self, token=None):
        self.token = token

    def request(self, method, url, payload=None):
        if "/repos/alice/one" in url:
            return {"id": 1, "full_name": "alice/one", "default_branch": "main", "private": False}
        return {}


class AuthAndDestinationsValidationTests(unittest.TestCase):
    def test_accept_multiple_destinations_with_default_and_override(self):
        gh_doc = _github_doc(
            auths={
                "app-a": {
                    "type": "github-app",
                    "app_id": {"from_env": "APP_A_ID"},
                    "private_key": {"from_env": "APP_A_KEY"},
                },
                "app-b": {
                    "type": "github-app",
                    "app_id": {"from_env": "APP_B_ID"},
                    "private_key": {"from_env": "APP_B_KEY"},
                },
            },
            destinations={
                "dest-a": {"type": "github", "url": "https://github.com", "owner": "owner-a", "auth": "app-a"},
                "dest-b": {"type": "github", "url": "https://github.com", "owner": "owner-b", "auth": "app-b"},
            },
            default_destination="dest-a",
            repositories=[
                {
                    "source": {"url": "https://github.com/alice/one", "id": 1},
                    "mirrors": {"dest-a": {"name": "shared-name", "id": 10}, "dest-b": {"name": "shared-name", "id": 20}},
                },
                {
                    "source": {"url": "https://github.com/alice/only-b", "id": 2},
                    "mirrors": {"dest-b": {"name": "only-b", "id": 21}},
                },
            ],
        )
        norm_a = normalize_config(gh_doc)
        self.assertEqual(norm_a["selected_destination"], "dest-a")
        self.assertEqual(len(norm_a["repositories"]), 1)
        self.assertEqual(norm_a["skipped_repositories"], 1)

        norm_b = normalize_config(gh_doc, selected_destination="dest-b")
        self.assertEqual(norm_b["selected_destination"], "dest-b")
        self.assertEqual(len(norm_b["repositories"]), 2)
        self.assertNotIn("skipped_repositories", norm_b)

        fj_doc = _forgejo_doc(
            auths={
                "tok-a": {"type": "forgejo-token", "token": {"from_env": "TOK_A"}},
                "tok-b": {"type": "forgejo-token", "token": {"from_env": "TOK_B"}},
            },
            destinations={
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "owner-a", "auth": "tok-a"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "owner-b", "auth": "tok-b"},
            },
            default_destination="dest-a",
            repositories=[
                {
                    "source": {"url": "https://github.com/alice/one", "id": 1},
                    "mirrors": {"dest-a": {"name": "shared-name", "id": 10}, "dest-b": {"name": "shared-name", "id": 20}},
                },
                {
                    "source": {"url": "https://github.com/alice/only-b", "id": 2},
                    "mirrors": {"dest-b": {"name": "only-b", "id": 21}},
                },
            ],
        )
        self.assertEqual(len(forgejo_sync.normalize_named(fj_doc)), 1)
        self.assertEqual(len(forgejo_sync.normalize_named(fj_doc, selected_destination="dest-b")), 2)
        self.assertTrue(valid_manifest(fj_doc))
        self.assertTrue(valid_manifest(fj_doc, selected_destination="dest-b"))

    def test_accept_single_destination_without_default(self):
        gh_doc = _github_doc(
            repositories=[{"source": {"url": "https://github.com/alice/one", "id": 1}, "mirrors": {"gh-primary": {}}}]
        )
        self.assertEqual(normalize_config(gh_doc)["selected_destination"], "gh-primary")
        fj_doc = _forgejo_doc(
            repositories=[{"source": {"url": "https://github.com/alice/one", "id": 1}, "mirrors": {"fj-primary": {}}}]
        )
        self.assertEqual(len(forgejo_sync.normalize_named(fj_doc)), 1)
        self.assertTrue(valid_manifest(fj_doc))

    def test_accept_legacy_account_type_without_authentications(self):
        gh_doc = _github_doc(
            include_auths=False,
            destinations={"legacy": {"account_type": "organization"}},
            repositories=[{"source": {"url": "https://github.com/alice/one", "id": 1}, "mirrors": {"legacy": {}}}],
        )
        self.assertEqual(normalize_config(gh_doc)["account_type"], "organization")
        self.assertIsNone(resolve_destination_credentials(gh_doc, "legacy"))

        fj_doc = _forgejo_doc(
            include_auths=False,
            destinations={"legacy": {"account_type": "personal"}},
            repositories=[{"source": {"url": "https://github.com/alice/one", "id": 1}, "mirrors": {"legacy": {}}}],
        )
        self.assertEqual(len(forgejo_sync.normalize_named(fj_doc)), 1)
        self.assertTrue(valid_manifest(fj_doc))

    def test_reject_unknown_selected_destination(self):
        gh_doc = _github_doc()
        with self.assertRaisesRegex(ValueError, "unknown selected destination"):
            normalize_config(gh_doc, selected_destination="nope")
        fj_doc = _forgejo_doc()
        with self.assertRaisesRegex(ValueError, "unknown selected destination"):
            forgejo_sync.normalize_named(fj_doc, selected_destination="nope")
        self.assertFalse(valid_manifest(fj_doc, selected_destination="nope"))

    def test_reject_unknown_auth_name(self):
        gh_doc = _github_doc(
            destinations={"d": {"type": "github", "url": "https://github.com", "owner": "o", "auth": "missing"}}
        )
        with self.assertRaisesRegex(ValueError, "unknown authentication"):
            normalize_config(gh_doc)
        fj_doc = _forgejo_doc(
            destinations={"d": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "o", "auth": "missing"}}
        )
        with self.assertRaisesRegex(ValueError, "unknown authentication"):
            forgejo_sync.normalize_named(fj_doc)

    def test_reject_auth_destination_type_mismatch(self):
        gh_doc = _github_doc(
            auths={"tok": {"type": "forgejo-token", "token": {"from_env": "TOK"}}},
            destinations={"d": {"type": "github", "url": "https://github.com", "owner": "o", "auth": "tok"}},
        )
        with self.assertRaisesRegex(ValueError, "authentication provider mismatch"):
            normalize_config(gh_doc)
        fj_doc = _forgejo_doc(
            auths={
                "app": {
                    "type": "github-app",
                    "app_id": {"from_env": "ID"},
                    "private_key": {"from_env": "KEY"},
                }
            },
            destinations={"d": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "o", "auth": "app"}},
        )
        with self.assertRaisesRegex(ValueError, "authentication provider mismatch"):
            forgejo_sync.normalize_named(fj_doc)

    def test_reject_github_app_with_non_github_url(self):
        gh_doc = _github_doc(
            destinations={"d": {"type": "github", "url": "https://ghe.example", "owner": "o", "auth": "mirrorbot"}}
        )
        with self.assertRaisesRegex(ValueError, r"github-app authentication requires https://github\.com"):
            normalize_config(gh_doc)

    def test_reject_forgejo_token_with_non_loopback_url(self):
        fj_doc = _forgejo_doc(
            destinations={
                "d": {"type": "forgejo", "url": "https://forgejo.example", "owner": "o", "auth": "forgejo-local"}
            }
        )
        with self.assertRaisesRegex(ValueError, "forgejo-token authentication requires loopback HTTP URL"):
            forgejo_sync.normalize_named(fj_doc)
        self.assertFalse(valid_manifest(fj_doc))

    def test_reject_missing_env_var(self):
        fj_doc = _forgejo_doc()
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "authentication 'forgejo-local': authentication secret environment variable is missing"):
                resolve_destination_credentials(fj_doc, "fj-primary")

    def test_reject_empty_env_var(self):
        fj_doc = _forgejo_doc()
        with patch.dict(os.environ, {"FORGEJO_DEST_TOKEN": "   "}, clear=True):
            with self.assertRaisesRegex(ValueError, "authentication 'forgejo-local': authentication secret environment variable is empty"):
                resolve_destination_credentials(fj_doc, "fj-primary")

    def test_reject_relative_from_file_path(self):
        fj_doc = _forgejo_doc(
            auths={"forgejo-local": {"type": "forgejo-token", "token": {"from_file": "relative/token"}}}
        )
        with self.assertRaisesRegex(ValueError, "authentication 'forgejo-local': authentication secret file path must be absolute"):
            forgejo_sync.normalize_named(fj_doc)

    def test_reject_from_file_mode_0644(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret_file = Path(tmp) / "token"
            secret_file.write_text("super-secret-token\n", encoding="utf-8")
            secret_file.chmod(0o644)
            fj_doc = _forgejo_doc(
                auths={"forgejo-local": {"type": "forgejo-token", "token": {"from_file": str(secret_file)}}}
            )
            with self.assertRaisesRegex(ValueError, "authentication 'forgejo-local': authentication secret file must be owner-only and not a symlink"):
                resolve_destination_credentials(fj_doc, "fj-primary")

    def test_reject_symlinked_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_file = Path(tmp) / "real-token"
            real_file.write_text("super-secret-token\n", encoding="utf-8")
            real_file.chmod(0o600)
            link_file = Path(tmp) / "link-token"
            link_file.symlink_to(real_file)
            fj_doc = _forgejo_doc(
                auths={"forgejo-local": {"type": "forgejo-token", "token": {"from_file": str(link_file)}}}
            )
            with self.assertRaisesRegex(ValueError, "authentication 'forgejo-local': authentication secret file must be owner-only and not a symlink"):
                resolve_destination_credentials(fj_doc, "fj-primary")

    def test_reject_multiple_destinations_without_default(self):
        gh_doc = _github_doc(
            destinations={
                "d1": {"type": "github", "url": "https://github.com", "owner": "o1", "auth": "mirrorbot"},
                "d2": {"type": "github", "url": "https://github.com", "owner": "o2", "auth": "mirrorbot"},
            }
        )
        with self.assertRaisesRegex(ValueError, "default_destination is required when multiple destinations are declared"):
            normalize_config(gh_doc)

    def test_reject_undeclared_default_destination(self):
        gh_doc = _github_doc(default_destination="nonexistent")
        with self.assertRaisesRegex(ValueError, "unknown default_destination"):
            normalize_config(gh_doc)

    def test_reject_mirrors_key_naming_undeclared_destination(self):
        gh_doc = _github_doc(
            repositories=[{"source": {"url": "https://github.com/alice/one", "id": 1}, "mirrors": {"undeclared": {}}}]
        )
        with self.assertRaisesRegex(ValueError, "mirror destination is not declared"):
            normalize_config(gh_doc)

    def test_reject_empty_mirrors_map(self):
        gh_doc = _github_doc(
            repositories=[{"source": {"url": "https://github.com/alice/one", "id": 1}, "mirrors": {}}]
        )
        with self.assertRaisesRegex(ValueError, "at least one destination mirror is required"):
            normalize_config(gh_doc)

    def test_all_new_safe_error_messages_survive_error_detail(self):
        new_messages = (
            "authentications must be an object",
            "invalid authentication name",
            "invalid authentication configuration",
            "authentications required when destination declares auth",
            "unknown authentication",
            "authentication provider mismatch",
            "github-app authentication requires https://github.com",
            "forgejo-token authentication requires loopback HTTP URL",
            "default_destination is required when multiple destinations are declared",
            "unknown default_destination",
            "unknown selected destination",
            "conflicting destination selection",
            "at least one destination mirror is required",
            "mirror destination is not declared",
            "at least one destination profile is required",
            "invalid destination profile",
            "destination provider mismatch",
            "invalid destination owner",
            "invalid destination auth alias",
            "invalid destination URL",
            "destination profile runtime mismatch",
            "authentication secret environment variable is missing",
            "authentication secret environment variable is empty",
            "authentication secret file path must be absolute",
            "authentication secret file must be owner-only and not a symlink",
            "authentication secret file is unreadable",
            "authentication secret file is empty",
            "authentication secret is invalid",
        )
        for msg in new_messages:
            self.assertIn(msg, SAFE_ERROR_MESSAGES)
            self.assertEqual(error_detail(ValueError(msg)), msg)
            prefixed = f"authentication 'mirrorbot': {msg}"
            self.assertEqual(error_detail(ValueError(prefixed)), prefixed)

    def test_auto_discovery_onboarding_merges_into_existing_other_destination_entry(self):
        doc = _github_doc(
            auths={
                "app-a": {"type": "github-app", "app_id": {"from_env": "A_ID"}, "private_key": {"from_env": "A_KEY"}},
                "app-b": {"type": "github-app", "app_id": {"from_env": "B_ID"}, "private_key": {"from_env": "B_KEY"}},
            },
            destinations={
                "dest-a": {"type": "github", "url": "https://github.com", "owner": "owner-a", "auth": "app-a"},
                "dest-b": {"type": "github", "url": "https://github.com", "owner": "owner-b", "auth": "app-b"},
            },
            default_destination="dest-a",
            repositories=[
                {
                    "source": {"url": "https://github.com/Alice/alpha", "id": 101},
                    "mirrors": {"dest-a": {"name": "mirror-Alice-alpha", "id": 7001, "visibility": "private"}},
                    "discovered_by": "https://github.com/Alice",
                }
            ],
        )
        doc["auto_discoveries"] = [{"url": "https://github.com/Alice", "id": 50}]
        raw_bytes = (json.dumps(doc, indent=2) + "\n").encode("utf-8")

        class _MemStore:
            def __init__(self, initial):
                self.data = initial
                self.rev = "rev-1"

            def read(self):
                return self.data, self.rev

            def publish(self, expected_rev, new_bytes):
                assert expected_rev == self.rev
                self.data = new_bytes
                self.rev = "rev-2"

        store = _MemStore(raw_bytes)

        class _DiscoverySource:
            def request(self, method, url):
                if url == "https://api.github.com/users/Alice":
                    return {"id": 50, "login": "Alice", "type": "User"}
                if url.startswith("https://api.github.com/users/Alice/repos"):
                    return [{"id": 101, "name": "alpha", "full_name": "Alice/alpha", "html_url": "https://github.com/Alice/alpha", "clone_url": "https://github.com/Alice/alpha.git", "private": False, "archived": False, "fork": False}]
                raise AssertionError(f"unexpected URL {url}")

            def pages(self, url):
                return self.request("GET", url)

        class _DestAdapter:
            owner = "owner-b"

            def marker_for(self, item):
                return f"repo-mirror-source: github.com/{item.owner}/{item.name}"

            def get_repository(self, name):
                return None

            def create_repository(self, name, private, marker):
                return 8001

            def disable_actions(self, name):
                pass

            def verify_repository(self, name, expected_id, *, private, marker):
                pass

        result = onboard_auto_discoveries(
            raw_bytes,
            store,
            lambda _rule: _DiscoverySource(),
            destination_adapter=_DestAdapter(),
            selected_destination="dest-b",
            stream=io.StringIO(),
        )
        updated = json.loads(result.config_bytes.decode("utf-8"))
        self.assertEqual(len(updated["repositories"]), 1)
        self.assertEqual(
            set(updated["repositories"][0]["mirrors"]),
            {"dest-a", "dest-b"},
        )
        self.assertEqual(updated["repositories"][0]["mirrors"]["dest-b"]["id"], 8001)

    def test_adhoc_add_and_remove_with_destination_profile(self):
        doc = _github_doc(
            destinations={
                "dest-a": {"type": "github", "url": "https://github.com", "owner": "owner-a", "auth": "mirrorbot"},
                "dest-b": {"type": "github", "url": "https://github.com", "owner": "owner-b", "auth": "mirrorbot"},
            },
            default_destination="dest-a",
            repositories=[
                {
                    "source": {"url": "https://github.com/alice/repo"},
                    "mirrors": {"dest-a": {"name": "repo-a"}},
                }
            ],
        )
        self.assertTrue(
            adhoc.add_to_config(
                doc,
                "https://github.com/alice/repo",
                destination="repo-b",
                destination_profile="dest-b",
            )
        )
        self.assertEqual(doc["repositories"][0]["mirrors"]["dest-a"], {"name": "repo-a"})
        self.assertEqual(doc["repositories"][0]["mirrors"]["dest-b"], {"name": "repo-b"})
        self.assertTrue(adhoc.remove_from_config(doc, "https://github.com/alice/repo", destination_profile="dest-b"))
        self.assertEqual(list(doc["repositories"][0]["mirrors"]), ["dest-a"])

    def test_forgejo_dispatch_with_destination_input(self):
        doc = _forgejo_doc(
            destinations={
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local", "auth": "forgejo-local"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local", "auth": "forgejo-local"},
            },
            default_destination="dest-a",
            repositories=[
                {"source": {"url": "https://github.com/Owner/Alpha", "id": 10}, "mirrors": {"dest-a": {"id": 20}}}
            ],
        )
        _, runtime, selected = forgejo_dispatch.plan_dispatch(
            doc,
            {"source_urls": "https://github.com/Owner/Alpha", "destination": "dest-b"},
            owner="local",
            port=3000,
        )
        self.assertEqual(selected, ["https://github.com/Owner/Alpha"])
        self.assertIn("dest-b", runtime["repositories"][0]["mirrors"])
        with self.assertRaisesRegex(ValueError, "unknown selected destination"):
            forgejo_dispatch.plan_dispatch(
                doc,
                {"source_urls": "https://github.com/Owner/Alpha", "destination": "missing"},
                owner="local",
                port=3000,
            )


class RunnerParityTests(unittest.TestCase):
    def _run_github(self, doc, env_extra, tmp_path):
        cfg_path = tmp_path / "config.json"
        before_bytes = json.dumps(doc).encode("utf-8")
        cfg_path.write_bytes(before_bytes)
        env = {
            "MIRROR_TIMESTAMP_SECRET": "x" * 32,
            "DESTINATION_OWNER": env_extra.get("owner", "mirror-owner"),
            "MIRROR_APP_ID": "123",
            "MIRROR_APP_PRIVATE_KEY": "src-key",
            **env_extra.get("env", {}),
        }
        stderr = io.StringIO()
        exit_code = 0
        err_msg = None
        with (
            patch.dict(os.environ, env, clear=True),
            patch("repo_mirror.cli.SourceAPI", side_effect=_FakeSourceAPI),
            patch("repo_mirror.cli.API", side_effect=_FakeGitHubAPI),
            patch("repo_mirror.cli.AppTokenProvider", side_effect=lambda app_id, key, owner, account_type: f"tok:{app_id}:{owner}"),
            patch("repo_mirror.cli.GraphQLClient") as gql,
            patch("repo_mirror.cli.mirror_repository", return_value=None),
            redirect_stderr(stderr),
        ):
            gql.return_value.fetch_repositories_metadata.side_effect = (
                lambda repos, **_kw: {(o.lower(), n.lower()): None for o, n in repos}
            )
            try:
                cli.main(["--config", str(cfg_path)])
            except Exception as exc:
                exit_code = 2
                err_msg = str(exc)
        return {
            "exit_code": exit_code,
            "error": err_msg,
            "unchanged": cfg_path.read_bytes() == before_bytes,
            "stderr": stderr.getvalue(),
        }

    def _run_forgejo(self, doc, env_extra, tmp_path):
        cfg_path = tmp_path / "config-forgejo.json"
        before_bytes = json.dumps(doc).encode("utf-8")
        cfg_path.write_bytes(before_bytes)
        tok = tmp_path / "fj-token"
        tok.write_text("bootstrap-token\n", encoding="utf-8")
        tok.chmod(0o600)
        sec = tmp_path / "ts-secret"
        sec.write_text(("s" * 32) + "\n", encoding="utf-8")
        sec.chmod(0o600)
        jdir = tmp_path / "journal"
        jdir.mkdir(mode=0o700, exist_ok=True)
        lock = tmp_path / "batch.lock"
        stderr = io.StringIO()
        stdout = io.StringIO()
        env = {**env_extra.get("env", {})}
        cmd = [
            "run",
            "--manifest",
            str(cfg_path),
            "--token-file",
            str(tok),
            "--timestamp-secret-file",
            str(sec),
            "--journal-dir",
            str(jdir),
            "--lock",
            str(lock),
            "--owner",
            env_extra.get("owner", "local-owner"),
            "--port",
            "3000",
            "--app-id",
            "123",
            "--private-key-file",
            str(tok),
            "--source-app-owner",
            "src-owner",
        ]
        if env_extra.get("cli_destination"):
            cmd += ["--destination", env_extra["cli_destination"]]
        with (
            patch.dict(os.environ, env, clear=True),
            patch("repo_mirror.forgejo_schedule.subprocess.Popen") as popen,
            redirect_stderr(stderr),
            redirect_stdout(stdout),
        ):
            popen.return_value.poll.return_value = 0
            popen.return_value.pid = 99999
            code = forgejo_schedule.main(cmd)
        err_msg = None
        if code != 0:
            line = stderr.getvalue().strip().splitlines()[-1] if stderr.getvalue().strip() else ""
            err_msg = line.removeprefix("Batch configuration or lock error: ")
        return {
            "exit_code": code,
            "error": err_msg,
            "unchanged": cfg_path.read_bytes() == before_bytes,
            "stdout": stdout.getvalue(),
        }

    def _run_forgejo_sync(self, doc, env_extra, tmp_path):
        cfg_path = tmp_path / "config-forgejo-sync.json"
        before_bytes = json.dumps(doc).encode("utf-8")
        cfg_path.write_bytes(before_bytes)
        tok = tmp_path / "fj-token"
        tok.write_text("bootstrap-token\n", encoding="utf-8")
        tok.chmod(0o600)
        sec = tmp_path / "ts-secret"
        sec.write_text(("s" * 32) + "\n", encoding="utf-8")
        sec.chmod(0o600)
        jdir = tmp_path / "journal"
        jdir.mkdir(mode=0o700, exist_ok=True)
        stderr = io.StringIO()
        stdout = io.StringIO()
        env = {**env_extra.get("env", {})}
        source_url = env_extra.get("sync_source", "https://github.com/alice/one")
        cmd = [
            "--config",
            str(cfg_path),
            "--source",
            source_url,
            "--token-file",
            str(tok),
            "--timestamp-secret-file",
            str(sec),
            "--journal-dir",
            str(jdir),
            "--owner",
            env_extra.get("owner", "local-owner"),
            "--port",
            "3000",
            "--app-id",
            "123",
            "--private-key-file",
            str(tok),
            "--source-app-owner",
            "src-owner",
        ]
        if env_extra.get("cli_destination"):
            cmd += ["--destination", env_extra["cli_destination"]]
        captured_tokens = []

        def _fake_dest(api, owner, organization=False):
            captured_tokens.append(api.token())
            return object()

        from contextlib import nullcontext
        with (
            patch.dict(os.environ, env, clear=True),
            patch("repo_mirror.forgejo_sync.ForgejoDestination", side_effect=_fake_dest),
            patch("repo_mirror.forgejo_sync.destination_locks", return_value=nullcontext()),
            patch("repo_mirror.forgejo_sync._sync_requested", return_value=0),
            redirect_stderr(stderr),
            redirect_stdout(stdout),
        ):
            code = forgejo_sync.main(cmd)
        err_msg = None
        if code != 0:
            line = stderr.getvalue().strip().splitlines()[-1] if stderr.getvalue().strip() else ""
            err_msg = line.removeprefix("FORGEJO_FAILURE: ")
        return {
            "exit_code": code,
            "error": err_msg,
            "unchanged": cfg_path.read_bytes() == before_bytes,
            "stderr": stderr.getvalue(),
            "dest_tokens": captured_tokens,
        }

    def test_parity_across_accept_and_reject_scenarios(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            missing_file = tmp_path / "missing-secret"
            empty_file = tmp_path / "empty-secret"
            empty_file.write_text("   \n", encoding="utf-8")
            empty_file.chmod(0o600)
            bad_mode_file = tmp_path / "bad-mode"
            bad_mode_file.write_text("secret-value\n", encoding="utf-8")
            bad_mode_file.chmod(0o644)
            good_file = tmp_path / "good-mode"
            good_file.write_text("secret-value\n", encoding="utf-8")
            good_file.chmod(0o600)
            link_file = tmp_path / "symlink-secret"
            link_file.symlink_to(good_file)

            scenarios = [
                (
                    "multi-dest-default-with-skip",
                    lambda: _github_doc(
                        destinations={
                            "d1": {"type": "github", "url": "https://github.com", "owner": "mirror-owner", "auth": "mirrorbot"},
                            "d2": {"type": "github", "url": "https://github.com", "owner": "other-owner", "auth": "mirrorbot"},
                        },
                        default_destination="d1",
                        repositories=[
                            {"source": {"url": "https://github.com/alice/only-d2", "id": 1}, "mirrors": {"d2": {}}}
                        ],
                    ),
                    lambda: _forgejo_doc(
                        destinations={
                            "d1": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
                            "d2": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
                        },
                        default_destination="d1",
                        repositories=[
                            {"source": {"url": "https://github.com/alice/only-d2", "id": 1}, "mirrors": {"d2": {}}}
                        ],
                    ),
                    {"env": {"FORGEJO_DEST_TOKEN": "tok"}, "skip_sync": True},
                    0,
                    None,
                ),
                (
                    "selection-via-MIRROR_DESTINATION",
                    lambda: _github_doc(
                        destinations={
                            "d1": {"type": "github", "url": "https://github.com", "owner": "other-owner", "auth": "mirrorbot"},
                            "d2": {"type": "github", "url": "https://github.com", "owner": "mirror-owner", "auth": "mirrorbot"},
                        },
                        default_destination="d1",
                        repositories=[
                            {"source": {"url": "https://github.com/alice/one"}, "mirrors": {"d2": {}}}
                        ],
                    ),
                    lambda: _forgejo_doc(
                        destinations={
                            "d1": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
                            "d2": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
                        },
                        default_destination="d1",
                        repositories=[
                            {"source": {"url": "https://github.com/alice/one"}, "mirrors": {"d2": {}}}
                        ],
                    ),
                    {"env": {"MIRROR_DESTINATION": "d2", "FORGEJO_DEST_TOKEN": "tok"}, "expected_dest_token": "tok"},
                    0,
                    None,
                ),
                (
                    "unknown-selected-destination",
                    lambda: _github_doc(),
                    lambda: _forgejo_doc(),
                    {"env": {"MIRROR_DESTINATION": "missing"}},
                    2,
                    "unknown selected destination",
                ),
                (
                    "unknown-auth-name",
                    lambda: _github_doc(
                        destinations={"d": {"type": "github", "url": "https://github.com", "owner": "mirror-owner", "auth": "missing"}}
                    ),
                    lambda: _forgejo_doc(
                        destinations={"d": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "missing"}}
                    ),
                    {},
                    2,
                    "unknown authentication",
                ),
                (
                    "auth-type-mismatch",
                    lambda: _github_doc(
                        auths={"a": {"type": "forgejo-token", "token": {"from_env": "TOK"}}},
                        destinations={"d": {"type": "github", "url": "https://github.com", "owner": "mirror-owner", "auth": "a"}},
                    ),
                    lambda: _forgejo_doc(
                        auths={"a": {"type": "github-app", "app_id": {"from_env": "ID"}, "private_key": {"from_env": "K"}}},
                        destinations={"d": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "a"}},
                    ),
                    {},
                    2,
                    "authentication provider mismatch",
                ),
                (
                    "relative-from-file",
                    lambda: _github_doc(
                        auths={
                            "mirrorbot": {
                                "type": "github-app",
                                "app_id": {"from_env": "MIRROR_APP_ID"},
                                "private_key": {"from_file": "rel/key"},
                            }
                        }
                    ),
                    lambda: _forgejo_doc(
                        auths={"forgejo-local": {"type": "forgejo-token", "token": {"from_file": "rel/tok"}}}
                    ),
                    {},
                    2,
                    "authentication secret file path must be absolute",
                ),
                (
                    "missing-from-file",
                    lambda: _github_doc(
                        auths={
                            "mirrorbot": {
                                "type": "github-app",
                                "app_id": {"from_env": "MIRROR_APP_ID"},
                                "private_key": {"from_file": str(missing_file)},
                            }
                        }
                    ),
                    lambda: _forgejo_doc(
                        auths={"forgejo-local": {"type": "forgejo-token", "token": {"from_file": str(missing_file)}}},
                        repositories=[{"source": {"url": "https://github.com/alice/one"}, "mirrors": {"fj-primary": {}}}],
                    ),
                    {},
                    2,
                    "authentication secret file is unreadable",
                ),
                (
                    "empty-from-file",
                    lambda: _github_doc(
                        auths={
                            "mirrorbot": {
                                "type": "github-app",
                                "app_id": {"from_env": "MIRROR_APP_ID"},
                                "private_key": {"from_file": str(empty_file)},
                            }
                        }
                    ),
                    lambda: _forgejo_doc(
                        auths={"forgejo-local": {"type": "forgejo-token", "token": {"from_file": str(empty_file)}}},
                        repositories=[{"source": {"url": "https://github.com/alice/one"}, "mirrors": {"fj-primary": {}}}],
                    ),
                    {},
                    2,
                    "authentication secret file is empty",
                ),
                (
                    "mode-0644-from-file",
                    lambda: _github_doc(
                        auths={
                            "mirrorbot": {
                                "type": "github-app",
                                "app_id": {"from_env": "MIRROR_APP_ID"},
                                "private_key": {"from_file": str(bad_mode_file)},
                            }
                        }
                    ),
                    lambda: _forgejo_doc(
                        auths={"forgejo-local": {"type": "forgejo-token", "token": {"from_file": str(bad_mode_file)}}},
                        repositories=[{"source": {"url": "https://github.com/alice/one"}, "mirrors": {"fj-primary": {}}}],
                    ),
                    {},
                    2,
                    "authentication secret file must be owner-only and not a symlink",
                ),
                (
                    "symlink-from-file",
                    lambda: _github_doc(
                        auths={
                            "mirrorbot": {
                                "type": "github-app",
                                "app_id": {"from_env": "MIRROR_APP_ID"},
                                "private_key": {"from_file": str(link_file)},
                            }
                        }
                    ),
                    lambda: _forgejo_doc(
                        auths={"forgejo-local": {"type": "forgejo-token", "token": {"from_file": str(link_file)}}},
                        repositories=[{"source": {"url": "https://github.com/alice/one"}, "mirrors": {"fj-primary": {}}}],
                    ),
                    {},
                    2,
                    "authentication secret file must be owner-only and not a symlink",
                ),
                (
                    "multiple-destinations-without-default",
                    lambda: _github_doc(
                        destinations={
                            "d1": {"type": "github", "url": "https://github.com", "owner": "mirror-owner", "auth": "mirrorbot"},
                            "d2": {"type": "github", "url": "https://github.com", "owner": "other", "auth": "mirrorbot"},
                        }
                    ),
                    lambda: _forgejo_doc(
                        destinations={
                            "d1": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
                            "d2": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
                        }
                    ),
                    {},
                    2,
                    "default_destination is required when multiple destinations are declared",
                ),
                (
                    "empty-mirrors-map",
                    lambda: _github_doc(
                        repositories=[{"source": {"url": "https://github.com/alice/one", "id": 1}, "mirrors": {}}]
                    ),
                    lambda: _forgejo_doc(
                        repositories=[{"source": {"url": "https://github.com/alice/one", "id": 1}, "mirrors": {}}]
                    ),
                    {},
                    2,
                    "at least one destination mirror is required",
                ),
            ]

            for name, gh_factory, fj_factory, env_extra, expected_code, expected_err in scenarios:
                with self.subTest(scenario=name):
                    gh_dir = tmp_path / f"gh-{name}"
                    gh_dir.mkdir(exist_ok=True)
                    fj_dir = tmp_path / f"fj-{name}"
                    fj_dir.mkdir(exist_ok=True)
                    fjs_dir = tmp_path / f"fjs-{name}"
                    fjs_dir.mkdir(exist_ok=True)
                    gh_res = self._run_github(gh_factory(), env_extra, gh_dir)
                    fj_res = self._run_forgejo(fj_factory(), env_extra, fj_dir)
                    self.assertEqual(gh_res["exit_code"], expected_code, gh_res)
                    self.assertEqual(fj_res["exit_code"], expected_code, fj_res)
                    self.assertTrue(gh_res["unchanged"])
                    self.assertTrue(fj_res["unchanged"])
                    if expected_err is not None:
                        self.assertIn(expected_err, gh_res["error"])
                        self.assertIn(expected_err, fj_res["error"])
                    if not env_extra.get("skip_sync"):
                        fjs_res = self._run_forgejo_sync(fj_factory(), env_extra, fjs_dir)
                        self.assertEqual(fjs_res["exit_code"], expected_code, fjs_res)
                        self.assertTrue(fjs_res["unchanged"])
                        if expected_err is not None:
                            self.assertIn(expected_err, fjs_res["error"])
                        if env_extra.get("expected_dest_token") is not None:
                            self.assertEqual(fjs_res["dest_tokens"], [env_extra["expected_dest_token"]])


class PassABlockerTests(unittest.TestCase):
    def _run_launcher(self, doc, *, extra_args=(), env_extra=None):
        import subprocess
        from scheduler import auto_update

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            repo = root / "repo"
            repo.mkdir()
            (repo / "repo_mirror").mkdir()
            (repo / "repo_mirror" / "forgejo_schedule.py").write_text("# scheduler\n", encoding="utf-8")
            (repo / "repo_mirror" / "forgejo_dispatch_runtime.py").write_text("# dispatch\n", encoding="utf-8")
            (repo / "config-forgejo.json").write_text(json.dumps(doc), encoding="utf-8")
            for args in (
                ["init", "-b", "main"],
                ["config", "user.email", "test@example.com"],
                ["config", "user.name", "test"],
                ["add", "."],
                ["commit", "-m", "fixture"],
            ):
                subprocess.run(["git", "-C", str(repo), *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            helper = root / "helper.py"
            helper.write_text(
                "import os,sys\na=sys.argv[sys.argv.index('--')+1:]\na[-2]=" + repr(str(repo)) + "\nos.execvp(a[0],a)\n",
                encoding="utf-8",
            )
            helper.chmod(0o700)
            (root / "secret").write_text("x" * 32, encoding="utf-8")
            (root / "secret").chmod(0o600)
            (root / "journal").mkdir(mode=0o700)
            real_checked = auto_update.checked_process
            spawned = []

            def checked(command, **kwargs):
                if kwargs.get("scheduler"):
                    spawned.append(command)
                    return 0
                return real_checked(command, **kwargs)

            stderr = io.StringIO()
            env = {"PATH": os.environ.get("PATH", ""), **(env_extra or {})}
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(auto_update, "checked_process", side_effect=checked),
                redirect_stderr(stderr),
            ):
                code = auto_update.main(
                    [
                        "--remote", "https://github.com/a/b.git",
                        "--state-dir", str(root / "state"),
                        "--job-lock", str(root / "job"),
                        "--helper", str(helper),
                        "--installation", "123456",
                        "--",
                        "--lock", str(root / "lock"),
                        "--token-file", "unused",
                        "--timestamp-secret-file", str(root / "secret"),
                        "--journal-dir", str(root / "journal"),
                        "--owner", "local-owner",
                        "--port", "3000",
                        *extra_args,
                    ]
                )
            return code, spawned, stderr.getvalue()

    def test_blocker1_launcher_rejects_manual_input_runtime_mismatch_before_spawning(self):
        doc = _forgejo_doc(
            destinations={
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
            },
            default_destination="dest-a",
        )
        code, spawned, _ = self._run_launcher(
            doc,
            env_extra={"FORGEJO_MANUAL_INPUTS": json.dumps({"destination": "dest-b"})},
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(spawned, [])

    def test_blocker1_launcher_and_worker_reject_destination_disagreement(self):
        doc = _forgejo_doc(
            destinations={
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
            },
            default_destination="dest-a",
            repositories=[{"source": {"url": "https://github.com/alice/one"}, "mirrors": {"dest-a": {}, "dest-b": {}}}],
        )
        # Disagreement in launcher: manual input + --destination
        code, spawned, _ = self._run_launcher(
            doc,
            extra_args=("--destination", "dest-a"),
            env_extra={"FORGEJO_MANUAL_INPUTS": json.dumps({"destination": "dest-b"})},
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(spawned, [])

        # Same-value duplicates succeed in launcher
        code_same, spawned_same, _ = self._run_launcher(
            doc,
            extra_args=("--destination", "dest-a"),
            env_extra={"FORGEJO_MANUAL_INPUTS": json.dumps({"destination": "dest-a"})},
        )
        self.assertEqual(code_same, 0)
        self.assertEqual(len(spawned_same), 1)

        # Disagreement in forgejo_schedule worker
        fj_res = RunnerParityTests()._run_forgejo(
            doc,
            {
                "cli_destination": "dest-a",
                "env": {
                    "FORGEJO_MANUAL_INPUTS": json.dumps({"destination": "dest-b"}),
                    "FORGEJO_DEST_TOKEN": "tok",
                },
            },
            Path(tempfile.mkdtemp()),
        )
        self.assertEqual(fj_res["exit_code"], 2)
        self.assertIn("conflicting destination selection", fj_res["error"])

        # Disagreement in forgejo_sync worker
        fjs_res = RunnerParityTests()._run_forgejo_sync(
            doc,
            {
                "cli_destination": "dest-a",
                "env": {"MIRROR_DESTINATION": "dest-b", "FORGEJO_DEST_TOKEN": "tok"},
            },
            Path(tempfile.mkdtemp()),
        )
        self.assertEqual(fjs_res["exit_code"], 2)
        self.assertIn("conflicting destination selection", fjs_res["error"])

    def test_blocker2_relocation_and_migration_record_on_selected_second_destination(self):
        from repo_mirror.forgejo_automatic_transition import prepare_source_transition
        from repo_mirror.forgejo_migration import ForgejoMigration
        from repo_mirror.migrations_store import FileMigrations, MigrationsStore

        secret = "s" * 32
        # (a) repositories[0] has only dest-a; repositories[1] has only dest-b (default)
        doc_a = _forgejo_doc(
            destinations={
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
            },
            default_destination="dest-b",
            repositories=[
                {"source": {"url": "https://github.com/alice/only-a", "id": 10}, "mirrors": {"dest-a": {"name": "only-a", "id": 100}}},
                {"source": {"url": "https://github.com/alice/old-b", "id": 20}, "mirrors": {"dest-b": {"name": "custom-b", "id": 200}}},
            ],
        )
        moved_a = prepare_source_transition(
            doc_a, 0, {"id": 20, "full_name": "alice/new-b", "html_url": "https://github.com/alice/new-b", "clone_url": "https://github.com/alice/new-b.git"}, 3000, "local-owner", secret, selected_destination="dest-b"
        )
        self.assertEqual(moved_a["repositories"][0], doc_a["repositories"][0])
        self.assertIn("legacy", moved_a["repositories"][1]["mirrors"]["dest-b"])
        self.assertEqual(moved_a["repositories"][1]["source"]["url"], "https://github.com/alice/new-b")

        # (b) repositories[0] carries both routes; relocate on dest-b
        doc_b = _forgejo_doc(
            destinations={
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
            },
            default_destination="dest-b",
            repositories=[
                {
                    "source": {"url": "https://github.com/alice/old-both", "id": 30},
                    "mirrors": {"dest-a": {"name": "keep-a", "id": 300}, "dest-b": {"name": "custom-b", "id": 301}},
                },
            ],
        )
        moved_b = prepare_source_transition(
            doc_b, 0, {"id": 30, "full_name": "alice/new-both", "html_url": "https://github.com/alice/new-both", "clone_url": "https://github.com/alice/new-both.git"}, 3000, "local-owner", secret, selected_destination="dest-b"
        )
        self.assertEqual(moved_b["repositories"][0]["mirrors"]["dest-a"], doc_b["repositories"][0]["mirrors"]["dest-a"])
        self.assertIn("legacy", moved_b["repositories"][0]["mirrors"]["dest-b"])

        # ForgejoMigration.apply records destination.profile == "dest-b"
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            doc_bytes = (json.dumps(doc_a, indent=2) + "\n").encode("utf-8")
            world = {"config": doc_bytes, "repos": {"custom-b": {"id": 200, "full_name": "local-owner/custom-b", "private": True, "has_actions": False, "mirror": False, "description": "repo-mirror-source: github.com/alice/old-b"}}}

            class FakeCAS:
                def read(self):
                    return world["config"]
                def replace(self, before, after):
                    world["config"] = after

            class FakeDest:
                def get(self, name):
                    return world["repos"].get(name)
                def rename(self, old, new):
                    pass

            store = MigrationsStore(FileMigrations(str(root / "migrations.json")), secret)
            mig = ForgejoMigration(
                store, FakeCAS(), FakeDest(), lambda o, ow, n: {"id": 20, "full_name": "alice/new-b", "html_url": "https://github.com/alice/new-b", "clone_url": "https://github.com/alice/new-b.git"},
                secret, 3000, "local-owner", selected_destination="dest-b",
            )
            reloc = {"url": "https://github.com/alice/old-b", "canonical": "https://github.com/alice/new-b", "source_id": 20, "destination_id": 200}
            entry = mig._plan(doc_bytes, 0)
            self.assertEqual(entry["destination"]["profile"], "dest-b")
            mig.apply(doc_bytes, reloc)
            published = json.loads(world["config"].decode("utf-8"))
            self.assertEqual(published["repositories"][0], doc_a["repositories"][0])
            self.assertIn("legacy", published["repositories"][1]["mirrors"]["dest-b"])

    def test_blocker3_recreate_recovery_github_and_forgejo_selected_route_and_token(self):
        from repo_mirror.auto_discoveries_onboarding import GitHubDestinationOnboardingAdapter, ForgejoDestinationOnboardingAdapter
        from repo_mirror.source_recreate_recovery import LineageCheckResult, recover_recreated_sources

        # GitHub runner: repo 0 has only dest-a (skipped untouched), repo 1 has both routes (only dest-b updated)
        gh_doc = _github_doc(
            destinations={
                "dest-a": {"type": "github", "url": "https://github.com", "owner": "other-owner", "auth": "mirrorbot"},
                "dest-b": {"type": "github", "url": "https://github.com", "owner": "mirror-owner", "auth": "mirrorbot"},
            },
            default_destination="dest-b",
            repositories=[
                {"source": {"url": "https://github.com/alice/only-a", "id": 10}, "mirrors": {"dest-a": {"name": "only-a", "id": 100}}},
                {"source": {"url": "https://github.com/alice/both", "id": 20}, "mirrors": {"dest-a": {"name": "both-a", "id": 200}, "dest-b": {"name": "both-b", "id": 201}}},
            ],
        )
        gh_bytes = (json.dumps(gh_doc, indent=2) + "\n").encode("utf-8")

        class FakeGHAPI:
            def __init__(self):
                self.calls = []
                self.created = False
                self.renamed = None
            def request(self, method, path, payload=None):
                self.calls.append((method, path))
                if method == "GET" and path.endswith("/user"):
                    return {"login": "mirror-owner"}
                if method == "GET" and path.endswith("/repos/mirror-owner/both-b"):
                    repo_id = 999 if self.created else 201
                    return {"id": repo_id, "name": "both-b", "full_name": "mirror-owner/both-b", "owner": {"login": "mirror-owner"}, "default_branch": "main", "private": True, "description": "[repo-mirror: github:https://github.com/alice/both]"}
                if method == "GET" and "/repos/mirror-owner/both-b-wipe-" in path:
                    if self.renamed is None:
                        return None
                    return {"id": 201, "name": self.renamed, "full_name": f"mirror-owner/{self.renamed}"}
                if method == "GET" and path.endswith("/actions/permissions"):
                    return {"enabled": False}
                if method == "PATCH" and path.endswith("/repos/mirror-owner/both-b"):
                    self.renamed = payload["name"]
                    return {"id": 201, "name": self.renamed, "full_name": f"mirror-owner/{self.renamed}"}
                if method == "POST" and (path.endswith("/orgs/mirror-owner/repos") or path.endswith("/user/repos")):
                    self.created = True
                    return {"id": 999, "name": "both-b", "full_name": "mirror-owner/both-b", "owner": {"login": "mirror-owner"}, "private": True, "description": "[repo-mirror: github:https://github.com/alice/both]"}
                if method == "PUT" and path.endswith("/actions/permissions"):
                    return {}
                return None

        class FakeSrcClient:
            def request(self, method, url):
                if url.endswith("/repositories/20"):
                    from urllib.error import HTTPError
                    raise HTTPError(url, 404, "Not Found", {}, None)
                if url == "/repos/alice/both":
                    return {"id": 202, "full_name": "alice/both", "default_branch": "main", "private": False}
                raise AssertionError(f"unexpected source lookup: {url}")

        class FakeStore:
            def __init__(self, initial):
                self.data = initial
            def read(self):
                return self.data, "sha0"
            def publish(self, expected, new_data):
                self.data = new_data

        with (
            patch("repo_mirror.source_recreate_recovery._fetch_live_metadata", return_value={("github", ("github.com", 443), "alice", "both"): {"id": 202, "full_name": "alice/both", "default_branch": "main", "private": False, "clone_url": "https://github.com/alice/both.git"}}),
            patch("repo_mirror.source_recreate_recovery.check_commit_lineage", return_value=LineageCheckResult(True, None)),
        ):
            gh_store = FakeStore(gh_bytes)
            res = recover_recreated_sources(
                gh_bytes,
                gh_store,
                lambda _stub: FakeSrcClient(),
                GitHubDestinationOnboardingAdapter(FakeGHAPI(), "mirror-owner", "personal"),
                {"https://github.com": ("x-access-token", "tok")},
                profile="dest-b",
                archive_timestamp="20261205T000000Z",
                stream=io.StringIO(),
            )
            updated_gh = json.loads(res.config_bytes.decode("utf-8"))
            self.assertEqual(updated_gh["repositories"][0], gh_doc["repositories"][0])
            self.assertEqual(updated_gh["repositories"][1]["mirrors"]["dest-a"], gh_doc["repositories"][1]["mirrors"]["dest-a"])
            self.assertEqual(updated_gh["repositories"][1]["source"]["id"], 202)
            self.assertEqual(updated_gh["repositories"][1]["mirrors"]["dest-b"]["id"], 999)

        # Forgejo runner via forgejo_schedule.main: uses authentication token, not bootstrap token
        fj_doc = _forgejo_doc(
            auths={"forgejo-local": {"type": "forgejo-token", "token": {"from_env": "FORGEJO_DEST_TOKEN"}}},
            destinations={
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
            },
            default_destination="dest-b",
            repositories=[
                {"source": {"url": "https://github.com/alice/only-a", "id": 10}, "mirrors": {"dest-a": {"name": "only-a", "id": 100}}},
            ],
        )
        with tempfile.TemporaryDirectory() as d:
            tmp_path = Path(d)
            cfg_path = tmp_path / "config-forgejo.json"
            cfg_path.write_text(json.dumps(fj_doc), encoding="utf-8")
            tok = tmp_path / "fj-token"
            tok.write_text("bootstrap-token\n", encoding="utf-8")
            tok.chmod(0o600)
            sec = tmp_path / "ts-secret"
            sec.write_text(("s" * 32) + "\n", encoding="utf-8")
            sec.chmod(0o600)
            jdir = tmp_path / "journal"
            jdir.mkdir(mode=0o700)
            used_tokens = []

            def fake_recover(cfg_bytes, store, src_client, adapter, *a, **kw):
                used_tokens.append((adapter.api.token(), kw.get("profile")))
                from repo_mirror.source_recreate_recovery import RecreateRecoveryResult
                return RecreateRecoveryResult(cfg_bytes, (), ())

            with (
                patch.dict(os.environ, {"FORGEJO_DEST_TOKEN": "dest-auth-token"}, clear=True),
                patch("repo_mirror.source_recreate_recovery.recover_recreated_sources", side_effect=fake_recover),
                patch("repo_mirror.forgejo_schedule.subprocess.Popen") as popen,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                popen.return_value.poll.return_value = 0
                popen.return_value.pid = 99999
                code = forgejo_schedule.main(
                    [
                        "run", "--manifest", str(cfg_path),
                        "--token-file", str(tok), "--timestamp-secret-file", str(sec),
                        "--journal-dir", str(jdir), "--lock", str(tmp_path / "batch.lock"),
                        "--owner", "local-owner", "--port", "3000",
                        "--config-repo", "owner/cfg",
                        "--app-id", "123", "--private-key-file", str(tok), "--source-app-owner", "src",
                    ]
                )
            self.assertEqual(code, 0)
            self.assertEqual(used_tokens, [("dest-auth-token", "dest-b")])

    def test_blocker4_destination_token_does_not_overwrite_cas_bootstrap_token(self):
        from types import SimpleNamespace
        from repo_mirror.forgejo_migration import build_migration

        with tempfile.TemporaryDirectory() as d:
            tmp_path = Path(d)
            tok = tmp_path / "fj-token"
            tok.write_text("bootstrap-token\n", encoding="utf-8")
            tok.chmod(0o600)
            args = SimpleNamespace(
                forgejo_config_repo="local-owner/control",
                forgejo_config_id=42,
                config_repo=None,
                app_id=None,
                private_key_file=None,
                token_file=str(tok),
                port=3000,
                owner="local-owner",
                journal_dir=str(tmp_path),
            )
            tx = build_migration(args, "s" * 32)
            self.assertIsNot(tx.cas.api, tx.destination.api)
            self.assertEqual(tx.cas.api.token(), "bootstrap-token")
            tx.destination.api.token = lambda: "dest-auth-token"
            self.assertEqual(tx.cas.api.token(), "bootstrap-token")

    def test_blocker6_launcher_and_worker_reject_invalid_non_selected_routes(self):
        base_dests = {
            "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
            "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
        }
        bad_shapes = [
            # duplicate destination name on non-selected dest-a
            [
                {"source": {"url": "https://github.com/alice/one"}, "mirrors": {"dest-a": {"name": "dup"}}},
                {"source": {"url": "https://github.com/alice/two"}, "mirrors": {"dest-a": {"name": "dup"}}},
            ],
            # bad legacy mapping on non-selected dest-a
            [
                {"source": {"url": "https://github.com/alice/one", "id": 1}, "mirrors": {"dest-a": {"id": 2, "legacy": {"url": "https://github.com/alice/old"}}}},
            ],
            # bad id type on non-selected dest-a
            [
                {"source": {"url": "https://github.com/alice/one", "id": "not-an-int"}, "mirrors": {"dest-a": {"id": 2}}},
            ],
            # duplicate source.url on non-selected dest-a
            [
                {"source": {"url": "https://github.com/alice/one"}, "mirrors": {"dest-a": {"name": "n1"}}},
                {"source": {"url": "https://github.com/alice/one"}, "mirrors": {"dest-a": {"name": "n2"}}},
            ],
        ]
        for repos in bad_shapes:
            doc = _forgejo_doc(destinations=base_dests, default_destination="dest-b", repositories=repos)
            self.assertFalse(valid_manifest(doc, selected_destination="dest-b"), repos)
            with self.assertRaises(ValueError):
                forgejo_sync.parse_manifest(doc, selected_destination="dest-b")

    def test_note1_cli_error_path_pops_mirror_app_private_key(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "bad.json"
            cfg.write_text('{"invalid": true}', encoding="utf-8")
            env = {
                "MIRROR_TIMESTAMP_SECRET": "x" * 32,
                "DESTINATION_OWNER": "mirror-owner",
                "MIRROR_APP_ID": "123",
                "MIRROR_APP_PRIVATE_KEY": "secret-key-material",
            }
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    cli.main(["--config", str(cfg)])
                self.assertNotIn("MIRROR_APP_PRIVATE_KEY", os.environ)

    def test_note2_auto_discovery_adoption_missing_selected_route_refuses_cleanly(self):
        doc = _github_doc(
            destinations={
                "dest-a": {"type": "github", "url": "https://github.com", "owner": "other", "auth": "mirrorbot"},
                "dest-b": {"type": "github", "url": "https://github.com", "owner": "mirror-owner", "auth": "mirrorbot"},
            },
            default_destination="dest-b",
            repositories=[
                {"source": {"url": "https://github.com/Alice/alpha", "id": 101}, "discovered_by": "https://github.com/Alice", "mirrors": {"dest-a": {"name": "mirror-Alice-alpha", "id": 7001}}},
            ],
        )
        doc["auto_discoveries"] = [{"type": "github", "url": "https://github.com/Alice"}]
        raw_bytes = (json.dumps(doc, indent=2) + "\n").encode("utf-8")

        class _Store:
            def __init__(self):
                self.data = raw_bytes
            def read(self):
                return self.data, "sha1"
            def publish(self, expected, new_bytes):
                self.data = new_bytes

        class _Src:
            def request(self, method, url):
                if url.endswith("/repositories/101"):
                    from urllib.error import HTTPError
                    raise HTTPError(url, 404, "Not Found", {}, None)
                return {"id": 1, "login": "Alice", "type": "User"}
            def pages(self, url):
                return [{"name": "alpha", "id": 102, "full_name": "Alice/alpha", "clone_url": "https://github.com/Alice/alpha.git", "html_url": "https://github.com/Alice/alpha", "archived": False, "disabled": False, "private": False}]

        class _Dest:
            allow_forgejo_port = False
            def validate_config(self, cfg):
                normalize_config(cfg, selected_destination="dest-b")
            def default_destination_name(self, rule, name):
                return f"mirror-Alice-{name}"
            def marker_for_rule(self, rule, name):
                return f"mirror-of: https://github.com/Alice/{name}"
            def get_repository(self, name):
                return {"id": 7001, "full_name": f"mirror-owner/{name}", "description": "mirror-of: https://github.com/Alice/alpha"}
            def check_marker(self, repo, marker):
                pass
            def rename_repository(self, old, new, *, expected_id=None):
                pass

        result = onboard_auto_discoveries(
            raw_bytes, _Store(), lambda _r: _Src(), destination_adapter=_Dest(),
            selected_destination="dest-b", stream=io.StringIO(),
        )
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].reason, "cannot adopt a repository without a pinned destination id")

    def test_note3_non_utf8_secret_file_reports_unreadable(self):
        with tempfile.TemporaryDirectory() as d:
            bad_utf8 = Path(d) / "bad-utf8"
            bad_utf8.write_bytes(b"\xff\xfe\xfd")
            bad_utf8.chmod(0o600)
            doc = _forgejo_doc(
                auths={"forgejo-local": {"type": "forgejo-token", "token": {"from_file": str(bad_utf8)}}},
            )
            with self.assertRaisesRegex(ValueError, "authentication 'forgejo-local': authentication secret file is unreadable"):
                resolve_destination_credentials(doc, "fj-primary")

    def test_note4_gitlab_onboarding_forgejo_accepts_authentications_and_default_destination(self):
        from repo_mirror import gitlab_onboarding_forgejo

        doc = {
            "authentications": {"forgejo-local": {"type": "forgejo-token", "token": {"from_env": "FORGEJO_TOKEN"}}},
            "destinations": {
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
            },
            "default_destination": "dest-b",
            "repositories": [],
            "groups": [{"type": "gitlab", "base_url": "https://gitlab.com", "owner": "team", "id": 7, "repos": "all"}],
        }
        doc_bytes = json.dumps(doc).encode("utf-8")

        class _CAS:
            def read(self):
                return doc_bytes
            def replace(self, before, after):
                pass

        class _Src:
            def request(self, method, url):
                return {"id": 7, "visibility": "public", "full_path": "team"}
            def pages(self, url):
                return []

        gitlab_onboarding_forgejo.onboard(doc_bytes, _Src(), object(), _CAS(), "local-owner")

    def test_round2_blocker_a_forgejo_migration_apply_and_resume_non_default_destination(self):
        from repo_mirror.forgejo_migration import ForgejoMigration
        from repo_mirror.migrations_store import FileMigrations, MigrationsStore

        secret = "s" * 32
        # default_destination is "dest-a", while selected_destination is "dest-b" (the second one).
        # (a) secondary-only repo (only route is "dest-b")
        doc_secondary_only = _forgejo_doc(
            destinations={
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
            },
            default_destination="dest-a",
            repositories=[
                {"source": {"url": "https://github.com/alice/only-a", "id": 10}, "mirrors": {"dest-a": {"name": "only-a", "id": 100}}},
                {"source": {"url": "https://github.com/alice/old-b", "id": 20}, "mirrors": {"dest-b": {"name": "custom-b", "id": 200}}},
            ],
        )
        # (b) repo with both routes ("dest-a" and "dest-b")
        doc_both = _forgejo_doc(
            destinations={
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
            },
            default_destination="dest-a",
            repositories=[
                {
                    "source": {"url": "https://github.com/alice/old-both", "id": 30},
                    "mirrors": {"dest-a": {"name": "keep-a", "id": 300}, "dest-b": {"name": "custom-both", "id": 301}},
                },
            ],
        )

        def _make_world(doc, repo_name, repo_id, old_source):
            doc_bytes = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
            world = {
                "config": doc_bytes,
                "repos": {
                    repo_name: {
                        "id": repo_id,
                        "full_name": f"local-owner/{repo_name}",
                        "private": True,
                        "has_actions": False,
                        "mirror": False,
                        "description": f"repo-mirror-source: {old_source}",
                    }
                },
            }

            class FakeCAS:
                def read(self):
                    return world["config"]
                def replace(self, before, after):
                    world["config"] = after

            class FakeDest:
                def get(self, name):
                    return world["repos"].get(name)
                def rename(self, old, new):
                    world["repos"][new] = world["repos"].pop(old)
                    world["repos"][new]["full_name"] = f"local-owner/{new}"

            return doc_bytes, world, FakeCAS(), FakeDest()

        # Test apply() and resume() for (a) secondary-only
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            doc_bytes, world, cas, dest = _make_world(doc_secondary_only, "custom-b", 200, "github.com/alice/old-b")
            store = MigrationsStore(FileMigrations(str(root / "mig-a.json")), secret)
            mig = ForgejoMigration(
                store, cas, dest,
                lambda o, ow, n: {"id": 20, "full_name": "alice/new-b", "html_url": "https://github.com/alice/new-b", "clone_url": "https://github.com/alice/new-b.git"},
                secret, 3000, "local-owner", selected_destination="dest-b",
            )
            reloc = {"url": "https://github.com/alice/old-b", "canonical": "https://github.com/alice/new-b", "source_id": 20, "destination_id": 200}
            mig.apply(doc_bytes, reloc)
            published = json.loads(world["config"].decode("utf-8"))
            self.assertEqual(published["repositories"][0], doc_secondary_only["repositories"][0])
            self.assertIn("legacy", published["repositories"][1]["mirrors"]["dest-b"])

            # resume() path for (a)
            doc_bytes2, world2, cas2, dest2 = _make_world(doc_secondary_only, "custom-b", 200, "github.com/alice/old-b")
            store2 = MigrationsStore(FileMigrations(str(root / "mig-a-res.json")), secret)
            mig2 = ForgejoMigration(
                store2, cas2, dest2,
                lambda o, ow, n: {"id": 20, "full_name": "alice/new-b", "html_url": "https://github.com/alice/new-b", "clone_url": "https://github.com/alice/new-b.git"},
                secret, 3000, "local-owner", selected_destination="dest-b",
            )
            entry_a = mig2._plan(doc_bytes2, 0)
            self.assertEqual(entry_a["destination"]["profile"], "dest-b")
            store2.record(entry_a)
            completed, _ = mig2.resume()
            self.assertEqual(len(completed), 1)
            self.assertEqual(completed[0]["destination"]["profile"], "dest-b")
            published2 = json.loads(world2["config"].decode("utf-8"))
            self.assertEqual(published2["repositories"][0], doc_secondary_only["repositories"][0])
            self.assertIn("legacy", published2["repositories"][1]["mirrors"]["dest-b"])

        # Test apply() and resume() for (b) both routes
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            doc_bytes, world, cas, dest = _make_world(doc_both, "custom-both", 301, "github.com/alice/old-both")
            store = MigrationsStore(FileMigrations(str(root / "mig-b.json")), secret)
            mig = ForgejoMigration(
                store, cas, dest,
                lambda o, ow, n: {"id": 30, "full_name": "alice/new-both", "html_url": "https://github.com/alice/new-both", "clone_url": "https://github.com/alice/new-both.git"},
                secret, 3000, "local-owner", selected_destination="dest-b",
            )
            reloc = {"url": "https://github.com/alice/old-both", "canonical": "https://github.com/alice/new-both", "source_id": 30, "destination_id": 301}
            mig.apply(doc_bytes, reloc)
            published = json.loads(world["config"].decode("utf-8"))
            self.assertEqual(published["repositories"][0]["mirrors"]["dest-a"], doc_both["repositories"][0]["mirrors"]["dest-a"])
            self.assertIn("legacy", published["repositories"][0]["mirrors"]["dest-b"])

            # resume() path for (b)
            doc_bytes2, world2, cas2, dest2 = _make_world(doc_both, "custom-both", 301, "github.com/alice/old-both")
            store2 = MigrationsStore(FileMigrations(str(root / "mig-b-res.json")), secret)
            mig2 = ForgejoMigration(
                store2, cas2, dest2,
                lambda o, ow, n: {"id": 30, "full_name": "alice/new-both", "html_url": "https://github.com/alice/new-both", "clone_url": "https://github.com/alice/new-both.git"},
                secret, 3000, "local-owner", selected_destination="dest-b",
            )
            entry_b = mig2._plan(doc_bytes2, 0)
            self.assertEqual(entry_b["destination"]["profile"], "dest-b")
            store2.record(entry_b)
            completed, _ = mig2.resume()
            self.assertEqual(len(completed), 1)
            self.assertEqual(completed[0]["destination"]["profile"], "dest-b")
            published2 = json.loads(world2["config"].decode("utf-8"))
            self.assertEqual(published2["repositories"][0]["mirrors"]["dest-a"], doc_both["repositories"][0]["mirrors"]["dest-a"])
            self.assertIn("legacy", published2["repositories"][0]["mirrors"]["dest-b"])

    def test_round2_blocker_b_bind_migration_destination_separates_cas_and_dest_tokens(self):
        from types import SimpleNamespace
        from repo_mirror.forgejo_migration import build_migration
        from repo_mirror.logging_utils import SAFE_ERROR_MESSAGES, error_detail

        doc = _forgejo_doc(
            auths={
                "bootstrap-auth": {"type": "forgejo-token", "token": {"from_env": "BOOTSTRAP_TOK"}},
                "dest-b-auth": {"type": "forgejo-token", "token": {"from_env": "DEST_B_TOK"}},
            },
            destinations={
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "bootstrap-auth"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "dest-b-auth"},
            },
            default_destination="dest-a",
            repositories=[
                {"source": {"url": "https://github.com/alice/one", "id": 10}, "mirrors": {"dest-b": {"name": "one", "id": 100}}},
            ],
        )
        with tempfile.TemporaryDirectory() as d:
            tmp_path = Path(d)
            tok = tmp_path / "fj-token"
            tok.write_text("bootstrap-token\n", encoding="utf-8")
            tok.chmod(0o600)
            args = SimpleNamespace(
                forgejo_config_repo="local-owner/control",
                forgejo_config_id=42,
                config_repo=None,
                app_id=None,
                private_key_file=None,
                token_file=str(tok),
                port=3000,
                owner="local-owner",
                journal_dir=str(tmp_path),
            )
            tx = build_migration(args, "s" * 32)
            with patch.dict(os.environ, {"DEST_B_TOK": "dest-auth-token"}, clear=True):
                forgejo_schedule._bind_migration_destination(tx, "dest-b", doc)
            self.assertIsNot(tx.cas.api, tx.destination.api)
            self.assertEqual(tx.cas.api.token(), "bootstrap-token")
            self.assertEqual(tx.destination.api.token(), "dest-auth-token")

            # Fail closed with allowlisted message when destination auth cannot be resolved
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ValueError) as ctx:
                    forgejo_schedule._bind_migration_destination(tx, "dest-b", doc)
                self.assertIn("authentication secret environment variable is missing", str(ctx.exception))
                self.assertTrue(error_detail(ctx.exception))

            with self.assertRaises(ValueError) as ctx2:
                forgejo_schedule._bind_migration_destination(tx, "dest-b", None)
            self.assertIn(str(ctx2.exception), SAFE_ERROR_MESSAGES)

    def test_round2_note1_cli_clears_private_key_on_missing_timestamp_secret(self):
        from repo_mirror import cli
        from repo_mirror.journal import ReleaseRecoveryError

        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.json"
            cfg.write_text(json.dumps(_github_doc()), encoding="utf-8")
            with patch.dict(
                os.environ,
                {"MIRROR_APP_PRIVATE_KEY": "secret-key-material", "DESTINATION_OWNER": "mirror-owner"},
                clear=True,
            ):
                with self.assertRaises(ReleaseRecoveryError):
                    cli.main(["--config", str(cfg)])
                self.assertNotIn("MIRROR_APP_PRIVATE_KEY", os.environ)

    def test_round2_note2_forgejo_validators_reject_duplicate_source_across_routes(self):
        doc = _forgejo_doc(
            destinations={
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-local"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local-owner", "auth": "forgejo-local"},
            },
            default_destination="dest-a",
            repositories=[
                {"source": {"url": "https://github.com/alice/shared"}, "mirrors": {"dest-a": {"name": "shared-a"}}},
                {"source": {"url": "https://github.com/alice/shared"}, "mirrors": {"dest-b": {"name": "shared-b"}}},
            ],
        )
        with self.assertRaisesRegex(ValueError, "^duplicate source repository$"):
            forgejo_sync.parse_manifest(doc)
        self.assertFalse(valid_manifest(doc))

    def test_round2_safe_error_messages_survival(self):
        from repo_mirror.logging_utils import SAFE_ERROR_MESSAGES, error_detail

        for msg in ("destination authentication could not be resolved", "duplicate source repository"):
            self.assertIn(msg, SAFE_ERROR_MESSAGES)
            exc = ValueError(msg)
            self.assertEqual(error_detail(exc), msg)
            self.assertEqual(forgejo_sync.safe_reason(exc, configuration=True), msg)

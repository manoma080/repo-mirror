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
                "owner": "labadmin",
                "auth": "forgejo-labadmin",
            }
        },
        "repositories": repositories if repositories is not None else [],
    }
    if include_auths:
        doc["authentications"] = (
            auths
            if auths is not None
            else {
                "forgejo-labadmin": {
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
        return {}


class _FakeGitHubAPI:
    def __init__(self, token=None):
        self.token = token

    def request(self, method, url, payload=None):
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
                "d": {"type": "forgejo", "url": "https://forgejo.example", "owner": "o", "auth": "forgejo-labadmin"}
            }
        )
        with self.assertRaisesRegex(ValueError, "forgejo-token authentication requires loopback HTTP URL"):
            forgejo_sync.normalize_named(fj_doc)
        self.assertFalse(valid_manifest(fj_doc))

    def test_reject_missing_env_var(self):
        fj_doc = _forgejo_doc()
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "authentication 'forgejo-labadmin': authentication secret environment variable is missing"):
                resolve_destination_credentials(fj_doc, "fj-primary")

    def test_reject_empty_env_var(self):
        fj_doc = _forgejo_doc()
        with patch.dict(os.environ, {"FORGEJO_DEST_TOKEN": "   "}, clear=True):
            with self.assertRaisesRegex(ValueError, "authentication 'forgejo-labadmin': authentication secret environment variable is empty"):
                resolve_destination_credentials(fj_doc, "fj-primary")

    def test_reject_relative_from_file_path(self):
        fj_doc = _forgejo_doc(
            auths={"forgejo-labadmin": {"type": "forgejo-token", "token": {"from_file": "relative/token"}}}
        )
        with self.assertRaisesRegex(ValueError, "authentication 'forgejo-labadmin': authentication secret file path must be absolute"):
            forgejo_sync.normalize_named(fj_doc)

    def test_reject_from_file_mode_0644(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret_file = Path(tmp) / "token"
            secret_file.write_text("super-secret-token\n", encoding="utf-8")
            secret_file.chmod(0o644)
            fj_doc = _forgejo_doc(
                auths={"forgejo-labadmin": {"type": "forgejo-token", "token": {"from_file": str(secret_file)}}}
            )
            with self.assertRaisesRegex(ValueError, "authentication 'forgejo-labadmin': authentication secret file must be owner-only and not a symlink"):
                resolve_destination_credentials(fj_doc, "fj-primary")

    def test_reject_symlinked_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_file = Path(tmp) / "real-token"
            real_file.write_text("super-secret-token\n", encoding="utf-8")
            real_file.chmod(0o600)
            link_file = Path(tmp) / "link-token"
            link_file.symlink_to(real_file)
            fj_doc = _forgejo_doc(
                auths={"forgejo-labadmin": {"type": "forgejo-token", "token": {"from_file": str(link_file)}}}
            )
            with self.assertRaisesRegex(ValueError, "authentication 'forgejo-labadmin': authentication secret file must be owner-only and not a symlink"):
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
                "dest-a": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local", "auth": "forgejo-labadmin"},
                "dest-b": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "local", "auth": "forgejo-labadmin"},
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
            gql.return_value.fetch_repositories_metadata.return_value = {}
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
            env_extra.get("owner", "labadmin"),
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

    def test_parity_across_accept_and_reject_scenarios(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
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
                            "d1": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "labadmin", "auth": "forgejo-labadmin"},
                            "d2": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-labadmin"},
                        },
                        default_destination="d1",
                        repositories=[
                            {"source": {"url": "https://github.com/alice/only-d2", "id": 1}, "mirrors": {"d2": {}}}
                        ],
                    ),
                    {"env": {"FORGEJO_DEST_TOKEN": "tok"}},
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
                        repositories=[],
                    ),
                    lambda: _forgejo_doc(
                        destinations={
                            "d1": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-labadmin"},
                            "d2": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "labadmin", "auth": "forgejo-labadmin"},
                        },
                        default_destination="d1",
                        repositories=[],
                    ),
                    {"env": {"MIRROR_DESTINATION": "d2", "FORGEJO_DEST_TOKEN": "tok"}},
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
                        destinations={"d": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "labadmin", "auth": "missing"}}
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
                        destinations={"d": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "labadmin", "auth": "a"}},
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
                        auths={"forgejo-labadmin": {"type": "forgejo-token", "token": {"from_file": "rel/tok"}}}
                    ),
                    {},
                    2,
                    "authentication secret file path must be absolute",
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
                            "d1": {"type": "forgejo", "url": "http://127.0.0.1:3000", "owner": "labadmin", "auth": "forgejo-labadmin"},
                            "d2": {"type": "forgejo", "url": "http://127.0.0.1:3001", "owner": "other", "auth": "forgejo-labadmin"},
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
                    gh_res = self._run_github(gh_factory(), env_extra, gh_dir)
                    fj_res = self._run_forgejo(fj_factory(), env_extra, fj_dir)
                    self.assertEqual(gh_res["exit_code"], expected_code, gh_res)
                    self.assertEqual(fj_res["exit_code"], expected_code, fj_res)
                    self.assertTrue(gh_res["unchanged"])
                    self.assertTrue(fj_res["unchanged"])
                    if expected_err is not None:
                        self.assertIn(expected_err, gh_res["error"])
                        self.assertIn(expected_err, fj_res["error"])

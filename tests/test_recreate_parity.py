import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from test_auto_discoveries_forgejo import FakeForgejoAPI
from test_auto_discoveries_onboarding import FakeDestinationAPI, FakeSourceAPI, FakeStore
from test_source_recreate_recovery import _init_bare_with_commits

from repo_mirror import cli, forgejo_schedule


def _encode(doc):
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _dest_repo_gh(dest_name, dest_id, marker, default_branch="main"):
    return {
        "id": dest_id,
        "name": dest_name,
        "full_name": f"dest/{dest_name}",
        "private": True,
        "description": marker,
        "default_branch": default_branch,
    }


def _dest_repo_fj(dest_name, dest_id, marker, default_branch="main"):
    return {
        "id": dest_id,
        "name": dest_name,
        "full_name": f"dest/{dest_name}",
        "private": True,
        "description": marker,
        "default_branch": default_branch,
        "has_actions": False,
    }


def _make_config(runner, repos, auto_discoveries=None, groups=None):
    profile = "main" if runner == "github" else "forgejo-labadmin"
    dest_cfg = {"account_type": "personal"} if runner == "github" else {}
    doc = {
        "graphql": False,
        "destinations": {profile: dest_cfg},
        "repositories": repos,
    }
    if auto_discoveries is not None:
        doc["auto_discoveries"] = auto_discoveries
    if groups is not None:
        doc["groups"] = groups
    return doc


def _run_github_entry(
    doc,
    src_api,
    dst_api,
    *,
    selected_urls=None,
    lineage_urls=None,
    fail_on_mirror=False,
):
    raw = _encode(doc)
    store = FakeStore(raw)
    mirrored = []
    recorded_git_envs = []

    def fake_mirror(_source, name, *_args, **_kwargs):
        if fail_on_mirror:
            raise ValueError("source repository id mismatch or missing")
        mirrored.append(name)

    real_run = subprocess.run

    def intercept_git(cmd, *args, **kwargs):
        if "fetch" in cmd:
            recorded_git_envs.append((cmd, dict(kwargs.get("env") or {})))
            if lineage_urls is not None:
                url = cmd[-2]
                mapped = lineage_urls.get(url, url)
                cmd = [*cmd[:-2], mapped, cmd[-1]]
                cmd = ["protocol.file.allow=always" if p == "protocol.file.allow=never" else p for p in cmd]
        return real_run(cmd, *args, **kwargs)

    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = os.path.join(tmp, "config.json")
        with open(cfg_path, "wb") as f:
            f.write(raw)
        env = {
            "GH_TOKEN": "gh-secret-token",
            "DESTINATION_OWNER": "dest",
            "MIRROR_MANAGEMENT_REPOSITORY": "dest/mgmt",
            "MIRROR_TIMESTAMP_SECRET": "synthetic-test-only-secret-0123456789",
        }
        if selected_urls:
            env["MIRROR_SOURCE_URLS"] = ",".join(selected_urls)
        stderr = io.StringIO()
        stdout = io.StringIO()
        exit_code = 0
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(cli, "SourceAPI", return_value=src_api),
            patch.object(cli, "API", side_effect=[src_api, dst_api]),
            patch("repo_mirror.github_migration.store_from_environment", return_value=store),
            patch("repo_mirror.github_migration.transaction_from_environment", return_value=None),
            patch.object(cli, "AppTokenProvider", side_effect=AssertionError("unused")),
            patch.object(cli, "mirror_repository", side_effect=fake_mirror),
            patch("repo_mirror.source_recreate_recovery.subprocess.run", side_effect=intercept_git),
            redirect_stderr(stderr),
            redirect_stdout(stdout),
        ):
            try:
                cli.main(["--config", cfg_path])
            except RuntimeError:
                exit_code = 1
        final_doc = json.loads(store.data.decode("utf-8"))
        return {
            "exit_code": exit_code,
            "output": stderr.getvalue() + stdout.getvalue(),
            "final_doc": final_doc,
            "publish_calls": store.publish_calls,
            "dest_repos": dict(dst_api.repos),
            "dest_calls": list(dst_api.calls),
            "mirrored": mirrored,
            "git_envs": recorded_git_envs,
        }


def _run_forgejo_entry(
    doc,
    src_api,
    fj_api,
    *,
    selected_urls=None,
    lineage_urls=None,
    fail_on_mirror=False,
):
    raw = _encode(doc)
    fj_api.control_files["config.json"] = raw
    fj_api.control_files.setdefault("migrations.json", b'{"version": 1, "migrations": {}, "signatures": {}}')
    fj_api.control_files.setdefault("failures.json", b'{"version": 1, "journals": {}}\n')
    launched = []
    recorded_git_envs = []

    real_popen = subprocess.Popen

    def spawn(command, *args, **kwargs):
        if command and command[0] == "git":
            return real_popen(command, *args, **kwargs)
        launched.append(command[-1])
        code = 1 if fail_on_mirror else 0
        return Mock(poll=lambda: code, pid=999999999, wait=lambda: code)

    real_run = subprocess.run

    def intercept_git(cmd, *args, **kwargs):
        if "fetch" in cmd:
            recorded_git_envs.append((cmd, dict(kwargs.get("env") or {})))
            if lineage_urls is not None:
                url = cmd[-2]
                mapped = lineage_urls.get(url, url)
                cmd = [*cmd[:-2], mapped, cmd[-1]]
                cmd = ["protocol.file.allow=always" if p == "protocol.file.allow=never" else p for p in cmd]
        return real_run(cmd, *args, **kwargs)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "manifest").write_bytes(raw)
        (root / "secret").write_text("x" * 32)
        (root / "secret").chmod(0o600)
        (root / "token").write_text("forgejo-token")
        (root / "token").chmod(0o600)
        (root / "journal").mkdir(mode=0o700)

        env = {"GITHUB_TOKEN": "gh-secret-token"}
        if selected_urls is not None:
            env["FORGEJO_MANUAL_INPUTS"] = json.dumps({"source_urls": ",".join(selected_urls)})

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, env, clear=True),
            patch("repo_mirror.forgejo_control_config.ForgejoControlAPI", return_value=fj_api),
            patch("repo_mirror.forgejo_git.LocalForgejoAPI", return_value=fj_api),
            patch("repo_mirror.forgejo_schedule._build_auto_discovery_source_client", return_value=lambda _s: src_api),
            patch("repo_mirror.forgejo_schedule.subprocess.Popen", side_effect=spawn),
            patch("repo_mirror.source_recreate_recovery.subprocess.run", side_effect=intercept_git),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            exit_code = forgejo_schedule.main(
                [
                    "run",
                    "--manifest",
                    str(root / "manifest"),
                    "--token-file",
                    str(root / "token"),
                    "--timestamp-secret-file",
                    str(root / "secret"),
                    "--journal-dir",
                    str(root / "journal"),
                    "--owner",
                    "dest",
                    "--lock",
                    str(root / "lock"),
                    "--installation",
                    "123456",
                    "--helper",
                    str(root / "helper.py"),
                    "--forgejo-config-repo",
                    "dest/control",
                    "--forgejo-config-id",
                    "99",
                    "--asset-max-bytes",
                    "1048576",
                ]
            )
        final_doc = json.loads(fj_api.control_files["config.json"].decode("utf-8"))
        return {
            "exit_code": exit_code,
            "output": stdout.getvalue() + stderr.getvalue(),
            "final_doc": final_doc,
            "publish_calls": fj_api.replace_puts,
            "dest_repos": dict(fj_api.repos),
            "dest_calls": list(fj_api.calls),
            "mirrored": launched,
            "git_envs": recorded_git_envs,
        }


class RecreateParityTests(unittest.TestCase):
    def _run_both(
        self,
        *,
        repos_builder,
        src_routes,
        src_pages=None,
        gh_existing=None,
        fj_existing=None,
        auto_discoveries=None,
        selected_urls=None,
        lineage_urls=None,
        fail_on_mirror=False,
    ):
        gh_doc = _make_config("github", repos_builder("main"), auto_discoveries=auto_discoveries)
        fj_doc = _make_config("forgejo", repos_builder("forgejo-labadmin"), auto_discoveries=auto_discoveries)

        gh_src = FakeSourceAPI(routes=src_routes, pages_routes=src_pages)
        fj_src = FakeSourceAPI(routes=src_routes, pages_routes=src_pages)

        gh_dst = FakeDestinationAPI(existing=gh_existing or {})
        fj_dst = FakeForgejoAPI(owner="dest", existing=fj_existing or {}, control_repo="dest/control")

        gh_res = _run_github_entry(
            gh_doc,
            gh_src,
            gh_dst,
            selected_urls=selected_urls,
            lineage_urls=lineage_urls,
            fail_on_mirror=fail_on_mirror,
        )
        fj_res = _run_forgejo_entry(
            fj_doc,
            fj_src,
            fj_dst,
            selected_urls=selected_urls,
            lineage_urls=lineage_urls,
            fail_on_mirror=fail_on_mirror,
        )
        return gh_res, fj_res

    def test_parity_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst_bare = _init_bare_with_commits(tmp, "dst", ["c1", "c2"])
            src_shared = _init_bare_with_commits(tmp, "src-shared", ["c3"], base_repo=dst_bare)
            src_disjoint = _init_bare_with_commits(tmp, "src-disjoint", ["other1"])

            cases = [
                {
                    "name": "github_source_recreated_shared_lineage",
                    "repos": lambda prof: [
                        {"source": {"url": "https://github.com/alice/demo", "id": 101}, "mirrors": {prof: {"id": 5001}}}
                    ],
                    "src_routes": {
                        "https://api.github.com/repos/alice/demo": {
                            "id": 202,
                            "name": "demo",
                            "full_name": "alice/demo",
                            "clone_url": "https://github.com/alice/demo.git",
                            "default_branch": "main",
                        }
                    },
                    "gh_existing": {
                        "mirror-alice-demo": _dest_repo_gh("mirror-alice-demo", 5001, "[repo-mirror: github:https://github.com/alice/demo]")
                    },
                    "fj_existing": {
                        "demo": _dest_repo_fj("demo", 5001, "repo-mirror-source: github.com/alice/demo")
                    },
                    "lineage_urls": {
                        "https://github.com/dest/mirror-alice-demo.git": dst_bare,
                        "http://127.0.0.1:3000/dest/demo.git": dst_bare,
                        "https://github.com/alice/demo.git": src_shared,
                    },
                    "expect_exit": 0,
                    "expect_publish": 1,
                    "expect_source_ids": [202],
                    "expect_line": "source recreated source_id=101 new_id=202 archive=",
                    "expect_mirrored_count": 1,
                },
                {
                    "name": "forgejo_source_recreated_shared_lineage_no_github_token_leak",
                    "repos": lambda prof: [
                        {
                            "source": {"type": "forgejo", "url": "https://codeberg.org/alice/demo", "id": 101},
                            "mirrors": {prof: {"id": 5001}},
                        }
                    ],
                    "src_routes": {
                        "https://codeberg.org/api/v1/repos/alice/demo": {
                            "id": 202,
                            "name": "demo",
                            "full_name": "alice/demo",
                            "clone_url": "https://codeberg.org/alice/demo.git",
                            "default_branch": "main",
                        }
                    },
                    "gh_existing": {
                        "mirror-alice-demo": _dest_repo_gh(
                            "mirror-alice-demo",
                            5001,
                            "[repo-mirror: forgejo:https://codeberg.org/alice/demo]",
                        )
                    },
                    "fj_existing": {
                        "demo": _dest_repo_fj("demo", 5001, "repo-mirror-source: codeberg.org/alice/demo")
                    },
                    "lineage_urls": {
                        "https://github.com/dest/mirror-alice-demo.git": dst_bare,
                        "http://127.0.0.1:3000/dest/demo.git": dst_bare,
                        "https://codeberg.org/alice/demo.git": src_shared,
                    },
                    "expect_exit": 0,
                    "expect_publish": 1,
                    "expect_source_ids": [202],
                    "expect_line": "source recreated source_id=101 new_id=202 archive=",
                    "expect_mirrored_count": 1,
                    "check_no_gh_token_on_forgejo_fetch": True,
                },
                {
                    "name": "gitlab_source_fails_closed_zero_writes",
                    "repos": lambda prof: [
                        {
                            "source": {"type": "gitlab", "url": "https://gitlab.com/team/demo", "id": 101},
                            "mirrors": {prof: {"name": "mirror-gl", "id": 5001}},
                        }
                    ],
                    "src_routes": {},
                    "gh_existing": {
                        "mirror-gl": _dest_repo_gh("mirror-gl", 5001, "[repo-mirror: gitlab:https://gitlab.com/team/demo]")
                    },
                    "fj_existing": {
                        "mirror-gl": _dest_repo_fj("mirror-gl", 5001, "repo-mirror-source: gitlab.com/team/demo")
                    },
                    "fail_on_mirror": True,
                    "expect_exit": 1,
                    "expect_publish": 0,
                    "expect_zero_dest_writes": True,
                    "expect_source_ids": [101],
                },
                {
                    "name": "missing_destination_pin_conflict_zero_writes",
                    "repos": lambda prof: [
                        {"source": {"url": "https://github.com/alice/demo", "id": 101}, "mirrors": {prof: {}}}
                    ],
                    "src_routes": {
                        "https://api.github.com/repos/alice/demo": {
                            "id": 202,
                            "name": "demo",
                            "full_name": "alice/demo",
                            "clone_url": "https://github.com/alice/demo.git",
                            "default_branch": "main",
                        }
                    },
                    "expect_exit": 1,
                    "expect_publish": 0,
                    "expect_zero_dest_writes": True,
                    "expect_source_ids": [101],
                    "expect_conflict": "recreated source requires pinned destination id; manual re-pin required",
                    "expect_mirrored_count": 0,
                },
                {
                    "name": "disjoint_lineage_conflict_zero_writes",
                    "repos": lambda prof: [
                        {"source": {"url": "https://github.com/alice/demo", "id": 101}, "mirrors": {prof: {"id": 5001}}}
                    ],
                    "src_routes": {
                        "https://api.github.com/repos/alice/demo": {
                            "id": 202,
                            "name": "demo",
                            "full_name": "alice/demo",
                            "clone_url": "https://github.com/alice/demo.git",
                            "default_branch": "main",
                        }
                    },
                    "gh_existing": {
                        "mirror-alice-demo": _dest_repo_gh("mirror-alice-demo", 5001, "[repo-mirror: github:https://github.com/alice/demo]")
                    },
                    "fj_existing": {
                        "demo": _dest_repo_fj("demo", 5001, "repo-mirror-source: github.com/alice/demo")
                    },
                    "lineage_urls": {
                        "https://github.com/dest/mirror-alice-demo.git": dst_bare,
                        "http://127.0.0.1:3000/dest/demo.git": dst_bare,
                        "https://github.com/alice/demo.git": src_disjoint,
                    },
                    "expect_exit": 1,
                    "expect_publish": 0,
                    "expect_zero_dest_writes": True,
                    "expect_source_ids": [101],
                    "expect_conflict": "recreated source has no shared commit lineage; manual re-pin required",
                    "expect_mirrored_count": 0,
                },
                {
                    "name": "pinned_source_still_alive_fails_pin_mismatch",
                    "repos": lambda prof: [
                        {"source": {"url": "https://github.com/alice/demo", "id": 101}, "mirrors": {prof: {"id": 5001}}}
                    ],
                    "src_routes": {
                        "https://api.github.com/repos/alice/demo": {
                            "id": 202,
                            "name": "demo",
                            "full_name": "alice/demo",
                            "clone_url": "https://github.com/alice/demo.git",
                            "default_branch": "main",
                        },
                        "https://api.github.com/repositories/101": {"id": 101, "full_name": "alice/demo"},
                    },
                    "gh_existing": {
                        "mirror-alice-demo": _dest_repo_gh("mirror-alice-demo", 5001, "[repo-mirror: github:https://github.com/alice/demo]")
                    },
                    "fj_existing": {
                        "demo": _dest_repo_fj("demo", 5001, "repo-mirror-source: github.com/alice/demo")
                    },
                    "fail_on_mirror": True,
                    "expect_exit": 1,
                    "expect_publish": 0,
                    "expect_zero_dest_writes": True,
                    "expect_source_ids": [101],
                },
                {
                    "name": "selected_url_scopes_recovery_to_selected_entry",
                    "repos": lambda prof: [
                        {"source": {"url": "https://github.com/alice/demo", "id": 101}, "mirrors": {prof: {"id": 5001}}},
                        {"source": {"url": "https://github.com/alice/other", "id": 102}, "mirrors": {prof: {"id": 5002}}},
                    ],
                    "src_routes": {
                        "https://api.github.com/repos/alice/demo": {
                            "id": 202,
                            "name": "demo",
                            "full_name": "alice/demo",
                            "clone_url": "https://github.com/alice/demo.git",
                            "default_branch": "main",
                        },
                        "https://api.github.com/repos/alice/other": {
                            "id": 203,
                            "name": "other",
                            "full_name": "alice/other",
                            "clone_url": "https://github.com/alice/other.git",
                            "default_branch": "main",
                        },
                    },
                    "gh_existing": {
                        "mirror-alice-demo": _dest_repo_gh("mirror-alice-demo", 5001, "[repo-mirror: github:https://github.com/alice/demo]"),
                        "mirror-alice-other": _dest_repo_gh("mirror-alice-other", 5002, "[repo-mirror: github:https://github.com/alice/other]"),
                    },
                    "fj_existing": {
                        "demo": _dest_repo_fj("demo", 5001, "repo-mirror-source: github.com/alice/demo"),
                        "other": _dest_repo_fj("other", 5002, "repo-mirror-source: github.com/alice/other"),
                    },
                    "selected_urls": ["https://github.com/alice/other"],
                    "lineage_urls": {
                        "https://github.com/dest/mirror-alice-other.git": dst_bare,
                        "http://127.0.0.1:3000/dest/other.git": dst_bare,
                        "https://github.com/alice/other.git": src_shared,
                    },
                    "expect_exit": 0,
                    "expect_publish": 1,
                    "expect_source_ids": [101, 203],
                    "expect_line": "source recreated source_id=102 new_id=203 archive=",
                    "expect_mirrored_count": 1,
                },
                {
                    "name": "rule_derived_github_and_forgejo_adopt_while_gitlab_conflicts",
                    "auto_discoveries": [
                        {"url": "https://github.com/Alice", "id": 10},
                        {"url": "https://codeberg.org/Bob", "id": 20},
                        {"url": "https://gitlab.com/Team", "id": 30},
                    ],
                    "repos": lambda prof: [
                        {
                            "source": {"url": "https://github.com/Alice/gh-app", "id": 101},
                            "mirrors": {prof: {"name": "mirror-Alice-gh-app", "id": 5001}},
                            "discovered_by": "https://github.com/Alice",
                        },
                        {
                            "source": {"type": "forgejo", "url": "https://codeberg.org/Bob/fj-app", "id": 102},
                            "mirrors": {prof: {"name": "mirror-Bob-fj-app", "id": 5002}},
                            "discovered_by": "https://codeberg.org/Bob",
                        },
                        {
                            "source": {"type": "gitlab", "url": "https://gitlab.com/Team/gl-app", "id": 103},
                            "mirrors": {prof: {"name": "mirror-Team-gl-app", "id": 5003}},
                            "discovered_by": "https://gitlab.com/Team",
                        },
                    ],
                    "src_routes": {
                        "https://api.github.com/users/Alice": {"id": 10, "login": "Alice", "type": "User"},
                        "https://codeberg.org/api/v1/orgs/Bob": {"id": 20, "username": "Bob"},
                        "https://gitlab.com/api/v4/groups/Team": {"id": 30, "full_path": "Team", "visibility": "public"},
                    },
                    "src_pages": {
                        "https://api.github.com/users/Alice/repos?type=owner": [
                            {"id": 201, "name": "gh-app", "full_name": "Alice/gh-app", "clone_url": "https://github.com/Alice/gh-app.git", "private": False},
                        ],
                        "https://codeberg.org/api/v1/orgs/Bob/repos": [
                            {"id": 202, "name": "fj-app", "full_name": "Bob/fj-app", "clone_url": "https://codeberg.org/Bob/fj-app.git", "private": False},
                        ],
                        "https://gitlab.com/api/v4/groups/Team/projects?include_subgroups=false&with_shared=false": [
                            {"id": 203, "path": "gl-app", "path_with_namespace": "Team/gl-app", "http_url_to_repo": "https://gitlab.com/Team/gl-app.git", "visibility": "public"},
                        ],
                    },
                    "gh_existing": {
                        "mirror-alice-gh-app": _dest_repo_gh("mirror-Alice-gh-app", 5001, "[repo-mirror: github:https://github.com/Alice/gh-app]"),
                        "mirror-bob-fj-app": _dest_repo_gh("mirror-Bob-fj-app", 5002, "[repo-mirror: forgejo:https://codeberg.org/Bob/fj-app]"),
                        "mirror-team-gl-app": _dest_repo_gh("mirror-Team-gl-app", 5003, "[repo-mirror: gitlab:https://gitlab.com/Team/gl-app]"),
                    },
                    "fj_existing": {
                        "mirror-alice-gh-app": _dest_repo_fj("mirror-Alice-gh-app", 5001, "repo-mirror-source: github.com/Alice/gh-app"),
                        "mirror-bob-fj-app": _dest_repo_fj("mirror-Bob-fj-app", 5002, "repo-mirror-source: codeberg.org/Bob/fj-app"),
                        "mirror-team-gl-app": _dest_repo_fj("mirror-Team-gl-app", 5003, "repo-mirror-source: gitlab.com/Team/gl-app"),
                    },
                    "expect_exit": 0,
                    "expect_publish": 2,
                    "expect_source_ids": [103, 201, 202],
                    "sort_ids": True,
                    "expect_mirrored_count": 2,
                },
            ]

            for case in cases:
                with self.subTest(case=case["name"]):
                    gh_res, fj_res = self._run_both(
                        repos_builder=case["repos"],
                        src_routes=case["src_routes"],
                        src_pages=case.get("src_pages"),
                        gh_existing=case.get("gh_existing"),
                        fj_existing=case.get("fj_existing"),
                        auto_discoveries=case.get("auto_discoveries"),
                        selected_urls=case.get("selected_urls"),
                        lineage_urls=case.get("lineage_urls"),
                        fail_on_mirror=case.get("fail_on_mirror", False),
                    )
                    for runner_name, res in (("github", gh_res), ("forgejo", fj_res)):
                        self.assertEqual(res["exit_code"], case["expect_exit"], f"{runner_name}: {res['output']}")
                        self.assertEqual(res["publish_calls"], case["expect_publish"], f"{runner_name}: {res['output']}")
                        actual_ids = [r["source"]["id"] for r in res["final_doc"]["repositories"]]
                        if case.get("sort_ids"):
                            actual_ids = sorted(actual_ids)
                        self.assertEqual(actual_ids, case["expect_source_ids"], f"{runner_name}: {actual_ids}")
                        if "expect_line" in case:
                            self.assertIn(case["expect_line"], res["output"], f"{runner_name}: {res['output']}")
                        if "expect_conflict" in case:
                            self.assertIn(case["expect_conflict"], res["output"], f"{runner_name}: {res['output']}")
                        if "expect_mirrored_count" in case:
                            self.assertEqual(len(res["mirrored"]), case["expect_mirrored_count"], f"{runner_name}: {res['mirrored']}")
                        if case.get("expect_zero_dest_writes"):
                            self.assertFalse(
                                any(
                                    m in ("PATCH", "POST") or (m == "PUT" and "failures.json" not in p)
                                    for m, p, _ in res["dest_calls"]
                                ),
                                f"{runner_name}: unexpected dest writes {res['dest_calls']}",
                            )
                        if case.get("check_no_gh_token_on_forgejo_fetch"):
                            for cmd, fetch_env in res["git_envs"]:
                                if any("codeberg.org" in str(arg) for arg in cmd) or src_shared in cmd:
                                    self.assertNotIn("gh-secret-token", str(fetch_env))
                                    self.assertNotIn("GIT_CONFIG_VALUE_0", fetch_env)


class ForgejoRecreateRegressionTests(unittest.TestCase):
    def test_shared_owner_conflict_fails_closed_and_mirrors_sibling(self):
        src = FakeSourceAPI(
            {
                "https://api.github.com/users/alice": {"id": 10, "login": "alice", "type": "User"},
                "https://api.github.com/repos/alice/demo": {
                    "id": 200,
                    "name": "demo",
                    "full_name": "alice/demo",
                    "clone_url": "https://github.com/alice/demo.git",
                    "private": False,
                    "default_branch": "main",
                },
                "https://api.github.com/repos/alice/healthy": {
                    "id": 201,
                    "name": "healthy",
                    "full_name": "alice/healthy",
                    "clone_url": "https://github.com/alice/healthy.git",
                    "private": False,
                    "default_branch": "main",
                },
            },
            {
                "https://api.github.com/users/alice/repos?type=owner": [
                    {
                        "id": 200,
                        "name": "demo",
                        "full_name": "alice/demo",
                        "clone_url": "https://github.com/alice/demo.git",
                        "private": False,
                        "default_branch": "main",
                    },
                    {
                        "id": 201,
                        "name": "healthy",
                        "full_name": "alice/healthy",
                        "clone_url": "https://github.com/alice/healthy.git",
                        "private": False,
                        "default_branch": "main",
                    },
                ]
            },
        )
        fj_doc = _make_config(
            "forgejo",
            [
                {"source": {"url": "https://github.com/alice/demo", "id": 100}, "mirrors": {"forgejo-labadmin": {}}},
                {"source": {"url": "https://github.com/alice/healthy", "id": 201}, "mirrors": {"forgejo-labadmin": {"id": 501}}},
            ],
            auto_discoveries=[{"url": "https://github.com/alice", "destination_name_prefix": "mirror-alice", "id": 10}],
        )
        fj_dst = FakeForgejoAPI(
            owner="dest",
            existing={
                "demo": _dest_repo_fj("demo", 500, "repo-mirror-source: github.com/alice/demo"),
                "healthy": _dest_repo_fj("healthy", 501, "repo-mirror-source: github.com/alice/healthy"),
            },
            control_repo="dest/control",
        )
        res = _run_forgejo_entry(fj_doc, src, fj_dst)
        self.assertEqual(res["exit_code"], 1, res["output"])
        self.assertIn("1 succeeded, 1 failed", res["output"])
        self.assertIn("FAILED: recreated source requires pinned destination id; manual re-pin required", res["output"])
        self.assertEqual(res["mirrored"], ["https://github.com/alice/healthy"])
        self.assertFalse(
            any(m in ("PATCH", "POST", "PUT") and "demo" in p for m, p, _ in res["dest_calls"]),
            res["dest_calls"],
        )

    def test_recovery_without_groups_never_schedules_retained_gitlab_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst_bare = _init_bare_with_commits(Path(tmp), "dst", ["c1"])
            src = FakeSourceAPI(
                {
                    "https://api.github.com/repos/alice/demo": {
                        "id": 200,
                        "name": "demo",
                        "full_name": "alice/demo",
                        "clone_url": "https://github.com/alice/demo.git",
                        "private": False,
                        "default_branch": "main",
                    },
                }
            )
            doc = _make_config(
                "forgejo",
                [
                    {"source": {"url": "https://github.com/alice/demo", "id": 100}, "mirrors": {"forgejo-labadmin": {"id": 500}}},
                    {
                        "source": {"url": "https://gitlab.com/team/retained", "type": "gitlab", "id": 999},
                        "mirrors": {"forgejo-labadmin": {"name": "gitlab-0123456789abcdef01234567", "id": 600}},
                    },
                ],
            )
            fj_dst = FakeForgejoAPI(
                owner="dest",
                existing={"demo": _dest_repo_fj("demo", 500, "repo-mirror-source: github.com/alice/demo")},
                control_repo="dest/control",
            )
            res = _run_forgejo_entry(
                doc,
                src,
                fj_dst,
                lineage_urls={
                    "http://127.0.0.1:3000/dest/demo.git": str(dst_bare),
                    "https://github.com/alice/demo.git": str(dst_bare),
                },
            )
            self.assertEqual(res["exit_code"], 0, res["output"])
            self.assertEqual(res["mirrored"], ["https://github.com/alice/demo"])

    def test_double_count_guard_recreate_and_identity_conflict(self):
        src = FakeSourceAPI(
            {
                "https://api.github.com/users/alice": {"id": 10, "login": "alice", "type": "User"},
                "https://api.github.com/repos/alice/demo": {
                    "id": 200,
                    "name": "demo",
                    "full_name": "alice/demo",
                    "clone_url": "https://github.com/alice/demo.git",
                    "private": False,
                    "default_branch": "main",
                },
            },
            {
                "https://api.github.com/users/alice/repos?type=owner": [
                    {
                        "id": 200,
                        "name": "demo",
                        "full_name": "alice/demo",
                        "clone_url": "https://github.com/alice/demo.git",
                        "private": False,
                        "default_branch": "main",
                    }
                ]
            },
        )
        fj_doc = _make_config(
            "forgejo",
            [{"source": {"url": "https://github.com/alice/demo", "id": 100}, "mirrors": {"forgejo-labadmin": {}}}],
            auto_discoveries=[{"url": "https://github.com/alice", "destination_name_prefix": "mirror-alice", "id": 10}],
        )
        fj_dst = FakeForgejoAPI(
            owner="dest",
            existing={"demo": _dest_repo_fj("demo", 500, "repo-mirror-source: github.com/alice/demo")},
            control_repo="dest/control",
        )
        res = _run_forgejo_entry(fj_doc, src, fj_dst)
        self.assertEqual(res["exit_code"], 1, res["output"])
        self.assertIn("Batch: 0 succeeded, 1 failed", res["output"])
        self.assertEqual(res["output"].count("FAILED:"), 1, res["output"])

    def test_normalize_origin_rejects_embedded_credentials_and_brackets_ipv6(self):
        from repo_mirror.source_recreate_recovery import _normalize_origin

        self.assertIsNone(_normalize_origin("http://user:pass@127.0.0.1:3000/repo.git"))
        self.assertIsNone(_normalize_origin("http://user@127.0.0.1:3000/repo.git"))
        self.assertEqual(_normalize_origin("http://[::1]:3000/repo.git"), "http://[::1]:3000")
        self.assertEqual(_normalize_origin("https://[::1]/repo.git"), "https://[::1]")

    def test_get_repository_by_id_rejects_bool_id(self):
        from repo_mirror.auto_discoveries_onboarding import (
            ForgejoDestinationOnboardingAdapter,
            GitHubDestinationOnboardingAdapter,
        )

        gh_dst = Mock()
        gh_dst.request.return_value = {"id": True}
        gh_adapter = GitHubDestinationOnboardingAdapter(gh_dst, "dest", "personal")
        self.assertIsNone(gh_adapter.get_repository_by_id(1))

        fj_api = Mock()
        fj_api.request.return_value = {"id": True}
        fj_adapter = ForgejoDestinationOnboardingAdapter(fj_api, "dest")
        self.assertIsNone(fj_adapter.get_repository_by_id(1))


if __name__ == "__main__":
    unittest.main()

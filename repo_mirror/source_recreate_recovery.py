"""Recover explicit GitHub repositories deleted and recreated under a new numeric ID."""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.parse import quote

from repo_mirror.adhoc import parse_repo_url
from repo_mirror.auto_discoveries_onboarding import (
    GitHubDestinationOnboardingAdapter,
    _confirm_github_source_deleted,
    _utc_timestamp,
)
from repo_mirror.config_json import unique_pairs
from repo_mirror.config_named import normalize_config
from repo_mirror.constants import GITHUB, NAME
from repo_mirror.git_sync import archive_name
from repo_mirror.github_api import not_found
from repo_mirror.graphql_api import GraphQLClient
from repo_mirror.logging_utils import safe_label
from repo_mirror.repository import validate_source_clone_url
from repo_mirror.sources import check_existing, destination_name, source_api_base, source_marker

_GITHUB_GIT_URL = re.compile(
    r"https://github\.com(?::443)?/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\.git",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RecreateConflict:
    owner: str
    name: str
    pinned_id: int
    reason: str


@dataclass(frozen=True)
class RecoveredSource:
    owner: str
    name: str
    old_id: int
    new_id: int
    archive_name: str


@dataclass(frozen=True)
class RecreateRecoveryResult:
    config_bytes: bytes
    recovered: tuple[RecoveredSource, ...]
    conflicts: tuple[RecreateConflict, ...]


@dataclass(frozen=True)
class LineageCheckResult:
    proven: bool
    reason: str | None = None


@dataclass(frozen=True)
class _Candidate:
    raw_index: int
    raw_entry: dict
    owner: str
    name: str
    pinned_id: int
    source_stub: dict


def _sanitized_git_env():
    env = os.environ.copy()
    env.pop("GH_TOKEN", None)
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "GIT_LFS_SKIP_SMUDGE": "1",
        }
    )
    for key in list(env):
        if key.startswith("GIT_") and key not in (
            "GIT_CONFIG_NOSYSTEM",
            "GIT_CONFIG_GLOBAL",
            "GIT_TERMINAL_PROMPT",
            "GIT_ASKPASS",
            "GIT_LFS_SKIP_SMUDGE",
        ):
            del env[key]
    return env


def _is_github_git_url(url):
    return (
        isinstance(url, str)
        and bool(_GITHUB_GIT_URL.fullmatch(url))
        and all(part not in (".", "..") for part in url[:-4].split("/")[-2:])
    )


def _safe_credentials(token):
    current = token() if callable(token) else token
    auth = base64.b64encode(("x-access-token:" + current).encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": "AUTHORIZATION: basic " + auth,
    }


def _valid_branch_name(branch, env):
    if not isinstance(branch, str) or not branch or branch.startswith("-"):
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in branch):
        return False
    try:
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=" + os.devnull,
                "-c",
                "protocol.file.allow=never",
                "check-ref-format",
                f"refs/heads/{branch}",
            ],
            env=env,
            check=True,
            capture_output=True,
            timeout=15,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return True


def check_commit_lineage(
    dst_url,
    dst_branch,
    src_url,
    src_branch,
    token,
    *,
    init_timeout=15,
    fetch_timeout=60,
    count_timeout=30,
):
    """Prove shared commit history via graph-only fetches into a temporary bare repo."""
    env = _sanitized_git_env()
    if not _valid_branch_name(dst_branch, env) or not _valid_branch_name(src_branch, env):
        return LineageCheckResult(False, "recreated source has no default branch; manual re-pin required")

    def run_git(args, *, timeout, extra_env=None):
        cmd_env = env.copy()
        if extra_env:
            cmd_env.update(extra_env)
        return subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "protocol.file.allow=never", *args],
            env=cmd_env,
            check=True,
            capture_output=True,
            timeout=timeout,
        ).stdout

    try:
        with tempfile.TemporaryDirectory(prefix="repo-mirror-lineage-") as tmp:
            run_git(["init", "--bare", tmp], timeout=init_timeout)
            run_git(
                [
                    "-C",
                    tmp,
                    "fetch",
                    "--filter=tree:0",
                    "--no-tags",
                    "--",
                    dst_url,
                    f"refs/heads/{dst_branch}:refs/lineage/dst",
                ],
                timeout=fetch_timeout,
                extra_env=_safe_credentials(token) if _is_github_git_url(dst_url) else None,
            )
            run_git(
                [
                    "-C",
                    tmp,
                    "fetch",
                    "--filter=tree:0",
                    "--no-tags",
                    "--",
                    src_url,
                    f"refs/heads/{src_branch}:refs/lineage/src",
                ],
                timeout=fetch_timeout,
                extra_env=_safe_credentials(token) if _is_github_git_url(src_url) else None,
            )
            dst_count = int(
                run_git(["-C", tmp, "rev-list", "--count", "refs/lineage/dst"], timeout=count_timeout).strip()
            )
            src_count = int(
                run_git(["-C", tmp, "rev-list", "--count", "refs/lineage/src"], timeout=count_timeout).strip()
            )
            union_count = int(
                run_git(
                    ["-C", tmp, "rev-list", "--count", "refs/lineage/dst", "refs/lineage/src"],
                    timeout=count_timeout,
                ).strip()
            )
    except Exception:
        return LineageCheckResult(False, "recreated source lineage check failed; manual re-pin required")

    shared = dst_count + src_count - union_count
    if dst_count <= 0 or src_count <= 0 or shared <= 0:
        return LineageCheckResult(False, "recreated source has no shared commit lineage; manual re-pin required")
    return LineageCheckResult(True)


def _archive_name_matches(dest_name, candidate_name):
    if not isinstance(candidate_name, str) or not NAME.fullmatch(candidate_name):
        return False
    prefix = archive_name(dest_name, "20000101T000000Z")[:-16]
    return bool(re.fullmatch(re.escape(prefix) + r"\d{8}T\d{6}Z", candidate_name))


def _fetch_live_metadata(github_src, candidates, use_graphql):
    if use_graphql:
        repos = [(c.owner, c.name) for c in candidates]
        try:
            return GraphQLClient(github_src).fetch_repositories_metadata(repos, allow_not_found=True)
        except Exception as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            return {}
    metadata = {}
    for c in candidates:
        key = (c.owner.lower(), c.name.lower())
        if key in metadata:
            continue
        target = f"{GITHUB}/repos/{quote(c.owner, safe='')}/{quote(c.name, safe='')}"
        try:
            metadata[key] = github_src.request("GET", target)
        except Exception as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            metadata[key] = None
    return metadata


def _lookup_archived_by_id(dst, owner, dest_name, old_dest_id, marker):
    try:
        repo = dst.request("GET", f"{GITHUB}/repositories/{old_dest_id}")
    except HTTPError as exc:
        if not_found(exc):
            exc.close()
            return None
        raise
    if not isinstance(repo, dict) or repo.get("id") != old_dest_id:
        return None
    repo_name = repo.get("name")
    full_name = repo.get("full_name")
    if (
        not isinstance(repo_name, str)
        or not isinstance(full_name, str)
        or full_name.lower() != f"{owner}/{repo_name}".lower()
        or not _archive_name_matches(dest_name, repo_name)
    ):
        return None
    check_existing(repo, marker)
    return repo


def recover_recreated_sources(
    config_bytes,
    store,
    source_client,
    dst,
    token,
    *,
    owner,
    account_type="organization",
    use_graphql=True,
    selected_urls=None,
    archive_timestamp=None,
    stream=None,
):
    """Archive and re-pin explicit GitHub entries deleted and recreated with shared lineage."""
    if stream is None:
        stream = sys.stderr
    raw_config = json.loads(config_bytes, object_pairs_hook=unique_pairs)
    normalize_config(raw_config)
    profile = next(iter(raw_config["destinations"]))

    selected_set = None
    if isinstance(selected_urls, str) and selected_urls.strip():
        selected_set = {part.strip().lower() for part in selected_urls.split(",") if part.strip()}

    candidates = []
    for raw_index, raw_entry in enumerate(raw_config["repositories"]):
        if "discovered_by" in raw_entry:
            continue
        source_cfg = raw_entry["source"]
        pinned_id = source_cfg.get("id")
        if type(pinned_id) is not int or pinned_id <= 0:
            continue
        if selected_set is not None and source_cfg["url"].lower() not in selected_set:
            continue
        kind, base, src_owner, src_name = parse_repo_url(
            source_cfg["url"],
            source_type=source_cfg.get("type"),
        )
        source_stub = {"type": kind, "base_url": base, "owner": src_owner}
        if kind != "github" or source_api_base(source_stub) != GITHUB:
            continue
        candidates.append(
            _Candidate(
                raw_index=raw_index,
                raw_entry=raw_entry,
                owner=src_owner,
                name=src_name,
                pinned_id=pinned_id,
                source_stub=source_stub,
            )
        )

    if not candidates:
        return RecreateRecoveryResult(config_bytes, (), ())

    github_src = source_client({"type": "github", "base_url": "https://github.com"})
    live_map = _fetch_live_metadata(github_src, candidates, use_graphql)

    recreated_candidates = []
    for candidate in candidates:
        live_meta = live_map.get((candidate.owner.lower(), candidate.name.lower()))
        if not isinstance(live_meta, dict):
            continue
        new_id = live_meta.get("id")
        if type(new_id) is not int or new_id <= 0 or new_id == candidate.pinned_id:
            continue
        full_name = live_meta.get("full_name")
        if not isinstance(full_name, str) or full_name.lower() != f"{candidate.owner}/{candidate.name}".lower():
            continue
        try:
            validate_source_clone_url(candidate.source_stub, candidate.name, live_meta)
        except Exception:
            continue
        recreated_candidates.append((candidate, live_meta, new_id))

    if not recreated_candidates:
        return RecreateRecoveryResult(config_bytes, (), ())

    resolved_store = store() if callable(store) else store
    if resolved_store is None:
        return RecreateRecoveryResult(config_bytes, (), ())
    try:
        current, _ = resolved_store.read()
    except Exception as exc:
        if isinstance(exc, HTTPError):
            exc.close()
        return RecreateRecoveryResult(config_bytes, (), ())
    if current != config_bytes:
        raise ValueError("authoritative configuration differs from checkout")

    destination_adapter = GitHubDestinationOnboardingAdapter(dst, owner, account_type)

    recovered = []
    conflicts = []

    for candidate, live_meta, new_id in recreated_candidates:
        src_owner = candidate.owner
        src_name = candidate.name
        pinned_id = candidate.pinned_id
        raw_index = candidate.raw_index
        raw_entry = candidate.raw_entry
        source_stub = candidate.source_stub

        status, deleted_reason = _confirm_github_source_deleted(source_stub, pinned_id, github_src)
        if status == "alive":
            continue
        if status != "deleted":
            conflicts.append(
                RecreateConflict(
                    src_owner,
                    src_name,
                    pinned_id,
                    deleted_reason or "could not confirm upstream repository deletion",
                )
            )
            continue

        mirror_cfg = raw_entry["mirrors"][profile]
        if "legacy" in mirror_cfg:
            conflicts.append(
                RecreateConflict(
                    src_owner,
                    src_name,
                    pinned_id,
                    "recreated source with legacy binding requires manual reconciliation",
                )
            )
            continue

        old_dest_id = mirror_cfg.get("id")
        if type(old_dest_id) is not int or old_dest_id <= 0:
            conflicts.append(
                RecreateConflict(
                    src_owner,
                    src_name,
                    pinned_id,
                    "recreated source requires pinned destination id; manual re-pin required",
                )
            )
            continue

        source_with_mirror = {**source_stub, "mirror": mirror_cfg}
        dest_name = destination_name(source_with_mirror, src_name)
        marker = source_marker(source_stub, src_name)

        try:
            existing = destination_adapter.get_repository(dest_name)
        except Exception:
            conflicts.append(
                RecreateConflict(
                    src_owner,
                    src_name,
                    pinned_id,
                    "recreated source destination identity mismatch",
                )
            )
            continue

        if existing is not None:
            if (
                not isinstance(existing, dict)
                or type(existing.get("id")) is not int
                or existing["id"] != old_dest_id
                or str(existing.get("full_name", "")).lower() != f"{owner}/{dest_name}".lower()
            ):
                conflicts.append(
                    RecreateConflict(
                        src_owner,
                        src_name,
                        pinned_id,
                        "recreated source destination identity mismatch",
                    )
                )
                continue
            try:
                check_existing(existing, marker)
            except Exception:
                conflicts.append(
                    RecreateConflict(
                        src_owner,
                        src_name,
                        pinned_id,
                        "destination collision: repository has no matching source marker",
                    )
                )
                continue
            lineage_repo_name = dest_name
            lineage_dest_default = existing.get("default_branch")
            needs_rename = True
            previous_archive = None
        else:
            try:
                archived_repo = _lookup_archived_by_id(dst, owner, dest_name, old_dest_id, marker)
            except Exception:
                archived_repo = None
            if archived_repo is None:
                conflicts.append(
                    RecreateConflict(
                        src_owner,
                        src_name,
                        pinned_id,
                        "recreated source destination missing; manual re-pin required",
                    )
                )
                continue
            lineage_repo_name = archived_repo["name"]
            lineage_dest_default = archived_repo.get("default_branch")
            needs_rename = False
            previous_archive = archived_repo["name"]

        dst_git_url = f"https://github.com/{owner}/{lineage_repo_name}.git"
        src_git_url = f"https://github.com/{src_owner}/{src_name}.git"
        try:
            lineage = check_commit_lineage(
                dst_git_url,
                lineage_dest_default,
                src_git_url,
                live_meta.get("default_branch"),
                token,
            )
        except Exception:
            lineage = LineageCheckResult(False, "recreated source lineage check failed; manual re-pin required")
        if not lineage.proven:
            conflicts.append(
                RecreateConflict(
                    src_owner,
                    src_name,
                    pinned_id,
                    lineage.reason or "recreated source lineage check failed; manual re-pin required",
                )
            )
            continue

        try:
            current, sha = resolved_store.read()
        except Exception:
            conflicts.append(
                RecreateConflict(
                    src_owner,
                    src_name,
                    pinned_id,
                    "recreated source publication failed; archived destination left in place; reconcile manually",
                )
            )
            continue
        if current != config_bytes:
            conflicts.append(
                RecreateConflict(
                    src_owner,
                    src_name,
                    pinned_id,
                    "authoritative configuration differs from checkout",
                )
            )
            continue

        if needs_rename:
            stamp = archive_timestamp or _utc_timestamp()
            target_archive = archive_name(dest_name, stamp)
            try:
                if destination_adapter.get_repository(target_archive) is not None:
                    conflicts.append(
                        RecreateConflict(
                            src_owner,
                            src_name,
                            pinned_id,
                            "recreated source archive name already exists",
                        )
                    )
                    continue
            except Exception:
                conflicts.append(
                    RecreateConflict(
                        src_owner,
                        src_name,
                        pinned_id,
                        "recreated source destination rename verification failed",
                    )
                )
                continue
            try:
                destination_adapter.rename_repository(dest_name, target_archive, expected_id=old_dest_id)
            except Exception:
                conflicts.append(
                    RecreateConflict(
                        src_owner,
                        src_name,
                        pinned_id,
                        "recreated source destination rename verification failed",
                    )
                )
                continue
            archived_name = target_archive
        else:
            archived_name = str(previous_archive)

        try:
            private = mirror_cfg.get("visibility", "private") != "public"
            new_dest_id = destination_adapter.create_repository(dest_name, private, marker)
            destination_adapter.disable_actions(dest_name)
            destination_adapter.verify_repository(dest_name, new_dest_id, private=private, marker=marker)

            doc = json.loads(config_bytes, object_pairs_hook=unique_pairs)
            entry = doc["repositories"][raw_index]
            if (
                entry["source"]["url"] != raw_entry["source"]["url"]
                or entry["source"].get("id") != pinned_id
                or entry["mirrors"][profile].get("id") != old_dest_id
            ):
                raise ValueError("authoritative configuration differs from checkout")
            entry["source"]["id"] = new_id
            entry["mirrors"][profile]["id"] = new_dest_id
            normalize_config(doc)
            after = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            resolved_store.publish(sha, after)
            observed, _ = resolved_store.read()
            if observed != after:
                raise ValueError("configuration readback mismatch")
        except Exception:
            conflicts.append(
                RecreateConflict(
                    src_owner,
                    src_name,
                    pinned_id,
                    "recreated source publication failed; archived destination left in place; reconcile manually",
                )
            )
            continue

        config_bytes = after
        print(
            f"source recreated source_id={pinned_id} new_id={new_id} archive={safe_label(archived_name)}",
            file=stream,
            flush=True,
        )
        recovered.append(RecoveredSource(src_owner, src_name, pinned_id, new_id, archived_name))

    return RecreateRecoveryResult(config_bytes, tuple(recovered), tuple(conflicts))

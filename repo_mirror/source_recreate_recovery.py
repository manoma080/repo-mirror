"""Recover explicit GitHub and Forgejo repositories deleted and recreated under a new numeric ID."""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.parse import quote, urlparse

from repo_mirror.adhoc import parse_repo_url
from repo_mirror.auto_discoveries_onboarding import _confirm_source_deleted, _utc_timestamp
from repo_mirror.config_json import unique_pairs
from repo_mirror.constants import GITHUB, NAME
from repo_mirror.git_sync import archive_name
from repo_mirror.gitlab_onboarding_forgejo import group_origin_key
from repo_mirror.graphql_api import GraphQLClient
from repo_mirror.logging_utils import safe_label
from repo_mirror.repository import validate_source_clone_url
from repo_mirror.sources import source_api_base


@dataclass(frozen=True)
class RecreateConflict:
    owner: str
    name: str
    pinned_id: int
    reason: str
    source_type: str = "github"
    base_url: str = "https://github.com"


@dataclass(frozen=True)
class RecoveredSource:
    owner: str
    name: str
    old_id: int
    new_id: int
    archive_name: str
    source_type: str = "github"
    base_url: str = "https://github.com"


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


def recreate_conflict_key(source_type, base_url, owner, name, pinned_id):
    return (source_type, group_origin_key(base_url), owner.lower(), name.lower(), pinned_id)


def recreate_conflict_map(conflicts):
    return {
        recreate_conflict_key(c.source_type, c.base_url, c.owner, c.name, c.pinned_id): c.reason
        for c in conflicts
    }


def _sanitized_git_env():
    env = os.environ.copy()
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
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


def _normalize_origin(url):
    if not isinstance(url, str) or not url:
        return None
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    if port is not None and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    return f"{scheme}://{netloc}"


def _credentials_for_url(url, git_credentials):
    if not isinstance(git_credentials, Mapping):
        return None
    origin = _normalize_origin(url)
    if origin is None:
        return None
    creds_map = {}
    for raw_origin, pair in git_credentials.items():
        norm = _normalize_origin(raw_origin)
        if norm is not None:
            creds_map[norm] = pair
    pair = creds_map.get(origin)
    if pair is None:
        return None
    username, token = pair
    current = token() if callable(token) else token
    if not isinstance(current, str) or not current:
        return None
    auth = base64.b64encode(f"{username}:{current}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"http.{origin}/.extraheader",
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
    git_credentials=None,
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
            [
                "git",
                "-c",
                "core.hooksPath=" + os.devnull,
                "-c",
                "protocol.file.allow=never",
                "-c",
                "http.followRedirects=false",
                *args,
            ],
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
                extra_env=_credentials_for_url(dst_url, git_credentials),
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
                extra_env=_credentials_for_url(src_url, git_credentials),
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


def _candidate_key(candidate):
    return (
        candidate.source_stub["type"],
        group_origin_key(candidate.source_stub["base_url"]),
        candidate.owner.lower(),
        candidate.name.lower(),
    )


def _has_token(token):
    return callable(token) or (isinstance(token, str) and bool(token))


def _fetch_live_metadata(source_client, candidates, use_graphql, github_metadata_token, stream):
    metadata = {}
    github_candidates = [c for c in candidates if c.source_stub["type"] == "github"]
    forgejo_candidates = [c for c in candidates if c.source_stub["type"] == "forgejo"]

    if github_candidates:
        if not _has_token(github_metadata_token):
            print(
                "source recreate recovery skipped for github sources: no GitHub token available",
                file=stream,
                flush=True,
            )
        else:
            github_src = source_client({"type": "github", "base_url": "https://github.com"})
            gh_origin = group_origin_key("https://github.com")
            if use_graphql:
                repos = [(c.owner, c.name) for c in github_candidates]
                try:
                    gh_meta = GraphQLClient(github_src).fetch_repositories_metadata(repos, allow_not_found=True)
                    for (owner_l, name_l), value in gh_meta.items():
                        metadata[("github", gh_origin, owner_l, name_l)] = value
                except Exception as exc:
                    if isinstance(exc, HTTPError):
                        exc.close()
            else:
                for c in github_candidates:
                    key = _candidate_key(c)
                    if key in metadata:
                        continue
                    target = f"{GITHUB}/repos/{quote(c.owner, safe='')}/{quote(c.name, safe='')}"
                    try:
                        metadata[key] = github_src.request("GET", target)
                    except Exception as exc:
                        if isinstance(exc, HTTPError):
                            exc.close()
                        metadata[key] = None

    for c in forgejo_candidates:
        key = _candidate_key(c)
        if key in metadata:
            continue
        client = source_client(c.source_stub)
        target = f"{source_api_base(c.source_stub)}/repos/{quote(c.owner, safe='')}/{quote(c.name, safe='')}"
        try:
            metadata[key] = client.request("GET", target)
        except Exception as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            metadata[key] = None

    return metadata


def _lookup_archived_by_id(destination_adapter, dest_name, old_dest_id, marker):
    repo = destination_adapter.get_repository_by_id(old_dest_id)
    if not isinstance(repo, dict) or repo.get("id") != old_dest_id:
        return None
    repo_name = repo.get("name")
    full_name = repo.get("full_name")
    if (
        not isinstance(repo_name, str)
        or not isinstance(full_name, str)
        or full_name.lower() != f"{destination_adapter.owner}/{repo_name}".lower()
        or not _archive_name_matches(dest_name, repo_name)
    ):
        return None
    destination_adapter.check_marker(repo, marker)
    return repo


def recover_recreated_sources(
    config_bytes,
    store,
    source_client,
    destination_adapter,
    git_credentials,
    *,
    github_metadata_token=None,
    profile=None,
    use_graphql=True,
    selected_urls=None,
    archive_timestamp=None,
    stream=None,
):
    """Archive and re-pin explicit GitHub and Forgejo entries deleted and recreated with shared lineage."""
    if stream is None:
        stream = sys.stderr
    from repo_mirror.authentications import select_destination
    raw_config = json.loads(config_bytes, object_pairs_hook=unique_pairs)
    destination_adapter.validate_config(raw_config)
    profile = select_destination(raw_config, profile)
    allow_forgejo_port = bool(destination_adapter.allow_forgejo_port)

    selected_set = None
    if isinstance(selected_urls, str):
        if selected_urls.strip():
            selected_set = {part.strip().lower() for part in selected_urls.split(",") if part.strip()}
    elif selected_urls is not None:
        selected_set = {str(part).strip().lower() for part in selected_urls if str(part).strip()}

    candidates = []
    for raw_index, raw_entry in enumerate(raw_config["repositories"]):
        if "discovered_by" in raw_entry:
            continue
        if profile not in raw_entry["mirrors"]:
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
            allow_forgejo_port=allow_forgejo_port,
        )
        source_stub = {"type": kind, "base_url": base, "owner": src_owner}
        if kind not in ("github", "forgejo"):
            continue
        if kind == "github" and source_api_base(source_stub) != GITHUB:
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

    live_map = _fetch_live_metadata(
        source_client,
        candidates,
        use_graphql,
        github_metadata_token,
        stream,
    )

    recreated_candidates = []
    for candidate in candidates:
        live_meta = live_map.get(_candidate_key(candidate))
        if not isinstance(live_meta, dict):
            continue
        new_id = live_meta.get("id")
        if type(new_id) is not int or new_id <= 0 or new_id == candidate.pinned_id:
            continue
        full_name = live_meta.get("full_name")
        if not isinstance(full_name, str) or full_name.lower() != f"{candidate.owner}/{candidate.name}".lower():
            continue
        try:
            validate_source_clone_url(
                candidate.source_stub,
                candidate.name,
                live_meta,
                allow_forgejo_port=allow_forgejo_port,
            )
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

    recovered = []
    conflicts = []

    for candidate, live_meta, new_id in recreated_candidates:
        src_owner = candidate.owner
        src_name = candidate.name
        pinned_id = candidate.pinned_id
        raw_index = candidate.raw_index
        raw_entry = candidate.raw_entry
        source_stub = candidate.source_stub
        src_type = source_stub["type"]
        src_base = source_stub["base_url"]

        src_api = source_client(source_stub)
        status, deleted_reason = _confirm_source_deleted(source_stub, pinned_id, src_api)
        if status == "alive":
            continue
        if status != "deleted":
            conflicts.append(
                RecreateConflict(
                    src_owner,
                    src_name,
                    pinned_id,
                    deleted_reason or "could not confirm upstream repository deletion",
                    source_type=src_type,
                    base_url=src_base,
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
                    source_type=src_type,
                    base_url=src_base,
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
                    source_type=src_type,
                    base_url=src_base,
                )
            )
            continue

        try:
            dest_name = destination_adapter.default_destination_name(source_stub, mirror_cfg, src_name)
        except Exception:
            conflicts.append(
                RecreateConflict(
                    src_owner,
                    src_name,
                    pinned_id,
                    "recreated source destination identity mismatch",
                    source_type=src_type,
                    base_url=src_base,
                )
            )
            continue
        marker = destination_adapter.marker_for_source(source_stub, src_name)

        try:
            existing = destination_adapter.get_repository(dest_name)
        except Exception:
            conflicts.append(
                RecreateConflict(
                    src_owner,
                    src_name,
                    pinned_id,
                    "recreated source destination identity mismatch",
                    source_type=src_type,
                    base_url=src_base,
                )
            )
            continue

        if existing is not None:
            if (
                not isinstance(existing, dict)
                or type(existing.get("id")) is not int
                or existing["id"] != old_dest_id
                or str(existing.get("full_name", "")).lower() != f"{destination_adapter.owner}/{dest_name}".lower()
            ):
                conflicts.append(
                    RecreateConflict(
                        src_owner,
                        src_name,
                        pinned_id,
                        "recreated source destination identity mismatch",
                        source_type=src_type,
                        base_url=src_base,
                    )
                )
                continue
            try:
                destination_adapter.check_marker(existing, marker)
            except Exception:
                conflicts.append(
                    RecreateConflict(
                        src_owner,
                        src_name,
                        pinned_id,
                        "destination collision: repository has no matching source marker",
                        source_type=src_type,
                        base_url=src_base,
                    )
                )
                continue
            lineage_repo_name = dest_name
            lineage_dest_default = existing.get("default_branch")
            needs_rename = True
            previous_archive = None
        else:
            try:
                archived_repo = _lookup_archived_by_id(destination_adapter, dest_name, old_dest_id, marker)
            except Exception:
                archived_repo = None
            if archived_repo is None:
                conflicts.append(
                    RecreateConflict(
                        src_owner,
                        src_name,
                        pinned_id,
                        "recreated source destination missing; manual re-pin required",
                        source_type=src_type,
                        base_url=src_base,
                    )
                )
                continue
            lineage_repo_name = archived_repo["name"]
            lineage_dest_default = archived_repo.get("default_branch")
            needs_rename = False
            previous_archive = archived_repo["name"]

        dst_git_url = destination_adapter.git_url(lineage_repo_name)
        src_git_url = f"{src_base.rstrip('/')}/{src_owner}/{src_name}.git"
        try:
            lineage = check_commit_lineage(
                dst_git_url,
                lineage_dest_default,
                src_git_url,
                live_meta.get("default_branch"),
                git_credentials,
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
                    source_type=src_type,
                    base_url=src_base,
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
                    source_type=src_type,
                    base_url=src_base,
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
                    source_type=src_type,
                    base_url=src_base,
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
                            source_type=src_type,
                            base_url=src_base,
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
                        source_type=src_type,
                        base_url=src_base,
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
                        source_type=src_type,
                        base_url=src_base,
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
            destination_adapter.validate_config(doc)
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
                    source_type=src_type,
                    base_url=src_base,
                )
            )
            continue

        config_bytes = after
        print(
            f"source recreated source_id={pinned_id} new_id={new_id} archive={safe_label(archived_name)}",
            file=stream,
            flush=True,
        )
        recovered.append(
            RecoveredSource(
                src_owner,
                src_name,
                pinned_id,
                new_id,
                archived_name,
                source_type=src_type,
                base_url=src_base,
            )
        )

    return RecreateRecoveryResult(config_bytes, tuple(recovered), tuple(conflicts))

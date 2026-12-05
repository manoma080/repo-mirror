"""Run a Forgejo mirror batch under one lock, refreshing GitHub App tokens per source."""
import argparse
import copy
import fcntl
import json
import math
import os
import re
import signal
import time
import stat
import subprocess
import sys
import tempfile
from collections import deque
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from repo_mirror import forgejo_migration
from repo_mirror.config_json import LEGACY_CONFIG_ERROR, is_legacy_config, unique_pairs
from repo_mirror.config_named import GRAPHQL_CONFIG_KEY
from repo_mirror.forgejo_progress import ProgressReader
from repo_mirror.forgejo_sync import (HELPER_PATH_REQUIRED, INACTIVE_FIELDS, INACTIVE_PREFIX,
                                      INSTALLATION_ID_REQUIRED, RELOCATION_FIELDS, RELOCATION_PREFIX,
                                      SAFE_REASONS, SOURCE_APP_OWNER_REQUIRED, parse_asset_max_bytes,
                                      parse_manifest, resolve_source_app_owner)
from repo_mirror.host_limits import CONFIG_KEY, HostAdmission, HostLimits, source_host, take_admissible
from repo_mirror.wipe_detection import CONFIG_KEY as WIPE_DETECTION_KEY
from repo_mirror.logging_utils import error_detail, safe_label
from repo_mirror.migrations_store import FileMigrations, MigrationsStore

SOURCE = re.compile(r'https://github\.com/[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]{1,100}')


def _filter_retained_group_entries(entries, groups):
    """Strip retained gitlab-<24hex> pins when no groups rule authorizes them."""
    if groups:
        return entries
    # The generated namespace remains reserved even if its group was
    # removed entirely; retained pins alone do not authorize a sync.
    return [
        entry
        for entry in entries
        if not (
            entry.get('source_type') == 'gitlab'
            and not entry.get('discovered_by')
            and re.fullmatch(r'gitlab-[0-9a-f]{24}', entry.get('destination_name', ''))
        )
    ]


class _ActiveRepository:
    """State of one running helper, including the block it has yet to print."""

    __slots__ = ('index', 'diagnostics', 'deadline', 'kill_deadline', 'host', 'progress', 'launch', 'label')

    def __init__(self, index, diagnostics, deadline, host, progress, launch, label):
        self.index = index
        self.diagnostics = diagnostics
        self.deadline = deadline
        self.kill_deadline = None
        self.host = host
        self.progress = progress
        self.launch = launch
        self.label = label


MIGRATION_REASONS = frozenset({
    'invalid relocation report',
    'source relocation is not verified',
    'source pin mismatch',
    'destination missing',
    'destination identity mismatch',
    'destination collision',
    'destination rename failed',
    'configuration changed by another writer',
    'configuration publication failed',
    'configuration publication is not configured',
    'migration record missing',
    'migration state inconsistent',
})


def validate_sources(sources, *, selected_destination=None):
    parse_manifest(sources, selected_destination=selected_destination)


def parse_relocation(raw):
    """Accept only the exact relocation record the worker protocol defines."""
    try:
        value = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (not isinstance(value, dict) or set(value) != RELOCATION_FIELDS
            or any(not isinstance(value[key], str) or not value[key] for key in ('url', 'canonical'))
            or any(type(value[key]) is not int or value[key] <= 0 for key in ('source_id', 'destination_id'))):
        return None
    return value


def parse_inactive(raw):
    """Accept only the exact inactive-source record the worker protocol defines."""
    try:
        value = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (not isinstance(value, dict) or set(value) != INACTIVE_FIELDS
            or not isinstance(value['url'], str) or not value['url']
            or not isinstance(value['since'], str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value['since'])
            or type(value['idle_days']) is not int or value['idle_days'] < 0):
        return None
    return value


def inactive_message(record, source_urls):
    """Return the batch log line for a validated inactive record, or None."""
    if record is None or record['url'] not in source_urls:
        return None
    return f'INACTIVE since {record["since"]} ({record["idle_days"]} days)'


def refusal(exc):
    """Report only allowlisted migration failure text."""
    message = str(exc)
    return message if isinstance(exc, forgejo_migration.MigrationRefused) and message in MIGRATION_REASONS else 'unexpected migration failure'


def prepare_manual(args, secret, manifest_bytes, inputs):
    from repo_mirror.forgejo_dispatch_runtime import prepare
    return prepare(args, secret, manifest_bytes, inputs)


class _GitLabDiscoveryClient:
    """Origin-bound GitLab client supporting bounded pagination for onboarding."""

    def __init__(self, origin, token=None):
        from repo_mirror.gitlab_source_adapter import GitLabSourceAdapter
        self._adapter = GitLabSourceAdapter(origin, 'placeholder/project', 1, token=token)

    def request(self, method, url):
        if method != 'GET':
            raise ValueError('read-only GitLab API')
        return self._adapter._get(url)[0]

    def pages(self, url):
        result = []
        page = 1
        separator = '&' if '?' in url else '?'
        while page <= 10000:
            data, headers = self._adapter._get(f'{url}{separator}per_page=100&page={page}')
            if not isinstance(data, list):
                raise ValueError('pagination response is not an array')
            result.extend(data)
            following = headers.get('X-Next-Page', '')
            if not following:
                if len(data) < 100:
                    return result
                page += 1
                continue
            if not following.isascii() or not following.isdigit() or int(following) <= page:
                raise ValueError('invalid pagination')
            page = int(following)
        raise ValueError('pagination exceeded safety limit')


def resolve_installation_id(explicit=None):
    """Resolve and validate the GitHub App installation id for helper runs."""
    installation = explicit if explicit is not None else os.environ.get('MIRROR_APP_INSTALLATION')
    if installation is None or installation == '':
        raise ValueError(INSTALLATION_ID_REQUIRED)
    if not isinstance(installation, str) or not re.fullmatch(r'[0-9]+', installation):
        raise ValueError('invalid installation or port')
    return installation


def _resolve_github_source_token(args):
    from repo_mirror.forgejo_sync import read_secure_file
    from repo_mirror.github_api import AppTokenProvider

    if getattr(args, 'app_id', None) and getattr(args, 'private_key_file', None):
        private_key = read_secure_file(args.private_key_file)[0]
        app_owner = resolve_source_app_owner(getattr(args, 'source_app_owner', None))
        return AppTokenProvider(args.app_id, private_key, app_owner, role='source')
    token = os.environ.get('GITHUB_TOKEN') or None
    if token and ('\n' in token or '\r' in token):
        raise ValueError('invalid GITHUB_TOKEN')
    return token


def _forgejo_git_credentials(destination_api, github_token=None):
    creds = {
        destination_api.base_url.rstrip('/'): ('oauth2', destination_api.token),
    }
    if github_token is not None:
        creds['https://github.com'] = ('x-access-token', github_token)
    return creds


def _build_auto_discovery_source_client(args):
    from repo_mirror.forgejo_sync import read_owner_secret
    from repo_mirror.github_api import SourceAPI

    clients = {}

    def source_client(rule):
        kind = rule['type']
        origin = rule['base_url'].rstrip('/')
        key = (kind, origin.lower())
        if key in clients:
            return clients[key]
        if kind == 'github':
            token = _resolve_github_source_token(args)
            client = SourceAPI(token)
            client.restrict_origin('https://api.github.com')
        elif kind == 'gitlab':
            gitlab_token = (
                read_owner_secret(args.gitlab_token_file, 'GitLab token')
                if args.gitlab_token_file and origin.lower() == 'https://gitlab.com'
                else None
            )
            client = _GitLabDiscoveryClient(origin, token=gitlab_token)
        else:
            client = SourceAPI(None)
            client.restrict_origin(origin)
        clients[key] = client
        return client

    return source_client


def _bind_migration_destination(transaction, selected_destination, manifest=None):
    if transaction is not None:
        transaction.selected_destination = selected_destination
        if hasattr(transaction, 'policy'):
            transaction.policy.selected_destination = selected_destination
        if isinstance(manifest, dict):
            from repo_mirror.authentications import resolve_destination_credentials, select_destination
            dest_name = select_destination(manifest, selected_destination)
            dest_creds = resolve_destination_credentials(manifest, dest_name)
            if dest_creds is not None:
                if dest_creds.get('type') != 'forgejo-token' or not dest_creds.get('token'):
                    raise ValueError('invalid authentication configuration')
                dest_api = getattr(getattr(transaction, 'destination', None), 'api', None)
                if dest_api is None:
                    raise ValueError('destination authentication could not be resolved')
                dest_api.token = lambda _t=dest_creds['token']: _t
        elif selected_destination is not None:
            raise ValueError('destination authentication could not be resolved')
    return transaction


def main(argv=None):
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['run'])
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--token-file', required=True)
    parser.add_argument('--timestamp-secret-file', required=True)
    parser.add_argument('--journal-dir', required=True)
    parser.add_argument('--owner', required=True)
    parser.add_argument('--organization', action='store_true')
    parser.add_argument('--port', type=int, default=3000)
    parser.add_argument('--asset-max-bytes', help='operator-selected per-asset byte limit for this Forgejo destination')
    parser.add_argument('--gitlab-token-file', help='optional owner-only gitlab.com read token file')
    parser.add_argument('--jobs', type=int, default=4, help='maximum concurrent syncs (default: 4)')
    parser.add_argument('--repository-timeout', type=float, default=3600, metavar='SECONDS',
                        help='maximum runtime per repository in seconds (default: 3600)')
    parser.add_argument('--lock', required=True)
    parser.add_argument('--helper', help='path to the GitHub App helper script')
    parser.add_argument('--helper-python', default=sys.executable)
    parser.add_argument('--sync-python', default=sys.executable)
    parser.add_argument('--installation')
    parser.add_argument('--app-id')
    parser.add_argument('--private-key-file')
    parser.add_argument('--source-app-owner')
    parser.add_argument('--config-repo', metavar='OWNER/NAME',
                        help='GitHub repository holding the authoritative config-forgejo.json')
    parser.add_argument('--config-account-type', default='personal', choices=['personal', 'organization'])
    parser.add_argument('--forgejo-config-repo', metavar='OWNER/NAME')
    parser.add_argument('--forgejo-config-id', type=int)
    parser.add_argument('--destination', default=None, help='selected destination profile name')
    args = parser.parse_args(argv)
    try:
        if (bool(args.forgejo_config_repo) != (args.forgejo_config_id is not None)
                or (args.forgejo_config_repo and (args.config_repo or args.forgejo_config_id <= 0
                    or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*', args.forgejo_config_repo)))):
            raise ValueError('invalid local configuration authority')
        has_authority = args.config_repo or args.forgejo_config_repo
        raw_dispatch = os.environ.pop('FORGEJO_MANUAL_INPUTS', None)
        inputs = None if raw_dispatch is None else json.loads(raw_dispatch, object_pairs_hook=unique_pairs)
        if raw_dispatch is not None and not isinstance(inputs, dict):
            raise ValueError('invalid manual dispatch')
        manual_destination = None
        if isinstance(inputs, dict) and 'destination' in inputs and inputs['destination'] is not None:
            if not isinstance(inputs['destination'], str):
                raise ValueError('invalid manual dispatch')
            manual_destination = inputs['destination'] or None
        from repo_mirror.authentications import resolve_selected_destination
        selected_destination = resolve_selected_destination(
            args.destination,
            os.environ.get('MIRROR_DESTINATION'),
            manual_destination,
        )
        if args.asset_max_bytes is not None:
            parse_asset_max_bytes(args.asset_max_bytes)
        manifest_bytes = Path(args.manifest).read_bytes()
        sources = json.loads(manifest_bytes.decode('utf-8'), object_pairs_hook=unique_pairs)
        if is_legacy_config(sources):
            print(LEGACY_CONFIG_ERROR, file=sys.stderr)
            return 2
        groups = sources.get('groups') if isinstance(sources, dict) else None
        auto_discoveries = sources.get('auto_discoveries') if isinstance(sources, dict) else None
        if groups is not None:
            from repo_mirror.gitlab_onboarding_forgejo import translate_groups, validate_groups
            validate_groups(groups)
            if set(sources) - {CONFIG_KEY, 'auto_discoveries', GRAPHQL_CONFIG_KEY,
                               WIPE_DETECTION_KEY, 'authentications', 'default_destination'} != {'destinations', 'repositories', 'groups'} or not has_authority or args.asset_max_bytes is None:
                raise ValueError('group onboarding requires authoritative config and asset limit')
            validate_sources(sources, selected_destination=selected_destination)
            worker_manifest = {k: v for k, v in sources.items() if k != 'groups'}
        else:
            worker_manifest = sources
            validate_sources(sources, selected_destination=selected_destination)
        normalized_auto = []
        if auto_discoveries:
            if not has_authority:
                raise ValueError('auto-discovery onboarding requires authoritative management configuration')
            from repo_mirror.config_named import _normalize_auto_discoveries
            normalized_auto = _normalize_auto_discoveries(auto_discoveries)
            if args.asset_max_bytes is None and any(
                    rule['type'] == 'gitlab' for rule in normalized_auto):
                raise ValueError('Forgejo asset byte limit must be configured')
        selected_dest_name = None
        if isinstance(sources, dict):
            from repo_mirror.authentications import select_destination
            selected_dest_name = select_destination(sources, selected_destination)
            settings = sources['destinations'][selected_dest_name]
            if 'type' in settings:
                from repo_mirror.destination_profile import validate_runtime
                validate_runtime(
                    settings,
                    'forgejo',
                    f'http://127.0.0.1:{args.port}',
                    args.owner,
                    authentications=sources.get('authentications'),
                    has_authentications=('authentications' in sources),
                )
                if args.organization:
                    raise ValueError('destination account type mismatch')
            if 'account_type' in settings and (settings['account_type'] == 'organization') != args.organization:
                raise ValueError('destination account type mismatch')
            from repo_mirror.authentications import resolve_destination_credentials
            resolve_destination_credentials(sources, selected_dest_name)
        entries = parse_manifest(worker_manifest, selected_destination=selected_destination) if not groups or worker_manifest.get('repositories') else []
        if isinstance(worker_manifest, dict):
            entries = _filter_retained_group_entries(entries, groups)
        if args.asset_max_bytes is None and any(
                e.get('source_type') == 'gitlab' or e['url'].startswith('https://gitlab.com/') for e in entries):
            raise ValueError('Forgejo asset byte limit must be configured')
        if not 1 <= args.port <= 65535 or not 1 <= args.jobs <= 64:
            raise ValueError('invalid installation or port')
        if not math.isfinite(args.repository_timeout) or args.repository_timeout <= 0:
            raise ValueError('invalid repository timeout')
        if bool(args.app_id) != bool(args.private_key_file):
            raise ValueError('incomplete app credentials')
        if args.source_app_owner is not None or args.app_id:
            resolve_source_app_owner(args.source_app_owner)
        needs_github_helper = not args.app_id and (
            any(SOURCE.fullmatch(e['url']) for e in entries)
            or any(rule['type'] == 'github' for rule in normalized_auto)
        )
        installation = None
        if args.installation is not None or needs_github_helper:
            installation = resolve_installation_id(args.installation)
        if needs_github_helper and not args.helper:
            raise ValueError(HELPER_PATH_REQUIRED)
        if args.config_repo and not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', args.config_repo):
            raise ValueError('invalid configuration repository')
        secret_fd = os.open(args.timestamp_secret_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        try:
            secret_info = os.fstat(secret_fd)
            if not stat.S_ISREG(secret_info.st_mode) or secret_info.st_uid != os.getuid() or secret_info.st_mode & 0o077:
                raise ValueError('invalid recovery secret file')
            # Sync strips surrounding whitespace before using the UTF-8 secret.
            # Count the actual value, not a trailing newline from provisioning.
            raw_secret = os.read(secret_fd, 4096)
            if len(raw_secret.strip()) < 32:
                raise ValueError('recovery secret too short')
            try:
                secret = raw_secret.strip().decode('utf-8')
            except UnicodeDecodeError:
                raise ValueError('invalid recovery secret file') from None
            if '\x00' in secret:
                raise ValueError('invalid recovery secret file')
            for other in (args.manifest, args.token_file, args.private_key_file):
                if other and os.path.exists(other):
                    info = os.stat(other)
                    if (info.st_dev, info.st_ino) == (secret_info.st_dev, secret_info.st_ino):
                        raise ValueError('recovery secret must be separate')
        finally:
            os.close(secret_fd)
        journal_info = os.stat(args.journal_dir, follow_symlinks=False)
        if not stat.S_ISDIR(journal_info.st_mode) or journal_info.st_uid != os.getuid() or journal_info.st_mode & 0o077:
            raise ValueError('invalid journal directory')
        fd = os.open(args.lock, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'r+') as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError('lock must be an owner-only regular file')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print('Batch skipped: lock held', file=sys.stderr)
                return 75
            with tempfile.TemporaryDirectory(prefix='forgejo-schedule-') as directory, ExitStack() as state:
                snapshot = Path(directory) / 'sources.json'
                # Preserve the validated bytes: remote configuration CAS compares
                # against the original Git blob, not reserialized JSON.
                snapshot.write_bytes(manifest_bytes)
                try:
                    transaction = None
                    if args.forgejo_config_repo:
                        from repo_mirror.forgejo_control_config import ForgejoFile
                        from repo_mirror.forgejo_failure_remote import session
                        transaction = _bind_migration_destination(
                            forgejo_migration.build_migration(args, secret),
                            selected_destination,
                            sources,
                        )
                        if transaction.cas.read() != manifest_bytes:
                            raise ValueError('configuration changed since fetch')
                        recorded = transaction.store.pending()
                        owner, repo = args.forgejo_config_repo.split('/')
                        failures_remote = ForgejoFile(transaction.cas.api, owner, repo, 'failures.json',
                                                      expected_id=args.forgejo_config_id)
                        state.enter_context(session(args.journal_dir, failures_remote))
                    else:
                        recorded = MigrationsStore(FileMigrations(os.path.join(args.journal_dir, 'migrations.json')),
                                                   secret).pending()
                except (OSError, ValueError, TypeError) as exc:
                    detail = error_detail(exc)
                    print(f'Batch configuration or lock error: {detail}' if detail else 'Batch configuration or lock error', file=sys.stderr)
                    return 2
                if groups:
                    translate_groups(sources, stream=sys.stdout)
                selected = None
                transient = False
                isolated = set()
                if inputs is not None:
                    if recorded:
                        print('Manual dispatch refused: pending migration; let the scheduled runner reconcile it first', flush=True)
                        return 1
                    try:
                        replacement, runtime, selected = prepare_manual(args, secret, manifest_bytes, inputs)
                    except (OSError, ValueError, TypeError, RuntimeError) as exc:
                        from repo_mirror.forgejo_dispatch_runtime import dispatch_failure
                        print(f'Manual dispatch refused: {dispatch_failure(exc)}', flush=True)
                        return 2
                    if selected == []:
                        print('No mirroring requested', flush=True)
                        return 0
                    if replacement is not None:
                        manifest_bytes = replacement
                    if selected is not None:
                        from repo_mirror.authentications import select_destination
                        authoritative = json.loads(manifest_bytes, object_pairs_hook=unique_pairs)
                        transient = runtime != authoritative
                        profile = select_destination(runtime, selected_destination)
                        saved_routes = {(r['source']['url'], r['mirrors'][profile].get('name', r['source']['url'].rsplit('/', 1)[-1]))
                                        for r in authoritative['repositories'] if profile in r['mirrors']}
                        isolated = {r['source']['url'] for r in runtime['repositories']
                                    if profile in r['mirrors'] and (r['source']['url'], r['mirrors'][profile].get('name', r['source']['url'].rsplit('/', 1)[-1])) not in saved_routes}
                        worker_manifest = {k: v for k, v in runtime.items() if k != 'groups'}
                        entries = [e for e in parse_manifest(worker_manifest, selected_destination=selected_destination) if e['url'] in selected]
                        if len(entries) != len(selected):
                            raise ValueError('manual selection changed')
                        snapshot.write_text(json.dumps(worker_manifest), encoding='utf-8')
                migration = None
                if transaction is not None:
                    migration = transaction
                elif has_authority:
                    # Build lazily: an ordinary batch must not require the
                    # configuration-publication credentials.
                    migration = forgejo_migration.DeferredMigration(
                        lambda: _bind_migration_destination(
                            forgejo_migration.build_migration(args, secret),
                            selected_destination,
                            sources,
                        )
                    )
                resumed: list = []
                published = None
                if recorded:
                    if migration is None:
                        print('Migration: FAILED: configuration publication is not configured', flush=True)
                        return 1
                    try:
                        resumed, published = migration.resume()
                    except (forgejo_migration.MigrationRefused, OSError, ValueError) as exc:
                        print(f'Migration: FAILED: {refusal(exc)}', flush=True)
                        return 1
                    except Exception:
                        print('Migration: FAILED: unexpected migration failure', flush=True)
                        return 1
                recreate_result = None
                if has_authority and not recorded:
                    from repo_mirror.adhoc import parse_repo_url
                    from repo_mirror.auto_discoveries_onboarding import (
                        CASConfigStore,
                        ForgejoDestinationOnboardingAdapter,
                    )
                    from repo_mirror.forgejo_git import LocalForgejoAPI
                    from repo_mirror.gitlab_onboarding_forgejo import group_origin_key
                    from repo_mirror.source_recreate_recovery import recover_recreated_sources

                    def _recovery_store():
                        nonlocal transaction
                        if transaction is None:
                            transaction = _bind_migration_destination(
                                forgejo_migration.build_migration(args, secret),
                                selected_destination,
                                sources,
                            )
                        if transaction is None:
                            return None
                        return CASConfigStore(transaction.cas)

                    destination_api = getattr(getattr(transaction, 'destination', None), 'api', None)
                    if destination_api is None:
                        destination_api = LocalForgejoAPI(f'http://127.0.0.1:{args.port}', args.token_file)
                    if isinstance(sources, dict) and selected_dest_name is not None:
                        from repo_mirror.authentications import resolve_destination_credentials
                        dest_creds = resolve_destination_credentials(sources, selected_dest_name)
                        if dest_creds is not None:
                            destination_api = LocalForgejoAPI(f'http://127.0.0.1:{args.port}', args.token_file)
                            destination_api.token = lambda _t=dest_creds['token']: _t
                    try:
                        github_token = _resolve_github_source_token(args)
                        recreate_result = recover_recreated_sources(
                            manifest_bytes,
                            _recovery_store,
                            _build_auto_discovery_source_client(args),
                            ForgejoDestinationOnboardingAdapter(
                                destination_api,
                                args.owner,
                                organization=args.organization,
                            ),
                            _forgejo_git_credentials(destination_api, github_token),
                            github_metadata_token=github_token,
                            profile=selected_dest_name,
                            use_graphql=sources.get(GRAPHQL_CONFIG_KEY, True) if isinstance(sources, dict) else True,
                            selected_urls=selected,
                            stream=sys.stdout,
                        )
                        if recreate_result.config_bytes != manifest_bytes:
                            next_manifest_bytes = recreate_result.config_bytes
                            updated_auth = json.loads(
                                next_manifest_bytes.decode('utf-8'),
                                object_pairs_hook=unique_pairs,
                            )
                            if selected is not None and transient:
                                from repo_mirror.authentications import select_destination
                                profile = select_destination(worker_manifest, selected_destination)
                                next_worker_manifest = copy.deepcopy(worker_manifest)
                                recovered_by_key = {
                                    (
                                        r.source_type,
                                        group_origin_key(r.base_url),
                                        r.owner.lower(),
                                        r.name.lower(),
                                        r.old_id,
                                    ): r
                                    for r in recreate_result.recovered
                                }
                                for repo_entry in next_worker_manifest['repositories']:
                                    src_cfg = repo_entry['source']
                                    rk, rb, ro, rn = parse_repo_url(
                                        src_cfg['url'],
                                        source_type=src_cfg.get('type'),
                                        allow_forgejo_port=True,
                                    )
                                    rec = recovered_by_key.get(
                                        (rk, group_origin_key(rb), ro.lower(), rn.lower(), src_cfg.get('id'))
                                    )
                                    if rec is not None:
                                        src_cfg['id'] = rec.new_id
                                        if src_cfg['url'] not in isolated:
                                            for auth_entry in updated_auth['repositories']:
                                                if (
                                                    auth_entry['source']['url'] == src_cfg['url']
                                                    and auth_entry['source'].get('id') == rec.new_id
                                                    and profile in auth_entry['mirrors']
                                                    and profile in repo_entry['mirrors']
                                                ):
                                                    repo_entry['mirrors'][profile]['id'] = auth_entry['mirrors'][profile]['id']
                                                    break
                                next_entries = _filter_retained_group_entries(
                                    [e for e in parse_manifest(next_worker_manifest, selected_destination=selected_destination) if e['url'] in selected],
                                    groups,
                                )
                                snapshot.write_text(json.dumps(next_worker_manifest), encoding='utf-8')
                            else:
                                next_worker_manifest = {k: v for k, v in updated_auth.items() if k != 'groups'}
                                all_entries = _filter_retained_group_entries(
                                    parse_manifest(next_worker_manifest, selected_destination=selected_destination) if next_worker_manifest['repositories'] else [],
                                    groups,
                                )
                                next_entries = (
                                    [e for e in all_entries if e['url'] in selected]
                                    if selected is not None
                                    else all_entries
                                )
                                if 'groups' in updated_auth:
                                    snapshot.write_text(json.dumps(next_worker_manifest), encoding='utf-8')
                                else:
                                    snapshot.write_bytes(next_manifest_bytes)
                            manifest_bytes = next_manifest_bytes
                            worker_manifest = next_worker_manifest
                            entries = next_entries
                    except Exception as exc:
                        recreate_result = None
                        print(
                            f'source recreate recovery skipped: {error_detail(exc)}',
                            file=sys.stdout,
                            flush=True,
                        )
                recreate_conflicts = {}
                if recreate_result is not None and recreate_result.conflicts:
                    from repo_mirror.adhoc import parse_repo_url
                    from repo_mirror.source_recreate_recovery import (
                        recreate_conflict_key,
                        recreate_conflict_map,
                    )

                    recreate_conflicts = recreate_conflict_map(recreate_result.conflicts)
                onboarding_result = None
                if (groups or auto_discoveries) and selected is None:
                    if recorded:
                        label = 'Auto-discovery onboarding' if auto_discoveries else 'Group onboarding'
                        print(f'{label}: FAILED: pending migration requires reconciliation', flush=True)
                        return 1
                    try:
                        from repo_mirror.adhoc import parse_repo_url
                        from repo_mirror.auto_discoveries_onboarding import (
                            PartialOnboarding,
                            conflict_identity_keys,
                            onboard_auto_discoveries_forgejo,
                        )
                        from repo_mirror.forgejo_git import LocalForgejoAPI
                        from repo_mirror.gitlab_onboarding_forgejo import group_origin_key
                        if transaction is None:
                            transaction = _bind_migration_destination(
                                forgejo_migration.build_migration(args, secret),
                                selected_destination,
                                sources,
                            )
                        if transaction is None:
                            raise ValueError('auto-discovery onboarding requires authoritative management configuration')
                        from repo_mirror.authentications import resolve_destination_credentials, select_destination
                        destination_api = getattr(getattr(transaction, 'destination', None), 'api', None)
                        if destination_api is None:
                            destination_api = LocalForgejoAPI(f'http://127.0.0.1:{args.port}', args.token_file)
                        if isinstance(sources, dict) and selected_dest_name is not None:
                            dest_creds = resolve_destination_credentials(sources, selected_dest_name)
                            if dest_creds is not None:
                                destination_api = LocalForgejoAPI(f'http://127.0.0.1:{args.port}', args.token_file)
                                destination_api.token = lambda _t=dest_creds['token']: _t
                        source_client = _build_auto_discovery_source_client(args)
                        onboarding_result = onboard_auto_discoveries_forgejo(
                            manifest_bytes,
                            transaction.cas,
                            source_client,
                            destination_api,
                            owner=args.owner,
                            organization=args.organization,
                            stream=sys.stdout,
                            emit_group_warnings=False,
                            selected_destination=selected_destination,
                        )
                        manifest_bytes = onboarding_result.config_bytes
                        expanded = json.loads(manifest_bytes.decode('utf-8'), object_pairs_hook=unique_pairs)
                        worker_manifest = {k: v for k, v in expanded.items() if k != 'groups'}
                        profile = select_destination(expanded, selected_destination)
                        active_bindings = onboarding_result.active_group_bindings
                        conflicted = conflict_identity_keys(onboarding_result.conflicts)
                        from repo_mirror.source_recreate_recovery import recreate_conflict_key
                        def scheduled_auto(repo):
                            if profile not in repo['mirrors']:
                                return False
                            source = repo['source']
                            if conflicted:
                                kind, base, repo_owner, repo_name = parse_repo_url(
                                    source['url'],
                                    source_type=source.get('type'),
                                    allow_forgejo_port=True,
                                )
                                keep_recreate_conflict = (
                                    'discovered_by' not in repo
                                    and bool(recreate_conflicts)
                                    and (
                                        (kind == 'github' and base.lower() == 'https://github.com')
                                        or kind == 'forgejo'
                                    )
                                    and recreate_conflict_key(
                                        kind,
                                        base,
                                        repo_owner,
                                        repo_name,
                                        source.get('id'),
                                    )
                                    in recreate_conflicts
                                )
                                if not keep_recreate_conflict and (
                                    kind,
                                    group_origin_key(base),
                                    repo_owner.lower(),
                                    repo_name.lower(),
                                    source.get('id'),
                                ) in conflicted:
                                    return False
                            name = repo['mirrors'][profile].get('name', '')
                            if source.get('type') == 'gitlab' and re.fullmatch(r'gitlab-[0-9a-f]{24}', name):
                                return bool(repo.get('discovered_by')) or (source.get('url'), source.get('id'), name) in active_bindings
                            return True
                        worker_manifest['repositories'] = [r for r in worker_manifest['repositories'] if scheduled_auto(r)]
                        entries = parse_manifest(worker_manifest, selected_destination=selected_destination) if worker_manifest['repositories'] else []
                        if args.asset_max_bytes is None and any(
                                e.get('source_type') == 'gitlab' or e['url'].startswith('https://gitlab.com/') for e in entries):
                            raise ValueError('Forgejo asset byte limit must be configured')
                        if 'groups' in expanded:
                            snapshot.write_text(json.dumps(worker_manifest), encoding='utf-8')
                        else:
                            snapshot.write_bytes(manifest_bytes)
                    except PartialOnboarding as exc:
                        print('Auto-discovery onboarding: FAILED: ' + str(exc), flush=True)
                        return 1
                    except Exception:
                        print('Auto-discovery onboarding: FAILED: discovery or publication refused', flush=True)
                        return 1
                # A resumed intent already synced its repository; do not repeat
                # that sync against a configuration the transaction just changed.
                resumed_keys = {(entry['source']['origin'].lower(), entry['source']['id'])
                                for entry in resumed}
                document = manifest_bytes if published is None else published
                relocations = []
                failures = 0
                inactive = 0
                source_urls = {entry['url'] for entry in entries}
                host_limits = HostLimits.from_config(
                    sources.get(CONFIG_KEY) if isinstance(sources, dict) else None, default=args.jobs)
                matched_recreate_keys = set()
                unmatched_recreate_failures = 0
                queued_entries = []
                for index, entry in enumerate(entries, 1):
                    if recreate_conflicts and 'discovered_by' not in entry and 'source_id' in entry:
                        ek, eb, eo, en = parse_repo_url(
                            entry['url'],
                            source_type=entry.get('source_type'),
                            allow_forgejo_port=True,
                        )
                        ckey = recreate_conflict_key(ek, eb, eo, en, entry['source_id'])
                        if ckey in recreate_conflicts:
                            matched_recreate_keys.add(ckey)
                            failures += 1
                            print(f'Repository {index}: FAILED: {recreate_conflicts[ckey]}', flush=True)
                            continue
                    queued_entries.append((index, entry['url']))
                unmatched_index = len(entries)
                for ckey, conflict_reason in recreate_conflicts.items():
                    if ckey not in matched_recreate_keys:
                        unmatched_index += 1
                        failures += 1
                        unmatched_recreate_failures += 1
                        print(f'Repository {unmatched_index}: FAILED: {conflict_reason}', flush=True)
                queue = deque(queued_entries)
                admission = HostAdmission(host_limits)
                active = {}

                def flush_repository(repository):
                    """Print one helper's buffered progress as one contiguous block.

                    Every helper writes to its own stderr file. Printing each event as
                    it arrives interleaved concurrent repositories, so a repository's
                    lines were scattered across the batch log; the GitHub runner
                    already buffers per-thread output and prints it after the
                    repository finishes. Print the whole block on completion instead.
                    """
                    size = len(entries)
                    print(f'\n===== Repository {repository.index}/{size}: {repository.label} =====', flush=True)
                    print(f'repository {repository.index}/{size} started', flush=True)
                    for event in repository.progress.drain(repository.diagnostics, finished=True):
                        print(f'repository {repository.index}/{size} {event}', flush=True)

                interrupted = False
                def terminate(signum, frame):
                    nonlocal interrupted
                    interrupted = True
                previous_handlers = {sig: signal.signal(sig, terminate) for sig in (signal.SIGTERM, signal.SIGINT)}
                try:
                    while active or queue:
                        if interrupted:
                            raise KeyboardInterrupt
                        while len(active) < args.jobs and queue:
                            if interrupted:
                                raise KeyboardInterrupt
                            queued = take_admissible(queue, admission, lambda item: source_host(item[1]))
                            if queued is None:
                                break
                            index, source = queued
                            if isinstance(source, dict):
                                source = source['url']
                            entry_meta = entries[index - 1]
                            if (entry_meta.get('source_id') is not None
                                    and (entry_meta['url'].rsplit('/', 2)[0].lower(),
                                         entry_meta['source_id']) in resumed_keys):
                                print(f'Repository {index}: OK (migration resumed)', flush=True)
                                continue
                            command = [args.sync_python, '-m', 'repo_mirror.forgejo_sync', '--config', str(snapshot),
                                       '--token-file', args.token_file, '--owner', args.owner, '--port', str(args.port),
                                       '--timestamp-secret-file', args.timestamp_secret_file, '--journal-dir', args.journal_dir]
                            if args.asset_max_bytes is not None:
                                command += ['--asset-max-bytes', args.asset_max_bytes]
                            if args.gitlab_token_file is not None:
                                command += ['--gitlab-token-file', args.gitlab_token_file]
                            if SOURCE.fullmatch(source):
                                if args.app_id:
                                    command += ['--app-id', args.app_id, '--private-key-file', args.private_key_file]
                                    if args.source_app_owner is not None:
                                        command += ['--source-app-owner', args.source_app_owner]
                                else:
                                    if installation is None:
                                        installation = resolve_installation_id(args.installation)
                                    if not args.helper:
                                        raise ValueError(HELPER_PATH_REQUIRED)
                                    command += ['--use-github-token']
                                    command = [args.helper_python, args.helper, '--installation', installation, 'run', '--'] + command
                            if args.organization:
                                command.append('--organization')
                            if transient:
                                command.append('--no-dispatch-relocation')
                            if source in isolated:
                                command.append('--isolated-dispatch-journal')
                            if selected_dest_name is not None:
                                command += ['--destination', selected_dest_name]
                            command += ['--source', source]
                            diagnostics = tempfile.TemporaryFile()
                            host = source_host(source)
                            admission.acquire(host)
                            worker_env = None
                            if selected_dest_name is not None:
                                worker_env = {**os.environ, 'MIRROR_DESTINATION': selected_dest_name}
                            try:
                                process = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.DEVNULL,
                                                           stderr=diagnostics, pass_fds=(lock.fileno(),), start_new_session=True,
                                                           env=worker_env)
                            except OSError:
                                admission.release(host)
                                diagnostics.close()
                                failures += 1
                                print(f'Repository {index}: FAILED: unable to start helper; check executable and permissions', flush=True)
                            else:
                                launch = time.monotonic()
                                label = '/'.join(safe_label(part) for part in urlsplit(source).path.strip('/').split('/'))
                                active[process] = _ActiveRepository(
                                    index, diagnostics, launch + args.repository_timeout, host,
                                    ProgressReader(), launch, label,
                                )
                        for process, repository in list(active.items()):
                            index, diagnostics = repository.index, repository.diagnostics
                            deadline, kill_deadline = repository.deadline, repository.kill_deadline
                            host, launch = repository.host, repository.launch
                            status = process.poll()
                            now = time.monotonic()
                            if kill_deadline is not None:
                                if now < kill_deadline:
                                    continue
                                try:
                                    os.killpg(process.pid, signal.SIGKILL)
                                except ProcessLookupError:
                                    pass
                                process.wait()
                                flush_repository(repository)
                                diagnostics.close()
                                del active[process]
                                admission.release(host)
                                failures += 1
                                print(f'Repository {index}: FAILED: repository timed out', flush=True)
                                continue
                            if status is None and now >= deadline:
                                try:
                                    os.killpg(process.pid, signal.SIGTERM)
                                except ProcessLookupError:
                                    pass
                                repository.kill_deadline = now + 2
                                continue
                            if status is None:
                                continue
                            # A helper may exit while descendants in its session still write.
                            try:
                                os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            flush_repository(repository)
                            reason = 'helper or sync process failed; check helper configuration and credentials'
                            relocation = None
                            invalid_report = False
                            reported = False
                            diagnostics.seek(0)
                            for line in diagnostics:
                                if line.startswith(RELOCATION_PREFIX.encode('ascii')):
                                    parsed = parse_relocation(line[len(RELOCATION_PREFIX):].rstrip(b'\r\n'))
                                    if parsed is None:
                                        invalid_report = True
                                    else:
                                        relocation = parsed
                                    continue
                                prefix = INACTIVE_PREFIX.encode('ascii')
                                if line.startswith(prefix):
                                    record = parse_inactive(line[len(prefix):].rstrip(b'\r\n'))
                                    # A report for an unconfigured URL is ignored: it is
                                    # informational and must never fail a good sync.
                                    message = inactive_message(record, source_urls)
                                    if message is not None:
                                        inactive += 1
                                        print(f'Repository {index}: {message}', flush=True)
                                    continue
                                prefix = b'FORGEJO_FAILURE: '
                                if line.startswith(prefix) and not reported:
                                    candidate = line[len(prefix):].rstrip(b'\r\n').decode('utf-8', errors='replace')
                                    if candidate in SAFE_REASONS:
                                        reason = candidate
                                        reported = True
                            diagnostics.close()
                            del active[process]
                            admission.release(host)
                            ok = status == 0 and not invalid_report
                            if invalid_report:
                                reason = 'invalid relocation report'
                            failures += not ok
                            outcome = 'completed' if ok else 'failed'
                            print(f'repository {index}/{len(entries)} {outcome} elapsed={time.monotonic() - launch:.3f}s', flush=True)
                            print(f'Repository {index}: {"OK" if ok else "FAILED: " + reason}', flush=True)
                            if ok and relocation is not None:
                                relocations.append((index, relocation))
                        if active:
                            time.sleep(0.05)
                finally:
                    for process in active:
                        try:
                            os.killpg(process.pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                    deadline = time.monotonic() + 2
                    for process, repository in active.items():
                        try:
                            process.wait(timeout=max(0, deadline - time.monotonic()))
                        except subprocess.TimeoutExpired:
                            pass
                        finally:
                            # The group may still contain grandchildren after its leader exits.
                            try:
                                os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            process.wait()
                            repository.diagnostics.close()
                    for sig, handler in previous_handlers.items():
                        signal.signal(sig, handler)
                if interrupted:
                    raise KeyboardInterrupt
                if relocations:
                    if migration is None:
                        for index, _ in sorted(relocations):
                            failures += 1
                            print(f'Migration {index}: FAILED: configuration publication is not configured', flush=True)
                    else:
                        for index, relocation in sorted(relocations):
                            if interrupted:
                                raise KeyboardInterrupt
                            try:
                                document = migration.apply(document, relocation)
                            except (forgejo_migration.MigrationRefused, OSError, ValueError) as exc:
                                failures += 1
                                print(f'Migration {index}: FAILED: {refusal(exc)}', flush=True)
                                break
                            except Exception:
                                failures += 1
                                print(f'Migration {index}: FAILED: unexpected migration failure', flush=True)
                                break
                            print(f'Migration {index}: OK', flush=True)
                recovered_count = len(recreate_result.recovered) if recreate_result is not None else 0
                succeeded = max(0, len(entries) - (failures - unmatched_recreate_failures))
                skipped_count = (
                    sum(1 for r in worker_manifest.get('repositories', []) if selected_dest_name not in r.get('mirrors', {}))
                    if isinstance(worker_manifest, dict) and selected_dest_name is not None and selected is None
                    else 0
                )
                summary = f'Batch: {succeeded} succeeded, {failures} failed'
                if skipped_count:
                    summary += f', {skipped_count} skipped'
                if inactive:
                    summary += f', {inactive} inactive'
                if recovered_count:
                    summary += f', {recovered_count} recovered'
                print('\n===== Summary =====', flush=True)
                print(summary, flush=True)
                if onboarding_result is not None:
                    from repo_mirror.auto_discoveries_onboarding import report_orphans
                    report_orphans(onboarding_result, stream=sys.stdout)
                print(f'runtime total elapsed={time.monotonic() - started:.3f}s', flush=True)
                return 1 if failures else 0
    except KeyboardInterrupt:
        print('Batch interrupted; active processes stopped', file=sys.stderr)
        return 130
    except (OSError, ValueError, TypeError, RuntimeError, json.JSONDecodeError) as exc:
        if type(exc) is ValueError and str(exc) in (SOURCE_APP_OWNER_REQUIRED, INSTALLATION_ID_REQUIRED, HELPER_PATH_REQUIRED):
            print(str(exc), file=sys.stderr)
        else:
            detail = error_detail(exc)
            print(f'Batch configuration or lock error: {detail}' if detail else 'Batch configuration or lock error', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

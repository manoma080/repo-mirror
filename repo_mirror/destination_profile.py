"""Validation and runtime binding for explicit destination profiles."""
import re
from urllib.parse import urlsplit

from repo_mirror.authentications import AUTH_NAME_RE, is_loopback_http_url


def validate_profile(settings, provider, *, authentications=None, has_authentications=None):
    if not isinstance(settings, dict) or set(settings) != {'type', 'url', 'owner', 'auth'}:
        raise ValueError('invalid destination profile')
    if settings['type'] != provider:
        raise ValueError('destination provider mismatch')
    if any(not isinstance(settings[k], str) or not settings[k] for k in ('url', 'owner', 'auth')):
        raise ValueError('invalid destination profile')
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', settings['owner']) or settings['owner'] in ('.', '..'):
        raise ValueError('invalid destination owner')
    if not AUTH_NAME_RE.fullmatch(settings['auth']):
        raise ValueError('invalid destination auth alias')
    try:
        url = urlsplit(settings['url'])
        if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password or url.path or url.query or url.fragment or url.port == 0:
            raise ValueError('invalid destination URL')
    except ValueError:
        raise ValueError('invalid destination URL') from None
    if has_authentications is None:
        has_authentications = authentications is not None
    if not has_authentications:
        raise ValueError('authentications required when destination declares auth')
    if not isinstance(authentications, dict) or settings['auth'] not in authentications:
        raise ValueError('unknown authentication')
    auth_spec = authentications[settings['auth']]
    expected_auth_type = 'github-app' if provider == 'github' else 'forgejo-token'
    if auth_spec.get('type') != expected_auth_type:
        raise ValueError('authentication provider mismatch')
    if expected_auth_type == 'github-app' and settings['url'] != 'https://github.com':
        raise ValueError('github-app authentication requires https://github.com')
    if expected_auth_type == 'forgejo-token' and not is_loopback_http_url(settings['url']):
        raise ValueError('forgejo-token authentication requires loopback HTTP URL')
    return settings


def validate_runtime(settings, provider, url, owner, *, authentications=None, has_authentications=None):
    validate_profile(
        settings,
        provider,
        authentications=authentications,
        has_authentications=has_authentications,
    )
    if settings['url'] != url or settings['owner'].lower() != owner.lower():
        raise ValueError('destination profile runtime mismatch')

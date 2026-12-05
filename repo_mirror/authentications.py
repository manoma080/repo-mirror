"""Named authentication providers and destination selection for both runners."""

import errno
import os
import re
import stat
from urllib.parse import urlsplit

AUTH_NAME_RE = re.compile(r"[a-z][a-z0-9-]*")
_AUTH_ERROR_PREFIX = re.compile(r"authentication '([a-z][a-z0-9-]*)': (.+)")


def read_secure_file(path):
    """Read an owner-only regular non-symlink UTF-8 file and return (content, (dev, ino))."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("private key file must be owner-only and owned by current user")
        with os.fdopen(fd, encoding="utf-8") as stream:
            fd = -1
            return stream.read(), (info.st_dev, info.st_ino)
    finally:
        if fd != -1:
            os.close(fd)


def is_loopback_http_url(url_str):
    """Return True iff url_str is a credential-free loopback HTTP origin."""
    try:
        url = urlsplit(url_str)
    except ValueError:
        return False
    return (
        url.scheme == "http"
        and url.hostname in ("localhost", "127.0.0.1", "::1")
        and not url.username
        and not url.password
        and not url.path
        and not url.query
        and not url.fragment
        and url.port != 0
    )


def _auth_error(auth_name, reason):
    return ValueError(f"authentication '{auth_name}': {reason}")


def _validate_secret_ref(ref, auth_name):
    if not isinstance(ref, dict) or len(ref) != 1 or not (set(ref) <= {"from_env", "from_file"}):
        raise _auth_error(auth_name, "invalid authentication configuration")
    if "from_env" in ref:
        env_name = ref["from_env"]
        if (
            not isinstance(env_name, str)
            or not env_name.strip()
            or any(c in env_name for c in ("\n", "\r", "\x00"))
        ):
            raise _auth_error(auth_name, "invalid authentication configuration")
        return
    file_path = ref["from_file"]
    if (
        not isinstance(file_path, str)
        or not file_path
        or any(c in file_path for c in ("\n", "\r", "\x00"))
    ):
        raise _auth_error(auth_name, "invalid authentication configuration")
    if not os.path.isabs(file_path):
        raise _auth_error(auth_name, "authentication secret file path must be absolute")


def validate_authentications(authentications):
    """Validate an optional `authentications` mapping."""
    if not isinstance(authentications, dict):
        raise ValueError("authentications must be an object")
    for name, spec in authentications.items():
        if not isinstance(name, str) or not AUTH_NAME_RE.fullmatch(name):
            raise ValueError("invalid authentication name")
        if not isinstance(spec, dict):
            raise _auth_error(name, "invalid authentication configuration")
        auth_type = spec.get("type")
        if auth_type == "github-app":
            if set(spec) != {"type", "app_id", "private_key"}:
                raise _auth_error(name, "invalid authentication configuration")
            _validate_secret_ref(spec["app_id"], name)
            _validate_secret_ref(spec["private_key"], name)
        elif auth_type == "forgejo-token":
            if set(spec) != {"type", "token"}:
                raise _auth_error(name, "invalid authentication configuration")
            _validate_secret_ref(spec["token"], name)
        else:
            raise _auth_error(name, "invalid authentication configuration")
    return authentications


def validate_destinations(config, provider, *, allow_empty_legacy=False):
    """Validate `authentications`, `destinations`, and `default_destination`."""
    has_authentications = "authentications" in config
    authentications = None
    if has_authentications:
        authentications = validate_authentications(config["authentications"])
    destinations = config.get("destinations")
    if not isinstance(destinations, dict) or not destinations:
        raise ValueError("at least one destination profile is required")
    from repo_mirror.destination_profile import validate_profile

    for name, settings in destinations.items():
        if not isinstance(name, str) or not name or not isinstance(settings, dict):
            raise ValueError("invalid destination profile")
        if "type" in settings:
            validate_profile(
                settings,
                provider,
                authentications=authentications,
                has_authentications=has_authentications,
            )
        elif allow_empty_legacy:
            if settings not in ({}, {"account_type": "personal"}, {"account_type": "organization"}):
                raise ValueError("invalid destination profile")
        else:
            if set(settings) != {"account_type"} or settings["account_type"] not in ("personal", "organization"):
                raise ValueError("invalid destination profile")
    if len(destinations) > 1 and "default_destination" not in config:
        raise ValueError("default_destination is required when multiple destinations are declared")
    if "default_destination" in config:
        default_dest = config["default_destination"]
        if not isinstance(default_dest, str) or not default_dest or default_dest not in destinations:
            raise ValueError("unknown default_destination")
    return destinations


CONFLICTING_DESTINATION_SELECTION = "conflicting destination selection"


def resolve_selected_destination(*choices):
    """Return the single non-empty destination choice, rejecting any disagreement."""
    values = []
    for choice in choices:
        if choice is None or choice == "":
            continue
        if not isinstance(choice, str):
            raise ValueError("unknown selected destination")
        values.append(choice)
    if not values:
        return None
    if len(set(values)) > 1:
        raise ValueError(CONFLICTING_DESTINATION_SELECTION)
    return values[0]


def select_destination(config, selected=None):
    """Return the selected destination name from override, `default_destination`, or sole entry."""
    destinations = config["destinations"]
    if selected is not None and selected != "":
        if not isinstance(selected, str) or selected not in destinations:
            raise ValueError("unknown selected destination")
        return selected
    if "default_destination" in config:
        return config["default_destination"]
    return next(iter(destinations))


def resolve_secret_ref(ref, auth_name, *, multiline=False):
    """Resolve one secret reference at use time; never cache or leak the secret."""
    if "from_env" in ref:
        env_name = ref["from_env"]
        val = os.environ.get(env_name)
        if val is None:
            raise _auth_error(auth_name, "authentication secret environment variable is missing")
        if not val.strip():
            raise _auth_error(auth_name, "authentication secret environment variable is empty")
        if not multiline:
            val = val.strip()
            if "\n" in val or "\r" in val or "\x00" in val:
                raise _auth_error(auth_name, "authentication secret is invalid")
        return val
    file_path = ref["from_file"]
    if not os.path.isabs(file_path):
        raise _auth_error(auth_name, "authentication secret file path must be absolute")
    try:
        raw, _ = read_secure_file(file_path)
    except UnicodeDecodeError:
        raise _auth_error(auth_name, "authentication secret file is unreadable") from None
    except ValueError:
        raise _auth_error(auth_name, "authentication secret file must be owner-only and not a symlink") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _auth_error(auth_name, "authentication secret file must be owner-only and not a symlink") from None
        raise _auth_error(auth_name, "authentication secret file is unreadable") from None
    if not raw.strip():
        raise _auth_error(auth_name, "authentication secret file is empty")
    if not multiline:
        val = raw.strip()
        if "\n" in val or "\r" in val or "\x00" in val:
            raise _auth_error(auth_name, "authentication secret is invalid")
        return val
    return raw


def resolve_authentication(authentications, auth_name):
    """Resolve an authentication entry to concrete credentials at use time."""
    if not isinstance(authentications, dict) or auth_name not in authentications:
        raise ValueError("unknown authentication")
    spec = authentications[auth_name]
    auth_type = spec["type"]
    if auth_type == "github-app":
        return {
            "type": "github-app",
            "app_id": resolve_secret_ref(spec["app_id"], auth_name, multiline=False),
            "private_key": resolve_secret_ref(spec["private_key"], auth_name, multiline=True),
        }
    if auth_type == "forgejo-token":
        return {
            "type": "forgejo-token",
            "token": resolve_secret_ref(spec["token"], auth_name, multiline=False),
        }
    raise _auth_error(auth_name, "invalid authentication configuration")


def resolve_destination_credentials(config, destination_name):
    """Resolve destination credentials for `destination_name`, or None for legacy profiles."""
    settings = config["destinations"][destination_name]
    if "auth" not in settings:
        return None
    return resolve_authentication(config.get("authentications"), settings["auth"])

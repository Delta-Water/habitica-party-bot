from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Mapping

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DOCUMENTS_DIR = BASE_DIR / "documents"
LOGS_DIR = BASE_DIR / "logs"
STATE_DIR = BASE_DIR / "state"
ROOT_ENV_PATH = BASE_DIR / ".env"
LEGACY_ENV_PATH = BASE_DIR / "scripts" / ".env"

REQUEST_INTERVAL_SECONDS = 2.0
DEFAULT_REQUEST_TIMEOUT = 30
MAX_RATE_LIMIT_RETRIES = 2
MAX_RETRY_AFTER_SECONDS = 65.0

DEFAULT_INACTIVE_DAYS = 30
DEFAULT_RESTING_INACTIVE_DAYS = 60
PARTY_MEMBER_LIMIT = 30
PARTY_PENDING_LIMIT = 10
GROUP_PAGE_SIZE = 60

SENSITIVE_HEADER_NAMES = frozenset(
    {
        "authorization",
        "cookie",
        "proxy-authorization",
        "set-cookie",
        "x-api-key",
    }
)

_last_request_time = 0.0


def load_environment() -> None:
    """Load env vars with repository-root .env taking precedence over scripts/.env."""
    load_dotenv(LEGACY_ENV_PATH, override=False)
    load_dotenv(ROOT_ENV_PATH, override=True)


def parse_user_id_set(raw_value: str | None) -> set[str]:
    if not raw_value:
        return set()
    return {
        token.strip()
        for token in re.split(r"[\s,;]+", raw_value)
        if token.strip()
    }


def parse_positive_int_env(raw_value: str | None, default: int) -> int:
    if not raw_value:
        return default
    try:
        parsed = int(raw_value.strip())
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def parse_bool_env(raw_value: str | None, default: bool) -> bool:
    if raw_value is None or not raw_value.strip():
        return default
    normalized = raw_value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def setup_logger(name: str, log_filename: str) -> logging.Logger:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    if not logger.handlers:
        file_handler = RotatingFileHandler(
            LOGS_DIR / log_filename,
            maxBytes=1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
        )

        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(
            logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )

        logger.addHandler(file_handler)
        logger.addHandler(console_handler)

    return logger


def validate_credentials(user_id: str | None, api_key: str | None) -> None:
    missing = [
        name
        for name, value in (
            ("HABITICA_USER_ID", user_id),
            ("HABITICA_API_KEY", api_key),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            f"Missing required environment variables: {', '.join(missing)}"
        )


def build_habitica_headers(user_id: str | None, api_key: str | None) -> dict[str, str]:
    validate_credentials(user_id, api_key)
    assert user_id is not None and api_key is not None
    return {
        "x-api-user": user_id,
        "x-api-key": api_key,
        "x-client": f"{user_id}-HabiticaPartyBot",
        "Content-Type": "application/json",
    }


def sanitize_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    if not headers:
        return {}
    sanitized: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in SENSITIVE_HEADER_NAMES:
            sanitized[key] = "<redacted>"
        else:
            sanitized[key] = str(value)
    return sanitized


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp_now() -> str:
    return utc_now().isoformat()


def parse_habitica_timestamp(value: str) -> datetime:
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(f"Unsupported Habitica timestamp format: {value}") from exc


def calculate_duration(last_login_time_str: str, now: datetime | None = None) -> timedelta:
    current = now if now is not None else utc_now()
    return current - parse_habitica_timestamp(last_login_time_str)


def extract_user_id(item: dict[str, Any]) -> str | None:
    user_id = item.get("id") or item.get("_id")
    return str(user_id) if user_id else None


def extract_user_name(item: dict[str, Any], fallback: str = "") -> str:
    profile = item.get("profile")
    if isinstance(profile, dict) and profile.get("name"):
        return str(profile["name"])
    return fallback


def extract_username(item: dict[str, Any], fallback: str = "") -> str:
    auth = item.get("auth")
    if isinstance(auth, dict):
        local = auth.get("local")
        if isinstance(local, dict) and local.get("username"):
            return str(local["username"])
    return fallback


def extract_party_leader_id(party: dict[str, Any] | None) -> str | None:
    if not isinstance(party, dict):
        return None
    leader = party.get("leader")
    if isinstance(leader, str) and leader.strip():
        return leader.strip()
    if isinstance(leader, dict):
        return extract_user_id(leader)
    return None


def extract_last_login(member_profile: dict[str, Any] | None) -> str | None:
    if not isinstance(member_profile, dict):
        return None
    timestamps = member_profile.get("auth", {}).get("timestamps", {})
    if not isinstance(timestamps, dict):
        return None
    value = timestamps.get("updated") or timestamps.get("loggedin")
    return str(value) if value else None


def is_member_resting(member_profile: dict[str, Any] | None) -> bool:
    if not isinstance(member_profile, dict):
        return False
    preferences = member_profile.get("preferences")
    return isinstance(preferences, dict) and bool(preferences.get("sleep"))


def load_json_state(path: Path, default: Any, logger: logging.Logger) -> Any:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to load JSON state from %s (%s). Using default.", path.name, exc)
        return default


def save_json_state(path: Path, payload: Any) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def parse_retry_after_seconds(headers: Mapping[str, Any] | None, default: float = 5.0) -> float:
    if not headers:
        return default
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return default
    try:
        seconds = float(str(raw).strip())
    except ValueError:
        return default
    return max(1.0, min(seconds, MAX_RETRY_AFTER_SECONDS))


def rate_limited_request(
    method: Callable[..., requests.Response],
    url: str,
    logger: logging.Logger,
    sleep_fn: Callable[[float], None] = time.sleep,
    **kwargs: Any,
) -> requests.Response | None:
    global _last_request_time

    kwargs.setdefault("timeout", DEFAULT_REQUEST_TIMEOUT)
    method_name = getattr(method, "__name__", str(method)).upper()

    for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
        wait_time = max(0.0, REQUEST_INTERVAL_SECONDS - (time.time() - _last_request_time))
        if wait_time > 0:
            sleep_fn(wait_time)

        try:
            response = method(url, **kwargs)
        except requests.RequestException as exc:
            _last_request_time = time.time()
            logger.error("Request error for %s %s: %s", method_name, url, exc)
            return None

        _last_request_time = time.time()
        logger.debug("Request: %s %s (status=%s)", method_name, url, response.status_code)

        if response.status_code == 429 and attempt < MAX_RATE_LIMIT_RETRIES:
            retry_after = parse_retry_after_seconds(response.headers)
            logger.warning(
                "Rate limited (429) on %s %s. Waiting %.1fs before retry %s/%s.",
                method_name,
                url,
                retry_after,
                attempt + 1,
                MAX_RATE_LIMIT_RETRIES,
            )
            sleep_fn(retry_after)
            continue

        remaining_raw = response.headers.get("X-RateLimit-Remaining")
        if remaining_raw is not None:
            try:
                if int(remaining_raw) <= 2:
                    logger.debug("Low X-RateLimit-Remaining (%s); pausing briefly.", remaining_raw)
                    sleep_fn(3.0)
            except ValueError:
                pass

        return response

    return None


def get_json_response(
    response: requests.Response | None, logger: logging.Logger
) -> dict[str, Any]:
    if response is None:
        return {}
    try:
        payload = response.json()
    except ValueError:
        logger.error("Invalid JSON response received.")
        return {}
    return payload if isinstance(payload, dict) else {}


def get_response_data(
    response: requests.Response | None, default: Any, logger: logging.Logger
) -> Any:
    payload = get_json_response(response, logger)
    return payload.get("data", default)


def log_response_error(
    response: requests.Response | None, action: str, logger: logging.Logger
) -> None:
    if response is None:
        logger.error("%s failed: no response received.", action)
        return

    logger.error(
        "%s failed: Status code %s; Headers: %s; Text: %s",
        action,
        response.status_code,
        sanitize_headers(response.headers),
        response.text,
    )


def fetch_party_info(headers: dict[str, str], logger: logging.Logger) -> dict[str, Any] | None:
    response = rate_limited_request(
        requests.get,
        "https://habitica.com/api/v3/groups/party",
        logger,
        headers=headers,
    )
    if response is None or response.status_code != 200:
        log_response_error(response, "Fetching party info", logger)
        return None
    party = get_response_data(response, {}, logger)
    return party if isinstance(party, dict) else None


def fetch_party_members_full(
    headers: dict[str, str], logger: logging.Logger
) -> list[dict[str, Any]]:
    """Fetch all party members with full public fields (including timestamps and sleep) in one request."""
    response = rate_limited_request(
        requests.get,
        "https://habitica.com/api/v3/groups/party/members",
        logger,
        headers=headers,
        params={"includeAllPublicFields": "true"},
    )
    if response is None or response.status_code != 200:
        log_response_error(response, "Fetching party members", logger)
        return []
    members = get_response_data(response, [], logger)
    return [m for m in members if isinstance(m, dict)] if isinstance(members, list) else []


def fetch_current_party_invites(
    headers: dict[str, str], logger: logging.Logger
) -> tuple[list[dict[str, str]], bool]:
    invites: list[dict[str, str]] = []
    last_id: str | None = None

    while True:
        params: dict[str, Any] = {"limit": GROUP_PAGE_SIZE}
        if last_id:
            params["lastId"] = last_id

        response = rate_limited_request(
            requests.get,
            "https://habitica.com/api/v3/groups/party/invites",
            logger,
            headers=headers,
            params=params,
        )
        if response is None or response.status_code != 200:
            log_response_error(response, "Fetching current party invites", logger)
            return invites, False

        batch = get_response_data(response, [], logger)
        if not isinstance(batch, list) or not batch:
            break

        for member in batch:
            if not isinstance(member, dict):
                continue
            user_id = extract_user_id(member)
            if not user_id:
                continue
            invites.append({"id": user_id, "name": extract_user_name(member, user_id)})

        if len(batch) < GROUP_PAGE_SIZE:
            break

        last_id = extract_user_id(batch[-1])
        if not last_id:
            break

    return invites, True


def fetch_member_profile_with_status(
    member_id: str, headers: dict[str, str], logger: logging.Logger
) -> tuple[dict[str, Any] | None, int | None]:
    response = rate_limited_request(
        requests.get,
        f"https://habitica.com/api/v3/members/{member_id}",
        logger,
        headers=headers,
    )
    if response is None:
        log_response_error(response, f"Fetching details for member {member_id}", logger)
        return None, None

    if response.status_code == 404:
        logger.info("Member %s not found (404); account may have been deleted.", member_id)
        return None, 404

    if response.status_code != 200:
        log_response_error(response, f"Fetching details for member {member_id}", logger)
        return None, response.status_code

    member_profile = get_response_data(response, {}, logger)
    return (member_profile if isinstance(member_profile, dict) else None), 200


def send_private_message(
    user_id: str, message: str, headers: dict[str, str], logger: logging.Logger
) -> bool:
    response = rate_limited_request(
        requests.post,
        "https://habitica.com/api/v3/members/send-private-message",
        logger,
        headers=headers,
        json={"message": message, "toUserId": user_id},
    )
    if response is not None and response.status_code == 200:
        logger.info("Private message sent to user %s.", user_id)
        return True
    log_response_error(response, f"Sending private message to user {user_id}", logger)
    return False


def send_party_chat_message(
    message: str, headers: dict[str, str], logger: logging.Logger
) -> bool:
    response = rate_limited_request(
        requests.post,
        "https://habitica.com/api/v3/groups/party/chat",
        logger,
        headers=headers,
        json={"message": message},
    )
    if response is not None and response.status_code == 200:
        logger.info("Party chat message sent.")
        return True
    log_response_error(response, "Sending party chat message", logger)
    return False


def send_party_invite(
    user_id: str, name: str, headers: dict[str, str], logger: logging.Logger
) -> bool:
    response = rate_limited_request(
        requests.post,
        "https://habitica.com/api/v3/groups/party/invite",
        logger,
        headers=headers,
        json={"uuids": [user_id]},
    )
    if response is not None and response.status_code == 200:
        logger.info("Invitation sent to %s (%s).", name, user_id)
        return True
    log_response_error(response, f"Sending invitation to {name} ({user_id})", logger)
    return False


def remove_party_member(
    user_id: str, headers: dict[str, str], logger: logging.Logger
) -> requests.Response | None:
    return rate_limited_request(
        requests.post,
        f"https://habitica.com/api/v3/groups/party/removeMember/{user_id}",
        logger,
        headers=headers,
    )

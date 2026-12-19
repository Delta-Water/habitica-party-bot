from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any, Callable

import requests

try:
    from scripts.habitica_common import (
        DEFAULT_INACTIVE_DAYS,
        DEFAULT_RESTING_INACTIVE_DAYS,
        DOCUMENTS_DIR,
        PARTY_MEMBER_LIMIT,
        PARTY_PENDING_LIMIT,
        STATE_DIR,
        build_habitica_headers,
        calculate_duration,
        extract_last_login,
        extract_party_leader_id,
        extract_user_id,
        extract_user_name,
        extract_username,
        fetch_current_party_invites,
        fetch_member_profile_with_status,
        fetch_party_info,
        fetch_party_members_full,
        get_response_data,
        is_member_resting,
        load_environment,
        load_json_state,
        log_response_error,
        parse_habitica_timestamp,
        parse_positive_int_env,
        parse_user_id_set,
        rate_limited_request as _rate_limited_request,
        remove_party_member,
        save_json_state,
        send_party_chat_message,
        send_party_invite,
        send_private_message,
        setup_logger,
        timestamp_now,
        utc_now,
        validate_credentials,
    )
except ImportError:
    from habitica_common import (
        DEFAULT_INACTIVE_DAYS,
        DEFAULT_RESTING_INACTIVE_DAYS,
        DOCUMENTS_DIR,
        PARTY_MEMBER_LIMIT,
        PARTY_PENDING_LIMIT,
        STATE_DIR,
        build_habitica_headers,
        calculate_duration,
        extract_last_login,
        extract_party_leader_id,
        extract_user_id,
        extract_user_name,
        extract_username,
        fetch_current_party_invites,
        fetch_member_profile_with_status,
        fetch_party_info,
        fetch_party_members_full,
        get_response_data,
        is_member_resting,
        load_environment,
        load_json_state,
        log_response_error,
        parse_habitica_timestamp,
        parse_positive_int_env,
        parse_user_id_set,
        rate_limited_request as _rate_limited_request,
        remove_party_member,
        save_json_state,
        send_party_chat_message,
        send_party_invite,
        send_private_message,
        setup_logger,
        timestamp_now,
        utc_now,
        validate_credentials,
    )

INVITE_QUEUE_PATH = STATE_DIR / "invite_queue.json"
REMOVED_MEMBERS_PATH = STATE_DIR / "removed_members.json"
DEFAULT_REINVITE_WINDOW_DAYS = 180

logger = setup_logger("habitica_manage_members", "manage_members.log")

load_environment()
HABITICA_USER_ID = os.getenv("HABITICA_USER_ID")
HABITICA_API_KEY = os.getenv("HABITICA_API_KEY")
INACTIVE_DAYS = parse_positive_int_env(
    os.getenv("HABITICA_INACTIVE_DAYS"), DEFAULT_INACTIVE_DAYS
)
RESTING_INACTIVE_DAYS = max(
    INACTIVE_DAYS,
    parse_positive_int_env(
        os.getenv("HABITICA_RESTING_INACTIVE_DAYS"), DEFAULT_RESTING_INACTIVE_DAYS
    ),
)
REINVITE_WINDOW_DAYS = parse_positive_int_env(
    os.getenv("HABITICA_REINVITE_WINDOW_DAYS"), DEFAULT_REINVITE_WINDOW_DAYS
)
INACTIVE_TIME_LIMIT = timedelta(days=INACTIVE_DAYS)
RESTING_INACTIVE_TIME_LIMIT = timedelta(days=RESTING_INACTIVE_DAYS)
EXEMPT_USER_IDS = parse_user_id_set(os.getenv("HABITICA_EXEMPT_USER_IDS"))

TEMPLATE_NEW = (DOCUMENTS_DIR / "new_members.md").read_text(encoding="utf-8")
TEMPLATE_WELCOME = (DOCUMENTS_DIR / "welcome_members.md").read_text(encoding="utf-8")
TEMPLATE_MESSAGE = (DOCUMENTS_DIR / "remove_PM.md").read_text(encoding="utf-8")
TEMPLATE_REMOVE = (DOCUMENTS_DIR / "remove_members.md").read_text(encoding="utf-8")


def validate_configuration() -> None:
    validate_credentials(HABITICA_USER_ID, HABITICA_API_KEY)


def ensure_runtime_files() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not INVITE_QUEUE_PATH.exists():
        save_json_state(INVITE_QUEUE_PATH, [])
    if not REMOVED_MEMBERS_PATH.exists():
        save_json_state(REMOVED_MEMBERS_PATH, {})


def build_headers() -> dict[str, str]:
    return build_habitica_headers(HABITICA_USER_ID, HABITICA_API_KEY)


def rate_limited_request(
    method: Callable[..., requests.Response], url: str, **kwargs: Any
) -> requests.Response | None:
    return _rate_limited_request(method, url, logger, **kwargs)


def member_ids_for_activity_check(
    party_members: list[dict[str, Any]],
    own_user_id: str | None,
    exempt_user_ids: set[str] | None = None,
    leader_user_id: str | None = None,
) -> list[str]:
    protected_ids: set[str] = set(exempt_user_ids or set())
    if own_user_id:
        protected_ids.add(own_user_id)
    if leader_user_id:
        protected_ids.add(leader_user_id)

    result: list[str] = []
    for member in party_members:
        member_id = member.get("id") or member.get("_id")
        if member_id and str(member_id) not in protected_ids:
            result.append(str(member_id))
    return result


def calculate_available_invite_slots(member_count: int, pending_count: int) -> int:
    member_slots = PARTY_MEMBER_LIMIT - member_count - pending_count
    pending_slots = PARTY_PENDING_LIMIT - pending_count
    return max(0, min(member_slots, pending_slots))


def get_pending_invite_queue_records(
    invite_queue: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    return sorted(
        [record for record in invite_queue if record.get("status") == "pending"],
        key=lambda record: (record.get("invited_at") or "", record.get("user_id") or ""),
    )


def merge_pending_user_ids(
    api_pending_ids: set[str], invite_queue: list[dict[str, Any]]
) -> set[str]:
    tracked_pending_ids = {
        record["user_id"]
        for record in invite_queue
        if record.get("status") == "pending" and record.get("user_id")
    }
    return set(api_pending_ids) | tracked_pending_ids


def filter_invitable_candidates(
    candidates: list[dict[str, str]],
    own_user_id: str | None,
    member_ids: set[str],
    pending_ids: set[str],
) -> list[dict[str, str]]:
    blocked_ids = set(member_ids) | set(pending_ids)
    if own_user_id:
        blocked_ids.add(own_user_id)

    filtered: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for candidate in candidates:
        user_id = candidate.get("id")
        if not user_id or user_id in blocked_ids or user_id in seen_ids:
            continue
        seen_ids.add(user_id)
        filtered.append(candidate)
    return filtered


def load_invite_queue() -> list[dict[str, Any]]:
    ensure_runtime_files()
    raw_data = load_json_state(INVITE_QUEUE_PATH, [], logger)
    if not isinstance(raw_data, list):
        logger.warning("Invite queue root is not a list. Starting with an empty queue.")
        return []

    queue: list[dict[str, Any]] = []
    for item in raw_data:
        if not isinstance(item, dict) or not item.get("user_id"):
            continue
        record = dict(item)
        record["user_id"] = str(record["user_id"])
        record["name"] = record.get("name") or record["user_id"]
        record["status"] = record.get("status") or "pending"
        queue.append(record)
    return queue


def save_invite_queue(invite_queue: list[dict[str, Any]]) -> None:
    ensure_runtime_files()
    sorted_queue = sorted(
        invite_queue,
        key=lambda record: (record.get("invited_at") or "", record.get("user_id") or ""),
    )
    save_json_state(INVITE_QUEUE_PATH, sorted_queue)


def load_removed_members() -> dict[str, dict[str, Any]]:
    ensure_runtime_files()
    raw_data = load_json_state(REMOVED_MEMBERS_PATH, {}, logger)
    if not isinstance(raw_data, dict):
        return {}
    return {
        str(k): dict(v)
        for k, v in raw_data.items()
        if isinstance(v, dict)
    }


def prune_removed_members(
    removed_members: dict[str, dict[str, Any]],
    window_days: int = REINVITE_WINDOW_DAYS,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    current = now if now is not None else utc_now()
    cutoff = current - timedelta(days=window_days)
    kept: dict[str, dict[str, Any]] = {}
    for user_id, record in removed_members.items():
        removed_at = record.get("removed_at")
        if not removed_at:
            continue
        try:
            removed_dt = parse_habitica_timestamp(str(removed_at))
        except ValueError:
            continue
        if removed_dt >= cutoff:
            kept[user_id] = record
    return kept


def save_removed_members(removed_members: dict[str, dict[str, Any]]) -> None:
    ensure_runtime_files()
    save_json_state(REMOVED_MEMBERS_PATH, removed_members)


def record_removed_member(
    removed_members: dict[str, dict[str, Any]],
    user_id: str,
    name: str,
    inactive_days: int,
) -> dict[str, Any]:
    existing = removed_members.get(user_id, {})
    record = {
        "user_id": user_id,
        "name": name or existing.get("name") or user_id,
        "removed_at": timestamp_now(),
        "inactive_days": inactive_days,
        "rejoin_count": int(existing.get("rejoin_count", 0)),
        "last_reinvite_at": existing.get("last_reinvite_at"),
    }
    removed_members[user_id] = record
    return record


def update_invite_record(
    invite_queue: list[dict[str, Any]],
    user_id: str,
    name: str,
    status: str,
    note: str = "",
    source: str | None = None,
) -> dict[str, Any]:
    record = next((item for item in invite_queue if item.get("user_id") == user_id), None)
    timestamp = timestamp_now()

    if record is None:
        record = {"user_id": user_id}
        invite_queue.append(record)

    record["user_id"] = user_id
    record["name"] = name or record.get("name") or user_id
    record["status"] = status
    record["updated_at"] = timestamp

    if status == "pending":
        record["invited_at"] = timestamp
        record.pop("resolved_at", None)
    else:
        record["resolved_at"] = timestamp

    if note:
        record["note"] = note
    if source:
        record["source"] = source

    return record


def _unpack_member_result(
    result: dict[str, Any] | tuple[dict[str, Any] | None, int | None] | None,
) -> tuple[dict[str, Any] | None, int | None]:
    if isinstance(result, tuple) and len(result) == 2:
        profile, status_code = result
        return (profile if isinstance(profile, dict) else None), status_code
    if isinstance(result, dict):
        return result, 200
    return None, None


def reconcile_invite_queue(
    invite_queue: list[dict[str, Any]],
    member_ids: set[str],
    api_pending_ids: set[str],
    member_fetcher: Callable[[str], Any],
    api_invites_ok: bool = True,
) -> list[dict[str, str]]:
    """Reconcile tracked invitations and return users newly transitioning from pending to joined."""
    newly_joined: list[dict[str, str]] = []

    for record in invite_queue:
        user_id = record.get("user_id")
        if not user_id:
            continue

        if user_id in member_ids:
            if record.get("status") != "joined":
                if record.get("status") == "pending":
                    newly_joined.append(
                        {"id": user_id, "name": record.get("name", user_id)}
                    )
                update_invite_record(
                    invite_queue,
                    user_id,
                    record.get("name", user_id),
                    "joined",
                    "User joined the current party.",
                )
            continue

        if record.get("status") != "pending":
            continue

        if user_id in api_pending_ids:
            record["updated_at"] = timestamp_now()
            continue

        member_profile, status_code = _unpack_member_result(member_fetcher(user_id))
        if status_code == 404:
            update_invite_record(
                invite_queue,
                user_id,
                record.get("name", user_id),
                "user_not_found",
                "User account no longer exists in Habitica (404).",
            )
            continue

        if member_profile and member_profile.get("party", {}).get("_id"):
            update_invite_record(
                invite_queue,
                user_id,
                extract_user_name(member_profile, record.get("name", user_id)),
                "joined_other_party",
                "User joined another party before accepting this invite.",
            )
            continue

        if api_invites_ok:
            update_invite_record(
                invite_queue,
                user_id,
                extract_user_name(member_profile or {}, record.get("name", user_id)),
                "expired",
                "Invitation is no longer pending in Habitica (declined, expired, or cancelled).",
            )

    return newly_joined


def get_party_info() -> dict[str, Any] | None:
    return fetch_party_info(build_headers(), logger)


def get_party_members_full() -> list[dict[str, Any]]:
    return fetch_party_members_full(build_headers(), logger)


def get_party_members() -> list[dict[str, str]]:
    party_members: list[dict[str, str]] = []
    for member in get_party_members_full():
        user_id = extract_user_id(member)
        if not user_id:
            continue
        party_members.append({"id": user_id, "name": extract_user_name(member, user_id)})
    return party_members


def get_member_profile_with_status(
    member_id: str,
) -> tuple[dict[str, Any] | None, int | None]:
    return fetch_member_profile_with_status(member_id, build_headers(), logger)


def get_current_party_invites() -> tuple[list[dict[str, str]], bool]:
    return fetch_current_party_invites(build_headers(), logger)


def get_looking_for_party_users() -> list[dict[str, str]]:
    response = rate_limited_request(
        requests.get,
        "https://habitica.com/api/v3/looking-for-party",
        headers=build_headers(),
    )
    if response is None or response.status_code != 200:
        log_response_error(response, "Fetching users looking for party", logger)
        return []

    groups = get_response_data(response, [], logger)
    if not isinstance(groups, list):
        return []

    users: list[dict[str, str]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        user_id = extract_user_id(group)
        if not user_id:
            continue
        users.append({"id": user_id, "name": extract_user_name(group, user_id)})
    return users


def send_message_to_user(user_id: str, message: str) -> bool:
    return send_private_message(user_id, message, build_headers(), logger)


def send_party_chat(message: str) -> bool:
    return send_party_chat_message(message, build_headers(), logger)


def remove_party_user(user_id: str) -> requests.Response | None:
    return remove_party_member(user_id, build_headers(), logger)


def send_invite(user_id: str, name: str) -> bool:
    return send_party_invite(user_id, name, build_headers(), logger)


def send_invite_summary(invited_users: list[dict[str, str]]) -> None:
    if not invited_users:
        return

    list_str = "\n\n".join(
        f"- [{user['name']}](https://habitica.com/profile/{user['id']})"
        for user in invited_users
    )
    send_party_chat(TEMPLATE_NEW.format(list_str=list_str))


def format_welcome_member_line(user: dict[str, str]) -> str:
    username = (user.get("username") or "").strip()
    mention = f" (@{username})" if username else ""
    return f"- [{user['name']}](https://habitica.com/profile/{user['id']}){mention}"


def render_welcome_message(joined_users: list[dict[str, str]]) -> str:
    list_str = "\n\n".join(format_welcome_member_line(user) for user in joined_users)
    return TEMPLATE_WELCOME.format(list_str=list_str)


def send_welcome_summary(joined_users: list[dict[str, str]]) -> None:
    if not joined_users:
        return

    send_party_chat(render_welcome_message(joined_users))


def get_inactive_party_members(
    party_members: list[dict[str, Any]],
    time_limit: timedelta,
    own_user_id: str | None,
    member_fetcher: Callable[[str], Any] | None = None,
    exempt_user_ids: set[str] | None = None,
    leader_user_id: str | None = None,
    resting_time_limit: timedelta | None = None,
) -> list[dict[str, Any]]:
    effective_resting_limit = (
        resting_time_limit if resting_time_limit is not None else time_limit
    )
    members_by_id: dict[str, dict[str, Any]] = {}
    for member in party_members:
        mid = extract_user_id(member)
        if mid:
            members_by_id[mid] = member

    inactive_members: list[dict[str, Any]] = []
    for member_id in member_ids_for_activity_check(
        party_members,
        own_user_id,
        exempt_user_ids=exempt_user_ids,
        leader_user_id=leader_user_id,
    ):
        member_profile = members_by_id.get(member_id)
        last_login = extract_last_login(member_profile)
        if not last_login and member_fetcher is not None:
            fetched_profile, _ = _unpack_member_result(member_fetcher(member_id))
            if fetched_profile:
                member_profile = fetched_profile
                last_login = extract_last_login(member_profile)

        if not member_profile or not last_login:
            logger.warning(
                "Skipping member %s because last login timestamp is missing.",
                member_id,
            )
            continue

        resting = is_member_resting(member_profile)
        threshold = effective_resting_limit if resting else time_limit
        if calculate_duration(last_login) >= threshold:
            inactive_members.append(
                {
                    "id": member_id,
                    "name": extract_user_name(member_profile, member_id),
                    "resting": resting,
                    "threshold_days": threshold.days,
                }
            )

    return inactive_members


def remove_users_from_party(
    users_to_remove: list[dict[str, Any]],
    inactive_days: int = INACTIVE_DAYS,
    removed_members: dict[str, dict[str, Any]] | None = None,
) -> int:
    removed_count = 0
    for user in users_to_remove:
        threshold_days = int(user.get("threshold_days") or inactive_days)
        response = remove_party_user(user["id"])
        if response is not None and response.status_code == 200:
            removed_count += 1
            if removed_members is not None:
                record_removed_member(
                    removed_members, user["id"], user["name"], threshold_days
                )
                save_removed_members(removed_members)
            send_message_to_user(
                user["id"],
                TEMPLATE_MESSAGE.format(
                    name=user["name"], inactive_days=threshold_days
                ),
            )
            send_party_chat(
                TEMPLATE_REMOVE.format(
                    name=user["name"], id=user["id"], inactive_days=threshold_days
                )
            )
            logger.info("User %s has been removed from the party.", user)
        elif response is not None and response.status_code in (401, 403):
            logger.warning(
                "Party leader permission is required to remove members. "
                "Stopping member removal."
            )
            break
        else:
            log_response_error(
                response, f"Removing user {user} from the party", logger
            )
    return removed_count


def remove_pending_invite(user_id: str, name: str) -> str:
    response = remove_party_user(user_id)
    if response is None:
        log_response_error(
            response, f"Removing pending invite for {name} ({user_id})", logger
        )
        return "error"

    if response.status_code == 200:
        logger.info("Pending invite removed for %s (%s) to free capacity.", name, user_id)
        return "cancelled"

    if response.status_code == 404:
        logger.info(
            "Pending invite for %s (%s) no longer exists. Treating it as already cleared.",
            name,
            user_id,
        )
        return "expired"

    if response.status_code in (401, 403):
        logger.warning(
            "Party leader permission is required to cancel pending invites (status=%s).",
            response.status_code,
        )
        return "unauthorized"

    log_response_error(
        response, f"Removing pending invite for {name} ({user_id})", logger
    )
    return "error"


def free_capacity_for_new_invites(
    invite_queue: list[dict[str, Any]],
    member_count: int,
    effective_pending_ids: set[str],
    remover: Callable[[str, str], str] = remove_pending_invite,
    skip_sources: set[str] | None = None,
) -> int:
    available_slots = calculate_available_invite_slots(
        member_count, len(effective_pending_ids)
    )
    skipped_ids: set[str] = set()
    protected_sources = skip_sources or set()

    while available_slots == 0:
        cleanup_candidates = [
            record
            for record in get_pending_invite_queue_records(invite_queue)
            if record.get("user_id") in effective_pending_ids
            and record.get("user_id") not in skipped_ids
            and record.get("source") not in protected_sources
        ]
        if not cleanup_candidates:
            break

        oldest_invite = cleanup_candidates[0]
        user_id = oldest_invite["user_id"]
        name = oldest_invite.get("name", user_id)

        cleanup_result = remover(user_id, name)
        if cleanup_result == "unauthorized":
            break
        if cleanup_result == "error":
            skipped_ids.add(user_id)
            continue

        effective_pending_ids.discard(user_id)
        if cleanup_result == "cancelled":
            update_invite_record(
                invite_queue,
                user_id,
                name,
                "cancelled",
                "Removed automatically to free invitation capacity.",
            )
        else:
            update_invite_record(
                invite_queue,
                user_id,
                name,
                "expired",
                "Invite was already inactive during capacity cleanup.",
            )
        save_invite_queue(invite_queue)

        available_slots = calculate_available_invite_slots(
            member_count, len(effective_pending_ids)
        )

    return available_slots


def invite_new_users(
    invite_queue: list[dict[str, Any]],
    candidates: list[dict[str, str]],
) -> list[dict[str, str]]:
    invited_users: list[dict[str, str]] = []

    for candidate in candidates:
        if send_invite(candidate["id"], candidate["name"]):
            invited_users.append(candidate)
            update_invite_record(
                invite_queue,
                candidate["id"],
                candidate["name"],
                "pending",
                "Invited by automation.",
                source="lfp",
            )

    if invited_users:
        save_invite_queue(invite_queue)
        send_invite_summary(invited_users)

    return invited_users


def search_and_invite_users(
    invite_queue: list[dict[str, Any]],
    party_members: list[dict[str, Any]],
    member_fetcher: Callable[[str], Any],
    is_party_leader: bool = True,
) -> None:
    current_invites, api_invites_ok = get_current_party_invites()
    api_pending_ids = {invite["id"] for invite in current_invites}
    member_ids = {
        mid for member in party_members if (mid := extract_user_id(member))
    }

    newly_joined = reconcile_invite_queue(
        invite_queue,
        member_ids,
        api_pending_ids,
        member_fetcher,
        api_invites_ok=api_invites_ok,
    )
    save_invite_queue(invite_queue)

    if newly_joined:
        members_by_id = {
            mid: member
            for member in party_members
            if (mid := extract_user_id(member))
        }
        for user in newly_joined:
            member_obj = members_by_id.get(user["id"])
            if member_obj:
                user["username"] = extract_username(member_obj)
        send_welcome_summary(newly_joined)

    if not api_invites_ok:
        logger.warning(
            "Skipping invitations because fetching current party invites failed."
        )
        return

    effective_pending_ids = merge_pending_user_ids(api_pending_ids, invite_queue)
    if is_party_leader:
        available_slots = free_capacity_for_new_invites(
            invite_queue,
            len(member_ids),
            effective_pending_ids,
        )
    else:
        available_slots = calculate_available_invite_slots(
            len(member_ids), len(effective_pending_ids)
        )

    if available_slots == 0:
        logger.info(
            "Skipping invitations because the party has no safe capacity left. "
            "Members=%s, effective pending=%s.",
            len(member_ids),
            len(effective_pending_ids),
        )
        return

    candidates = filter_invitable_candidates(
        get_looking_for_party_users(),
        HABITICA_USER_ID,
        member_ids,
        effective_pending_ids,
    )
    if not candidates:
        logger.info("No eligible users found for invitation.")
        return

    invited_users = invite_new_users(invite_queue, candidates[:available_slots])
    if invited_users:
        logger.info("Invited %s user(s).", len(invited_users))
    else:
        logger.info("No invitations were sent successfully.")


def main() -> None:
    validate_configuration()
    ensure_runtime_files()

    logger.info(
        "Starting Habitica party management script: manage_members "
        "(inactive_days=%s, resting_days=%s, exempt_count=%s).",
        INACTIVE_DAYS,
        RESTING_INACTIVE_DAYS,
        len(EXEMPT_USER_IDS),
    )

    invite_queue = load_invite_queue()
    removed_members = prune_removed_members(
        load_removed_members(), window_days=REINVITE_WINDOW_DAYS
    )
    save_removed_members(removed_members)

    member_cache: dict[str, tuple[dict[str, Any] | None, int | None]] = {}

    def cached_member_fetcher(
        member_id: str,
    ) -> tuple[dict[str, Any] | None, int | None]:
        if member_id not in member_cache:
            member_cache[member_id] = get_member_profile_with_status(member_id)
        return member_cache[member_id]

    party_info = get_party_info()
    party_leader_id = extract_party_leader_id(party_info)
    is_party_leader = party_leader_id is None or party_leader_id == HABITICA_USER_ID
    if not is_party_leader:
        logger.warning(
            "Current account (%s) is not the party leader (%s). "
            "Inactive member removal and pending invite cancellation require leader permissions.",
            HABITICA_USER_ID,
            party_leader_id,
        )

    party_members = get_party_members_full()
    if not party_members:
        logger.warning("No party members fetched; aborting this run safely.")
        return

    inactive_members = get_inactive_party_members(
        party_members,
        INACTIVE_TIME_LIMIT,
        HABITICA_USER_ID,
        member_fetcher=cached_member_fetcher,
        exempt_user_ids=EXEMPT_USER_IDS,
        leader_user_id=party_leader_id,
        resting_time_limit=RESTING_INACTIVE_TIME_LIMIT,
    )
    if inactive_members:
        if is_party_leader:
            removed_count = remove_users_from_party(
                inactive_members,
                inactive_days=INACTIVE_DAYS,
                removed_members=removed_members,
            )
            if removed_count > 0:
                party_members = get_party_members_full()
        else:
            logger.warning(
                "Found %s inactive member(s), but skipping removal because the bot is not the party leader.",
                len(inactive_members),
            )

    search_and_invite_users(
        invite_queue,
        party_members,
        cached_member_fetcher,
        is_party_leader=is_party_leader,
    )
    logger.info("Habitica party management script completed successfully.")


if __name__ == "__main__":
    main()

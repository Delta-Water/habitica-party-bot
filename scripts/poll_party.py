from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import requests

try:
    from scripts.habitica_common import (
        DOCUMENTS_DIR,
        PARTY_MEMBER_LIMIT,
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
        parse_bool_env,
        parse_habitica_timestamp,
        parse_positive_int_env,
        rate_limited_request as _rate_limited_request,
        save_json_state,
        send_party_chat_message,
        send_party_invite,
        send_private_message,
        setup_logger,
        timestamp_now,
        utc_now,
        validate_credentials,
    )
    from scripts.manage_members import (
        DEFAULT_REINVITE_WINDOW_DAYS,
        calculate_available_invite_slots,
        free_capacity_for_new_invites,
        load_invite_queue,
        load_removed_members,
        merge_pending_user_ids,
        prune_removed_members,
        render_welcome_message,
        save_invite_queue,
        save_removed_members,
        update_invite_record,
    )
    from scripts.update_description import sync_party_description
except ImportError:
    from habitica_common import (
        DOCUMENTS_DIR,
        PARTY_MEMBER_LIMIT,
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
        parse_bool_env,
        parse_habitica_timestamp,
        parse_positive_int_env,
        rate_limited_request as _rate_limited_request,
        save_json_state,
        send_party_chat_message,
        send_party_invite,
        send_private_message,
        setup_logger,
        timestamp_now,
        utc_now,
        validate_credentials,
    )
    from manage_members import (
        DEFAULT_REINVITE_WINDOW_DAYS,
        calculate_available_invite_slots,
        free_capacity_for_new_invites,
        load_invite_queue,
        load_removed_members,
        merge_pending_user_ids,
        prune_removed_members,
        render_welcome_message,
        save_invite_queue,
        save_removed_members,
        update_invite_record,
    )
    from update_description import sync_party_description

QUEST_STATE_PATH = STATE_DIR / "quest_state.json"
REINVITE_STATE_PATH = STATE_DIR / "reinvite_state.json"
MEMBER_STATE_PATH = STATE_DIR / "member_state.json"

MAX_PROCESSED_MESSAGE_IDS = 200
MAX_REINVITES_PER_RUN = 5
COOLDOWN_RETENTION_DAYS = 7

logger = setup_logger("habitica_poll_party", "poll_party.log")

load_environment()
HABITICA_USER_ID = os.getenv("HABITICA_USER_ID")
HABITICA_API_KEY = os.getenv("HABITICA_API_KEY")

BOT_KEEP_IN_INN = parse_bool_env(os.getenv("HABITICA_BOT_KEEP_IN_INN"), default=True)
BOT_AUTO_REJECT_QUESTS = parse_bool_env(
    os.getenv("HABITICA_BOT_AUTO_REJECT_QUESTS"), default=True
)
DEFAULT_AUTO_FORCE_START_QUEST = False
AUTO_FORCE_START_QUEST = parse_bool_env(
    os.getenv("HABITICA_AUTO_FORCE_START_QUEST"), default=DEFAULT_AUTO_FORCE_START_QUEST
)
QUEST_TARGET_UTC_HOUR = parse_positive_int_env(
    os.getenv("HABITICA_QUEST_TARGET_UTC_HOUR"), 15
) % 24
QUEST_MIN_WAIT_HOURS = parse_positive_int_env(
    os.getenv("HABITICA_QUEST_MIN_WAIT_HOURS"), 12
)
QUEST_MAX_WAIT_HOURS = max(
    QUEST_MIN_WAIT_HOURS,
    parse_positive_int_env(os.getenv("HABITICA_QUEST_MAX_WAIT_HOURS"), 24),
)
QUEST_EARLY_START_HOURS = parse_positive_int_env(
    os.getenv("HABITICA_QUEST_EARLY_START_HOURS"), 10
)


def _parse_non_negative_int_env(raw_value: str | None, default: int) -> int:
    if raw_value is None or not raw_value.strip():
        return default
    try:
        parsed = int(raw_value.strip())
    except ValueError:
        return default
    return parsed if parsed >= 0 else default


QUEST_REMINDER_HOURS_BEFORE = _parse_non_negative_int_env(
    os.getenv("HABITICA_QUEST_REMINDER_HOURS_BEFORE"), 2
)

TEMPLATE_QUEST_REMINDER = (DOCUMENTS_DIR / "quest_reminder.md").read_text(encoding="utf-8")
TEMPLATE_QUEST_STARTED = (DOCUMENTS_DIR / "quest_started.md").read_text(encoding="utf-8")

AUTO_REINVITE_ENABLED = parse_bool_env(
    os.getenv("HABITICA_AUTO_REINVITE_ENABLED"), default=True
)
REINVITE_ALLOW_ANY = parse_bool_env(
    os.getenv("HABITICA_REINVITE_ALLOW_ANY"), default=False
)
REINVITE_WINDOW_DAYS = parse_positive_int_env(
    os.getenv("HABITICA_REINVITE_WINDOW_DAYS"), DEFAULT_REINVITE_WINDOW_DAYS
)
REINVITE_MAX_AUTO_REJOINS = parse_positive_int_env(
    os.getenv("HABITICA_MAX_AUTO_REJOINS"), 2
)
REINVITE_COOLDOWN_HOURS = parse_positive_int_env(
    os.getenv("HABITICA_REINVITE_COOLDOWN_HOURS"), 24
)

POLL_WELCOME_NEW_MEMBERS = parse_bool_env(
    os.getenv("HABITICA_POLL_WELCOME_NEW_MEMBERS"), default=True
)
POLL_UPDATE_DESCRIPTION = parse_bool_env(
    os.getenv("HABITICA_POLL_UPDATE_DESCRIPTION"), default=True
)


def compute_quest_deadline(
    first_seen_at: datetime,
    target_utc_hour: int = 15,
    min_wait_hours: int = 12,
    max_wait_hours: int = 24,
) -> datetime:
    earliest = first_seen_at + timedelta(hours=min_wait_hours)
    latest = first_seen_at + timedelta(hours=max_wait_hours)
    candidate = earliest.replace(
        hour=target_utc_hour, minute=0, second=0, microsecond=0
    )
    if candidate < earliest:
        candidate += timedelta(days=1)
    return min(candidate, latest)


def should_force_start_quest(
    quest: dict[str, Any],
    first_seen_at: datetime,
    now: datetime,
    members_full: list[dict[str, Any]] | None,
    bot_user_id: str | None,
    target_utc_hour: int = 15,
    min_wait_hours: int = 12,
    max_wait_hours: int = 24,
    early_start_hours: int = 10,
) -> tuple[bool, str]:
    if not quest.get("key") or quest.get("active"):
        return False, "not_pending"

    quest_members = quest.get("members") or {}
    if not isinstance(quest_members, dict):
        return False, "no_members"

    human_rsvps = {
        str(uid): status
        for uid, status in quest_members.items()
        if str(uid) != bot_user_id
    }
    accepted_count = sum(1 for status in human_rsvps.values() if status is True)
    if accepted_count == 0:
        return False, "no_human_accepted"

    deadline = compute_quest_deadline(
        first_seen_at,
        target_utc_hour=target_utc_hour,
        min_wait_hours=min_wait_hours,
        max_wait_hours=max_wait_hours,
    )
    if now >= deadline:
        return True, "scheduled_deadline"

    if now - first_seen_at < timedelta(hours=early_start_hours):
        return False, "waiting"

    if not members_full:
        return False, "waiting_no_member_data"

    active_today_ids: set[str] = set()
    for member in members_full:
        mid = extract_user_id(member)
        if not mid or mid == bot_user_id or mid not in human_rsvps:
            continue
        last_login = extract_last_login(member)
        if not last_login:
            continue
        try:
            if calculate_duration(last_login, now=now) <= timedelta(hours=24):
                active_today_ids.add(mid)
        except ValueError:
            continue

    pending_active_today = [
        uid for uid in active_today_ids if human_rsvps.get(uid) is None
    ]
    if not pending_active_today:
        return True, "early_start_all_active_responded"

    allowed_minority = max(1, len(active_today_ids) // 5) if len(active_today_ids) >= 3 else 0
    if len(pending_active_today) <= allowed_minority and accepted_count >= len(pending_active_today):
        return True, "early_start_minority_pending"

    return False, "waiting"


def ensure_bot_in_inn(
    headers: dict[str, str],
    quest_state: dict[str, Any],
    now: datetime,
) -> None:
    if not BOT_KEEP_IN_INN:
        return

    last_checked_raw = quest_state.get("bot_inn_checked_at")
    if last_checked_raw:
        try:
            if now - parse_habitica_timestamp(str(last_checked_raw)) < timedelta(hours=24):
                return
        except ValueError:
            pass

    response = _rate_limited_request(
        requests.get,
        "https://habitica.com/api/v3/user",
        logger,
        headers=headers,
        params={"userFields": "preferences.sleep"},
    )
    if response is None or response.status_code != 200:
        log_response_error(response, "Checking bot Inn sleep status", logger)
        return

    user_data = get_response_data(response, {}, logger)
    quest_state["bot_inn_checked_at"] = now.isoformat()
    if is_member_resting(user_data):
        return

    sleep_resp = _rate_limited_request(
        requests.post,
        "https://habitica.com/api/v3/user/sleep",
        logger,
        headers=headers,
    )
    if sleep_resp is not None and sleep_resp.status_code == 200:
        logger.info("Bot account placed into the Inn (sleep=true).")
    else:
        log_response_error(sleep_resp, "Toggling bot Inn sleep status", logger)


def reject_bot_quest_invite(headers: dict[str, str]) -> bool:
    response = _rate_limited_request(
        requests.post,
        "https://habitica.com/api/v3/groups/party/quests/reject",
        logger,
        headers=headers,
    )
    if response is not None and response.status_code == 200:
        logger.info("Bot automatically rejected pending quest invite so it does not block the party.")
        return True
    log_response_error(response, "Rejecting pending quest invite for bot", logger)
    return False


def build_pending_quest_mentions(
    quest: dict[str, Any],
    members_full: list[dict[str, Any]],
    bot_user_id: str | None,
) -> list[str]:
    quest_members = quest.get("members") or {}
    if not isinstance(quest_members, dict):
        return []

    pending_ids = {
        str(uid)
        for uid, status in quest_members.items()
        if status is None and str(uid) != bot_user_id
    }
    if not pending_ids:
        return []

    members_by_id = {
        mid: member
        for member in members_full
        if (mid := extract_user_id(member))
    }

    mentions: list[str] = []
    for uid in sorted(pending_ids):
        member = members_by_id.get(uid)
        if not member:
            continue
        handle = extract_username(member) or extract_user_name(member)
        if handle:
            mentions.append(f"@{handle}")
    return sorted(mentions, key=str.lower)


def should_send_quest_reminder(
    quest: dict[str, Any],
    first_seen_at: datetime,
    now: datetime,
    bot_user_id: str | None,
    reminder_hours_before: int = 2,
    target_utc_hour: int = 15,
    min_wait_hours: int = 12,
    max_wait_hours: int = 24,
    early_start_hours: int = 10,
) -> tuple[bool, datetime]:
    deadline = compute_quest_deadline(
        first_seen_at,
        target_utc_hour=target_utc_hour,
        min_wait_hours=min_wait_hours,
        max_wait_hours=max_wait_hours,
    )
    if reminder_hours_before <= 0 or not quest.get("key") or quest.get("active"):
        return False, deadline

    quest_members = quest.get("members") or {}
    if not isinstance(quest_members, dict):
        return False, deadline

    human_rsvps = {
        str(uid): status
        for uid, status in quest_members.items()
        if str(uid) != bot_user_id
    }
    has_accepted = any(status is True for status in human_rsvps.values())
    has_pending = any(status is None for status in human_rsvps.values())
    if not has_accepted or not has_pending:
        return False, deadline

    earliest_trigger = min(
        first_seen_at + timedelta(hours=early_start_hours),
        deadline,
    )
    reminder_at = earliest_trigger - timedelta(hours=reminder_hours_before)
    return (now >= reminder_at), deadline


def format_quest_start_reason(reason: str, early_start_hours: int = 10) -> str:
    if reason == "scheduled_deadline":
        return "scheduled start time reached"
    if reason == "early_start_all_active_responded":
        return f"open for {early_start_hours}h+ and all recently active members responded"
    if reason == "early_start_minority_pending":
        return f"open for {early_start_hours}h+ and almost all recently active members responded"
    return "automatic party rule"


def force_start_party_quest(headers: dict[str, str]) -> bool:
    response = _rate_limited_request(
        requests.post,
        "https://habitica.com/api/v3/groups/party/quests/force-start",
        logger,
        headers=headers,
    )
    if response is not None and response.status_code == 200:
        logger.info("Party quest force-started successfully.")
        return True
    log_response_error(response, "Force-starting party quest", logger)
    return False


def handle_party_quest(
    party_info: dict[str, Any],
    headers: dict[str, str],
    quest_state: dict[str, Any],
    is_party_leader: bool,
    now: datetime,
    members_loader: Callable[[], list[dict[str, Any]]],
    auto_force_start: bool | None = None,
    reminder_hours_before: int | None = None,
) -> None:
    quest = party_info.get("quest")
    if not isinstance(quest, dict) or not quest.get("key") or quest.get("active"):
        if quest_state.get("quest_key"):
            quest_state.pop("quest_key", None)
            quest_state.pop("quest_leader", None)
            quest_state.pop("first_seen_at", None)
            quest_state.pop("force_started", None)
            quest_state.pop("reminder_sent", None)
        return

    quest_key = str(quest["key"])
    quest_leader = str(quest.get("leader") or "")
    quest_members = quest.get("members") if isinstance(quest.get("members"), dict) else {}

    if (
        BOT_AUTO_REJECT_QUESTS
        and HABITICA_USER_ID
        and HABITICA_USER_ID in quest_members
        and quest_members[HABITICA_USER_ID] is None
    ):
        if reject_bot_quest_invite(headers):
            quest_members[HABITICA_USER_ID] = False

    if (
        quest_state.get("quest_key") != quest_key
        or quest_state.get("quest_leader") != quest_leader
    ):
        quest_state["quest_key"] = quest_key
        quest_state["quest_leader"] = quest_leader
        quest_state["first_seen_at"] = now.isoformat()
        quest_state["force_started"] = False
        quest_state["reminder_sent"] = False
        logger.info("Tracking new pending quest '%s' (leader=%s).", quest_key, quest_leader)

    effective_auto_start = (
        AUTO_FORCE_START_QUEST if auto_force_start is None else auto_force_start
    )
    effective_reminder_hours = (
        QUEST_REMINDER_HOURS_BEFORE
        if reminder_hours_before is None
        else reminder_hours_before
    )

    if not effective_auto_start or not is_party_leader or quest_state.get("force_started"):
        return

    try:
        first_seen_at = parse_habitica_timestamp(str(quest_state["first_seen_at"]))
    except (KeyError, ValueError):
        first_seen_at = now
        quest_state["first_seen_at"] = now.isoformat()

    members_full: list[dict[str, Any]] | None = None
    if now - first_seen_at >= timedelta(hours=QUEST_EARLY_START_HOURS):
        members_full = members_loader()

    should_start, reason = should_force_start_quest(
        quest,
        first_seen_at=first_seen_at,
        now=now,
        members_full=members_full,
        bot_user_id=HABITICA_USER_ID,
        target_utc_hour=QUEST_TARGET_UTC_HOUR,
        min_wait_hours=QUEST_MIN_WAIT_HOURS,
        max_wait_hours=QUEST_MAX_WAIT_HOURS,
        early_start_hours=QUEST_EARLY_START_HOURS,
    )
    if should_start:
        logger.info("Triggering force-start for quest '%s' (reason=%s).", quest_key, reason)
        if force_start_party_quest(headers):
            quest_state["force_started"] = True
            accepted_count = sum(
                1
                for uid, status in quest_members.items()
                if status is True and str(uid) != HABITICA_USER_ID
            )
            send_party_chat_message(
                TEMPLATE_QUEST_STARTED.format(
                    reason_text=format_quest_start_reason(reason, QUEST_EARLY_START_HOURS),
                    accepted_count=accepted_count,
                ),
                headers,
                logger,
            )
        return

    if not quest_state.get("reminder_sent"):
        send_reminder, deadline = should_send_quest_reminder(
            quest,
            first_seen_at=first_seen_at,
            now=now,
            bot_user_id=HABITICA_USER_ID,
            reminder_hours_before=effective_reminder_hours,
            target_utc_hour=QUEST_TARGET_UTC_HOUR,
            min_wait_hours=QUEST_MIN_WAIT_HOURS,
            max_wait_hours=QUEST_MAX_WAIT_HOURS,
            early_start_hours=QUEST_EARLY_START_HOURS,
        )
        if send_reminder:
            if members_full is None:
                members_full = members_loader()
            mentions = build_pending_quest_mentions(quest, members_full, HABITICA_USER_ID)
            if mentions:
                reminder_msg = TEMPLATE_QUEST_REMINDER.format(
                    mentions=" ".join(mentions),
                    deadline_str=deadline.strftime("%Y-%m-%d %H:%M UTC"),
                    early_start_hours=QUEST_EARLY_START_HOURS,
                )
                if send_party_chat_message(reminder_msg, headers, logger):
                    quest_state["reminder_sent"] = True
                    logger.info(
                        "Sent pre-start quest reminder mentioning %s pending member(s).",
                        len(mentions),
                    )


def fetch_inbox_messages(headers: dict[str, str]) -> list[dict[str, Any]] | None:
    response = _rate_limited_request(
        requests.get,
        "https://habitica.com/api/v3/inbox/messages",
        logger,
        headers=headers,
        params={"page": 0},
    )
    if response is None or response.status_code != 200:
        log_response_error(response, "Fetching inbox messages", logger)
        return None
    messages = get_response_data(response, [], logger)
    return [m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []


def mark_inbox_read(headers: dict[str, str]) -> None:
    response = _rate_limited_request(
        requests.post,
        "https://habitica.com/api/v3/user/mark-pms-read",
        logger,
        headers=headers,
    )
    if response is None or response.status_code != 200:
        log_response_error(response, "Marking inbox messages read", logger)


def extract_new_incoming_messages(
    messages: list[dict[str, Any]],
    reinvite_state: dict[str, Any],
    own_user_id: str | None,
) -> list[dict[str, Any]]:
    watermark_raw = reinvite_state.get("watermark_timestamp")
    watermark_dt = (
        parse_habitica_timestamp(str(watermark_raw)) if watermark_raw else None
    )
    processed_ids = set(reinvite_state.get("processed_message_ids") or [])

    new_incoming: list[dict[str, Any]] = []
    for msg in messages:
        msg_id = str(msg.get("id") or msg.get("_id") or "")
        sender_id = str(msg.get("uuid") or "")
        if not msg_id or not sender_id or msg.get("sent") is True:
            continue
        if own_user_id and sender_id == own_user_id:
            continue
        if msg_id in processed_ids:
            continue
        ts_raw = msg.get("timestamp")
        if ts_raw and watermark_dt is not None:
            try:
                if parse_habitica_timestamp(str(ts_raw)) <= watermark_dt:
                    continue
            except ValueError:
                pass
        new_incoming.append(msg)

    new_incoming.sort(key=lambda item: str(item.get("timestamp") or ""))
    return new_incoming


def is_user_on_cooldown(
    user_id: str,
    reinvite_state: dict[str, Any],
    now: datetime,
    cooldown_hours: int = REINVITE_COOLDOWN_HOURS,
) -> bool:
    cooldowns = reinvite_state.get("user_cooldowns") or {}
    last_raw = cooldowns.get(user_id)
    if not last_raw:
        return False
    try:
        return now - parse_habitica_timestamp(str(last_raw)) < timedelta(hours=cooldown_hours)
    except ValueError:
        return False


def prune_reinvite_state(reinvite_state: dict[str, Any], now: datetime) -> None:
    processed = list(reinvite_state.get("processed_message_ids") or [])
    if len(processed) > MAX_PROCESSED_MESSAGE_IDS:
        reinvite_state["processed_message_ids"] = processed[-MAX_PROCESSED_MESSAGE_IDS:]

    cooldowns = reinvite_state.get("user_cooldowns") or {}
    cutoff = now - timedelta(days=COOLDOWN_RETENTION_DAYS)
    cleaned: dict[str, str] = {}
    for uid, ts_raw in cooldowns.items():
        try:
            if parse_habitica_timestamp(str(ts_raw)) >= cutoff:
                cleaned[uid] = str(ts_raw)
        except ValueError:
            continue
    reinvite_state["user_cooldowns"] = cleaned


def check_reinvite_eligibility(
    sender_id: str,
    removed_members: dict[str, dict[str, Any]],
    allow_any: bool = REINVITE_ALLOW_ANY,
    max_auto_rejoins: int = REINVITE_MAX_AUTO_REJOINS,
) -> tuple[str, dict[str, Any] | None]:
    record = removed_members.get(sender_id)
    if record is not None:
        rejoin_count = int(record.get("rejoin_count", 0))
        if rejoin_count >= max_auto_rejoins:
            return "limit_reached", record
        return "eligible", record

    if allow_any:
        return "eligible", None

    return "not_allowed", None


def handle_inbox_reinvites(
    headers: dict[str, str],
    is_party_leader: bool,
    now: datetime,
    members_loader: Callable[[], list[dict[str, Any]]],
) -> None:
    if not AUTO_REINVITE_ENABLED:
        return

    messages = fetch_inbox_messages(headers)
    if messages is None:
        return

    if not REINVITE_STATE_PATH.exists():
        newest_ts = max(
            (str(m["timestamp"]) for m in messages if m.get("timestamp")),
            default=now.isoformat(),
        )
        initial_state = {
            "watermark_timestamp": max(newest_ts, now.isoformat()),
            "processed_message_ids": [
                str(m.get("id") or m.get("_id"))
                for m in messages[:MAX_PROCESSED_MESSAGE_IDS]
                if m.get("id") or m.get("_id")
            ],
            "user_cooldowns": {},
        }
        save_json_state(REINVITE_STATE_PATH, initial_state)
        logger.info(
            "Initialized reinvite inbox watermark at %s (%s historical messages skipped).",
            initial_state["watermark_timestamp"],
            len(initial_state["processed_message_ids"]),
        )
        return

    reinvite_state = load_json_state(
        REINVITE_STATE_PATH,
        {
            "watermark_timestamp": now.isoformat(),
            "processed_message_ids": [],
            "user_cooldowns": {},
        },
        logger,
    )
    new_incoming = extract_new_incoming_messages(messages, reinvite_state, HABITICA_USER_ID)
    if not new_incoming:
        return

    removed_members = prune_removed_members(
        load_removed_members(), window_days=REINVITE_WINDOW_DAYS, now=now
    )
    save_removed_members(removed_members)

    processed_ids: list[str] = list(reinvite_state.get("processed_message_ids") or [])
    cooldowns: dict[str, str] = dict(reinvite_state.get("user_cooldowns") or {})

    # Deduplicate by sender while marking all new message IDs processed
    senders_to_handle: list[dict[str, str]] = []
    seen_senders: set[str] = set()
    latest_ts = str(reinvite_state.get("watermark_timestamp") or now.isoformat())

    for msg in new_incoming:
        msg_id = str(msg.get("id") or msg.get("_id"))
        sender_id = str(msg.get("uuid"))
        sender_name = str(msg.get("user") or msg.get("username") or sender_id)
        ts_raw = str(msg.get("timestamp") or now.isoformat())

        processed_ids.append(msg_id)
        if ts_raw > latest_ts:
            latest_ts = ts_raw

        if sender_id not in seen_senders:
            seen_senders.add(sender_id)
            senders_to_handle.append({"id": sender_id, "name": sender_name})

    party_members: list[dict[str, Any]] | None = None
    member_ids: set[str] | None = None
    api_pending_ids: set[str] | None = None
    invite_queue: list[dict[str, Any]] | None = None
    handled_count = 0

    for sender in senders_to_handle:
        if handled_count >= MAX_REINVITES_PER_RUN:
            logger.warning(
                "Reached per-run reinvite cap (%s); remaining senders will be handled on next cycle.",
                MAX_REINVITES_PER_RUN,
            )
            break

        sender_id = sender["id"]
        sender_name = sender["name"]

        if is_user_on_cooldown(sender_id, {"user_cooldowns": cooldowns}, now):
            logger.debug("Skipping sender %s due to active reinvite cooldown.", sender_id)
            continue

        eligibility, removed_record = check_reinvite_eligibility(
            sender_id,
            removed_members,
            allow_any=REINVITE_ALLOW_ANY,
            max_auto_rejoins=REINVITE_MAX_AUTO_REJOINS,
        )
        if eligibility == "not_allowed":
            logger.debug(
                "Ignoring PM from %s (%s): not in recent removed-members allowlist.",
                sender_name,
                sender_id,
            )
            continue

        handled_count += 1
        cooldowns[sender_id] = now.isoformat()

        if eligibility == "limit_reached":
            send_private_message(
                sender_id,
                f"Hi {sender_name}, you have reached the automatic rejoin limit ({REINVITE_MAX_AUTO_REJOINS}). "
                "Please reach out directly to a party member if you'd like to rejoin.",
                headers,
                logger,
            )
            continue

        if party_members is None:
            party_members = members_loader()
            member_ids = {
                mid for m in party_members if (mid := extract_user_id(m))
            }
            invites, invites_ok = fetch_current_party_invites(headers, logger)
            if not invites_ok:
                logger.warning("Aborting reinvite processing because fetching party invites failed.")
                break
            api_pending_ids = {inv["id"] for inv in invites}
            invite_queue = load_invite_queue()

        assert member_ids is not None and api_pending_ids is not None and invite_queue is not None

        if sender_id in member_ids:
            send_private_message(
                sender_id,
                f"Hi {sender_name}, you are already in the party!",
                headers,
                logger,
            )
            continue

        if sender_id in api_pending_ids:
            send_private_message(
                sender_id,
                f"Hi {sender_name}, a party invitation is already waiting in your Habitica party invites!",
                headers,
                logger,
            )
            continue

        profile, status_code = fetch_member_profile_with_status(sender_id, headers, logger)
        if status_code == 404 or profile is None:
            continue

        if profile.get("party", {}).get("_id"):
            send_private_message(
                sender_id,
                f"Hi {sender_name}, it looks like you are currently in another party. "
                "Please leave your current party first, then send me any message again.",
                headers,
                logger,
            )
            continue

        if len(member_ids) >= PARTY_MEMBER_LIMIT:
            send_private_message(
                sender_id,
                f"Hi {sender_name}, our party is currently full ({len(member_ids)}/{PARTY_MEMBER_LIMIT}). "
                "Please try messaging me again later when a spot opens up!",
                headers,
                logger,
            )
            continue

        effective_pending_ids = merge_pending_user_ids(api_pending_ids, invite_queue)
        available_slots = calculate_available_invite_slots(
            len(member_ids), len(effective_pending_ids)
        )
        if available_slots == 0 and is_party_leader:
            available_slots = free_capacity_for_new_invites(
                invite_queue,
                len(member_ids),
                effective_pending_ids,
                skip_sources={"reinvite"},
            )

        if available_slots == 0:
            send_private_message(
                sender_id,
                f"Hi {sender_name}, our pending invitation queue is temporarily full. "
                "Please message me again later!",
                headers,
                logger,
            )
            continue

        if send_party_invite(sender_id, sender_name, headers, logger):
            api_pending_ids.add(sender_id)
            update_invite_record(
                invite_queue,
                sender_id,
                sender_name,
                "pending",
                "Re-invited automatically via PM request.",
                source="reinvite",
            )
            save_invite_queue(invite_queue)

            if removed_record is not None:
                removed_record["rejoin_count"] = int(removed_record.get("rejoin_count", 0)) + 1
                removed_record["last_reinvite_at"] = now.isoformat()
                save_removed_members(removed_members)

            send_private_message(
                sender_id,
                f"Welcome back, {sender_name}! A fresh party invitation has been sent to you — check your Party tab to accept it.",
                headers,
                logger,
            )

    reinvite_state["watermark_timestamp"] = latest_ts
    reinvite_state["processed_message_ids"] = processed_ids
    reinvite_state["user_cooldowns"] = cooldowns
    prune_reinvite_state(reinvite_state, now)
    save_json_state(REINVITE_STATE_PATH, reinvite_state)
    mark_inbox_read(headers)


def detect_newly_joined_members(
    members_full: list[dict[str, Any]],
    known_member_ids: set[str],
    invite_queue: list[dict[str, Any]],
    bot_user_id: str | None,
    is_first_run: bool = False,
) -> tuple[list[dict[str, str]], list[str]]:
    current_ids: list[str] = []
    pending_queue_ids = {
        str(record["user_id"])
        for record in invite_queue
        if record.get("status") == "pending" and record.get("user_id")
    }

    newly_joined: list[dict[str, str]] = []
    for member in members_full:
        mid = extract_user_id(member)
        if not mid:
            continue
        current_ids.append(mid)
        if bot_user_id and mid == bot_user_id:
            continue

        if is_first_run:
            is_new = mid in pending_queue_ids
        else:
            is_new = mid not in known_member_ids

        if is_new:
            newly_joined.append(
                {
                    "id": mid,
                    "name": extract_user_name(member, mid),
                    "username": extract_username(member),
                }
            )

    newly_joined.sort(key=lambda item: item["name"].lower())
    return newly_joined, sorted(set(current_ids))


def handle_member_welcomes(
    headers: dict[str, str],
    now: datetime,
    members_loader: Callable[[], list[dict[str, Any]]],
    bot_user_id: str | None = HABITICA_USER_ID,
) -> list[dict[str, str]]:
    if not POLL_WELCOME_NEW_MEMBERS:
        return []

    members_full = members_loader()
    if not members_full:
        return []

    is_first_run = not MEMBER_STATE_PATH.exists()
    member_state = load_json_state(MEMBER_STATE_PATH, {}, logger)
    known_ids = (
        {str(uid) for uid in member_state.get("known_member_ids", []) if uid}
        if isinstance(member_state, dict)
        else set()
    )

    invite_queue = load_invite_queue()
    newly_joined, current_ids = detect_newly_joined_members(
        members_full,
        known_member_ids=known_ids,
        invite_queue=invite_queue,
        bot_user_id=bot_user_id,
        is_first_run=is_first_run,
    )

    if newly_joined:
        queue_changed = False
        for user in newly_joined:
            existing = next(
                (item for item in invite_queue if item.get("user_id") == user["id"]),
                None,
            )
            if existing is not None and existing.get("status") != "joined":
                update_invite_record(
                    invite_queue,
                    user["id"],
                    user["name"],
                    "joined",
                    "User joined the current party (welcomed via poll).",
                )
                queue_changed = True
        if queue_changed:
            save_invite_queue(invite_queue)

        if send_party_chat_message(render_welcome_message(newly_joined), headers, logger):
            logger.info("Welcomed %s newly joined member(s).", len(newly_joined))

    save_json_state(
        MEMBER_STATE_PATH,
        {
            "known_member_ids": current_ids,
            "updated_at": now.isoformat(),
        },
    )
    return newly_joined


def main() -> None:
    validate_credentials(HABITICA_USER_ID, HABITICA_API_KEY)
    headers = build_habitica_headers(HABITICA_USER_ID, HABITICA_API_KEY)
    now = utc_now()

    quest_state = load_json_state(QUEST_STATE_PATH, {}, logger)
    if not isinstance(quest_state, dict):
        quest_state = {}

    ensure_bot_in_inn(headers, quest_state, now)

    party_info = fetch_party_info(headers, logger)
    if party_info is None:
        save_json_state(QUEST_STATE_PATH, quest_state)
        logger.warning("Could not fetch party info during poll cycle.")
        return

    party_leader_id = extract_party_leader_id(party_info)
    is_party_leader = party_leader_id is None or party_leader_id == HABITICA_USER_ID

    members_cache: list[dict[str, Any]] | None = None

    def load_members_once() -> list[dict[str, Any]]:
        nonlocal members_cache
        if members_cache is None:
            members_cache = fetch_party_members_full(headers, logger)
        return members_cache

    handle_party_quest(
        party_info,
        headers=headers,
        quest_state=quest_state,
        is_party_leader=is_party_leader,
        now=now,
        members_loader=load_members_once,
    )
    save_json_state(QUEST_STATE_PATH, quest_state)

    handle_member_welcomes(
        headers=headers,
        now=now,
        members_loader=load_members_once,
        bot_user_id=HABITICA_USER_ID,
    )

    if POLL_UPDATE_DESCRIPTION:
        sync_party_description(
            headers=headers,
            own_user_id=HABITICA_USER_ID,
            party_info=party_info,
            members_full=load_members_once(),
            now=now,
        )

    handle_inbox_reinvites(
        headers=headers,
        is_party_leader=is_party_leader,
        now=now,
        members_loader=load_members_once,
    )


if __name__ == "__main__":
    main()

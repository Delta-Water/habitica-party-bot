from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any, Callable

import requests

try:
    from scripts.habitica_common import (
        DOCUMENTS_DIR,
        STATE_DIR,
        build_habitica_headers,
        calculate_duration,
        extract_last_login,
        extract_party_leader_id,
        extract_user_id,
        extract_user_name,
        fetch_party_info,
        fetch_party_members_full,
        get_json_response,
        is_member_resting,
        load_environment,
        load_json_state,
        log_response_error,
        parse_bool_env,
        rate_limited_request as _rate_limited_request,
        save_json_state,
        setup_logger,
        utc_now,
        validate_credentials,
    )
except ImportError:
    from habitica_common import (
        DOCUMENTS_DIR,
        STATE_DIR,
        build_habitica_headers,
        calculate_duration,
        extract_last_login,
        extract_party_leader_id,
        extract_user_id,
        extract_user_name,
        fetch_party_info,
        fetch_party_members_full,
        get_json_response,
        is_member_resting,
        load_environment,
        load_json_state,
        log_response_error,
        parse_bool_env,
        rate_limited_request as _rate_limited_request,
        save_json_state,
        setup_logger,
        utc_now,
        validate_credentials,
    )

logger = setup_logger("habitica_update_description", "update_description.log")

load_environment()
HABITICA_USER_ID = os.getenv("HABITICA_USER_ID")
HABITICA_API_KEY = os.getenv("HABITICA_API_KEY")
HIDE_BOT_IN_DESCRIPTION = parse_bool_env(
    os.getenv("HABITICA_HIDE_BOT_IN_DESCRIPTION"), default=True
)

BRIEF_DESCRIPTION_PATH = DOCUMENTS_DIR / "brief_description.md"
DAILY_QUOTE_CACHE_PATH = STATE_DIR / "daily_quote.json"
FALLBACK_QUOTE_CONTENT = "Existence precedes essence — make today count."
FALLBACK_QUOTE_TRANSLATION = "存在先于本质，认真度过今天。"


def rate_limited_request(method: Any, url: str, **kwargs: Any) -> requests.Response | None:
    return _rate_limited_request(method, url, logger, **kwargs)


def get_daily_sentence() -> dict[str, Any]:
    url = "https://sentence.iciba.com/?c=dailysentence&m=getTodaySentence"
    response = rate_limited_request(requests.get, url)
    if response is not None and response.status_code == 200:
        return get_json_response(response, logger)

    log_response_error(response, "Fetching daily sentence", logger)
    return {}


def get_cached_daily_quote(
    now: datetime | None = None,
    fetcher: Callable[[], dict[str, Any]] = get_daily_sentence,
) -> tuple[str, str]:
    current = now if now is not None else utc_now()
    today_key = current.strftime("%Y-%m-%d")

    cached = load_json_state(DAILY_QUOTE_CACHE_PATH, {}, logger)
    if (
        isinstance(cached, dict)
        and cached.get("date") == today_key
        and cached.get("content")
    ):
        return str(cached["content"]), str(cached.get("translation") or "")

    daily_sentence = fetcher()
    content, translation = resolve_daily_quote(daily_sentence)
    if daily_sentence.get("content"):
        save_json_state(
            DAILY_QUOTE_CACHE_PATH,
            {
                "date": today_key,
                "content": content,
                "translation": translation,
            },
        )
    return content, translation


def build_party_activity_data(
    members: list[dict[str, Any]],
    own_user_id: str | None = HABITICA_USER_ID,
    hide_bot: bool = HIDE_BOT_IN_DESCRIPTION,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = []
    for member in members:
        member_id = extract_user_id(member)
        if not member_id:
            continue
        if hide_bot and own_user_id and member_id == own_user_id:
            continue

        last_login = extract_last_login(member)
        if not last_login:
            logger.warning(
                "Skipping member %s in description because last login timestamp is missing.",
                member_id,
            )
            continue

        duration = calculate_duration(last_login, now=now)
        data.append(
            {
                "name": extract_user_name(member, member_id),
                "last_login": last_login,
                "duration": duration,
                "since_last_login": format_duration(duration),
                "resting": is_member_resting(member),
            }
        )
    return data


def get_habitica_party_data(
    headers: dict[str, str],
    own_user_id: str | None = HABITICA_USER_ID,
    hide_bot: bool = HIDE_BOT_IN_DESCRIPTION,
) -> list[dict[str, Any]]:
    members = fetch_party_members_full(headers, logger)
    return build_party_activity_data(
        members, own_user_id=own_user_id, hide_bot=hide_bot
    )


def format_duration(duration: timedelta) -> str:
    total_seconds = max(0, int(duration.total_seconds()))
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, _ = divmod(remainder, 60)

    time_parts: list[str] = []
    if days:
        time_parts.append(f"{days}d")
    if hours:
        time_parts.append(f"{hours}h")
    if minutes:
        time_parts.append(f"{minutes}m")

    return " ".join(time_parts) if time_parts else "just now"


def format_member_activity_line(index: int, item: dict[str, Any]) -> str:
    suffix = " (Resting)" if item.get("resting") else ""
    return f"{index}. {item['name']}: {item['since_last_login']}{suffix}"


def format_current_time(now: datetime | None = None) -> str:
    current = now if now is not None else utc_now()
    return current.strftime("%Y-%m-%d %H:%M UTC")


def resolve_daily_quote(daily_sentence: dict[str, Any]) -> tuple[str, str]:
    content = str(daily_sentence.get("content") or "").strip()
    translation = str(daily_sentence.get("note") or "").strip()
    if not content and not translation:
        return FALLBACK_QUOTE_CONTENT, FALLBACK_QUOTE_TRANSLATION
    return content or FALLBACK_QUOTE_CONTENT, translation


def render_party_description(
    content: str, translation: str, members_str: str, time_str: str
) -> str:
    template = BRIEF_DESCRIPTION_PATH.read_text(encoding="utf-8")
    rendered = template.format(
        content=content,
        translation=translation,
        members_str=members_str,
        time_str=time_str,
    )
    if not translation:
        rendered = rendered.replace("\n\n> \n", "\n")
    return rendered


def update_party_description(
    content: str,
    translation: str,
    members_str: str,
    time_str: str,
    headers: dict[str, str],
    current_description: str | None = None,
) -> bool:
    url = "https://habitica.com/api/v3/groups/party"
    try:
        description = render_party_description(
            content, translation, members_str, time_str
        )
        if current_description is not None and current_description == description:
            logger.debug("Party description unchanged; skipping PUT request.")
            return True

        response = rate_limited_request(
            requests.put,
            url,
            headers=headers,
            json={"description": description},
        )
        if response is not None and response.status_code == 200:
            logger.info("Party description updated successfully.")
            return True
        if response is not None and response.status_code in (401, 403):
            logger.warning(
                "Updating party description requires party leader permission (status=%s).",
                response.status_code,
            )
            return False
        log_response_error(response, "Updating party description", logger)
        return False
    except Exception as exc:
        logger.error("An error occurred while updating the party description: %s", exc)
        return False


def sync_party_description(
    headers: dict[str, str],
    own_user_id: str | None = HABITICA_USER_ID,
    party_info: dict[str, Any] | None = None,
    members_full: list[dict[str, Any]] | None = None,
    hide_bot: bool = HIDE_BOT_IN_DESCRIPTION,
    now: datetime | None = None,
) -> bool:
    info = party_info if party_info is not None else fetch_party_info(headers, logger)
    party_leader_id = extract_party_leader_id(info)
    if party_leader_id and own_user_id and party_leader_id != own_user_id:
        logger.warning(
            "Current account (%s) is not the party leader (%s). "
            "Skipping party description update because Habitica requires leader permission.",
            own_user_id,
            party_leader_id,
        )
        return False

    current = now if now is not None else utc_now()
    content, translation = get_cached_daily_quote(now=current)

    raw_members = (
        members_full
        if members_full is not None
        else fetch_party_members_full(headers, logger)
    )
    members_list = sorted(
        build_party_activity_data(
            raw_members, own_user_id=own_user_id, hide_bot=hide_bot, now=current
        ),
        key=lambda item: item["duration"],
    )
    if not members_list:
        logger.warning("No member activity data fetched; skipping description update.")
        return False

    members_str = "\n\n".join(
        format_member_activity_line(index + 1, item)
        for index, item in enumerate(members_list)
    )
    time_str = format_current_time(current)
    current_desc = info.get("description") if isinstance(info, dict) else None

    return update_party_description(
        content,
        translation,
        members_str,
        time_str,
        headers,
        current_description=str(current_desc) if isinstance(current_desc, str) else None,
    )


def main() -> None:
    validate_credentials(HABITICA_USER_ID, HABITICA_API_KEY)
    logger.info("Starting Habitica party management script: update_description.")
    headers = build_habitica_headers(HABITICA_USER_ID, HABITICA_API_KEY)
    sync_party_description(headers, own_user_id=HABITICA_USER_ID)


if __name__ == "__main__":
    main()

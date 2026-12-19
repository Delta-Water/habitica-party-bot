from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from scripts.habitica_common import (
    extract_last_login,
    extract_party_leader_id,
    extract_username,
    is_member_resting,
    parse_bool_env,
    parse_habitica_timestamp,
    parse_positive_int_env,
    parse_retry_after_seconds,
    parse_user_id_set,
    rate_limited_request,
    sanitize_headers,
)
from scripts.manage_members import (
    TEMPLATE_MESSAGE,
    TEMPLATE_NEW,
    TEMPLATE_REMOVE,
    TEMPLATE_WELCOME,
    calculate_available_invite_slots,
    filter_invitable_candidates,
    free_capacity_for_new_invites,
    get_inactive_party_members,
    get_pending_invite_queue_records,
    member_ids_for_activity_check,
    merge_pending_user_ids,
    prune_removed_members,
    reconcile_invite_queue,
    render_welcome_message,
)
from scripts.poll_party import (
    DEFAULT_AUTO_FORCE_START_QUEST,
    build_pending_quest_mentions,
    check_reinvite_eligibility,
    compute_quest_deadline,
    detect_newly_joined_members,
    extract_new_incoming_messages,
    format_quest_start_reason,
    handle_party_quest,
    is_user_on_cooldown,
    should_force_start_quest,
    should_send_quest_reminder,
)
from scripts.update_description import (
    FALLBACK_QUOTE_CONTENT,
    FALLBACK_QUOTE_TRANSLATION,
    format_duration,
    format_member_activity_line,
    get_cached_daily_quote,
    render_party_description,
    resolve_daily_quote,
)


class ManageMembersTests(unittest.TestCase):
    def test_member_ids_for_activity_check_excludes_self_exempt_and_leader(self) -> None:
        party_members = [
            {"id": "bot-user", "name": "Leaf (robot)"},
            {"id": "owner-user", "name": "Owner"},
            {"id": "leader-user", "name": "Leader"},
            {"id": "other-user", "name": "Other"},
        ]

        result = member_ids_for_activity_check(
            party_members,
            own_user_id="bot-user",
            exempt_user_ids={"owner-user"},
            leader_user_id="leader-user",
        )

        self.assertEqual(result, ["other-user"])

    def test_inactive_check_respects_resting_in_inn_grace_period(self) -> None:
        now = datetime(2026, 12, 16, 0, 0, 0, tzinfo=timezone.utc)
        days_40_ago = (now - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
        days_70_ago = (now - timedelta(days=70)).strftime("%Y-%m-%dT%H:%M:%SZ")

        members = [
            {
                "id": "awake-40d",
                "profile": {"name": "Awake"},
                "preferences": {"sleep": False},
                "auth": {"timestamps": {"updated": days_40_ago}},
            },
            {
                "id": "resting-40d",
                "profile": {"name": "RestingOK"},
                "preferences": {"sleep": True},
                "auth": {"timestamps": {"updated": days_40_ago}},
            },
            {
                "id": "resting-70d",
                "profile": {"name": "RestingLong"},
                "preferences": {"sleep": True},
                "auth": {"timestamps": {"updated": days_70_ago}},
            },
        ]

        with patch("scripts.habitica_common.utc_now", return_value=now):
            inactive = get_inactive_party_members(
                members,
                time_limit=timedelta(days=30),
                own_user_id="bot-user",
                resting_time_limit=timedelta(days=60),
            )

        self.assertEqual([u["id"] for u in inactive], ["awake-40d", "resting-70d"])
        self.assertEqual(inactive[0]["threshold_days"], 30)
        self.assertEqual(inactive[1]["threshold_days"], 60)

    def test_calculate_available_invite_slots_respects_both_limits(self) -> None:
        self.assertEqual(calculate_available_invite_slots(30, 0), 0)
        self.assertEqual(calculate_available_invite_slots(20, 8), 2)
        self.assertEqual(calculate_available_invite_slots(25, 5), 0)

    def test_merge_pending_user_ids_includes_tracked_pending_users(self) -> None:
        invite_queue = [
            {"user_id": "tracked-user", "status": "pending", "invited_at": "2026-03-27T00:00:00+00:00"},
            {"user_id": "done-user", "status": "cancelled", "invited_at": "2026-03-26T00:00:00+00:00"},
        ]

        result = merge_pending_user_ids({"api-user"}, invite_queue)

        self.assertEqual(result, {"api-user", "tracked-user"})

    def test_get_pending_invite_queue_records_returns_oldest_first(self) -> None:
        invite_queue = [
            {"user_id": "new-user", "status": "pending", "invited_at": "2026-03-28T00:00:00+00:00"},
            {"user_id": "old-user", "status": "pending", "invited_at": "2026-03-27T00:00:00+00:00"},
            {"user_id": "done-user", "status": "cancelled", "invited_at": "2026-03-26T00:00:00+00:00"},
        ]

        result = get_pending_invite_queue_records(invite_queue)

        self.assertEqual([record["user_id"] for record in result], ["old-user", "new-user"])

    def test_reconcile_invite_queue_returns_newly_joined_and_resolves_stale(self) -> None:
        invite_queue = [
            {
                "user_id": "joined-user",
                "name": "Newbie",
                "status": "pending",
                "invited_at": "2026-12-10T00:00:00+00:00",
            },
            {
                "user_id": "deleted-user",
                "name": "Ghost",
                "status": "pending",
                "invited_at": "2026-05-03T00:00:00+00:00",
            },
            {
                "user_id": "declined-user",
                "name": "Declined",
                "status": "pending",
                "invited_at": "2026-05-05T00:00:00+00:00",
            },
            {
                "user_id": "other-party-user",
                "name": "Elsewhere",
                "status": "pending",
                "invited_at": "2026-05-06T00:00:00+00:00",
            },
            {
                "user_id": "still-pending",
                "name": "Active Invite",
                "status": "pending",
                "invited_at": "2026-11-05T00:00:00+00:00",
            },
        ]

        def member_fetcher(user_id: str):
            if user_id == "deleted-user":
                return None, 404
            if user_id == "other-party-user":
                return {"profile": {"name": "Elsewhere"}, "party": {"_id": "p2"}}, 200
            return {"profile": {"name": "Declined"}, "party": {}}, 200

        newly_joined = reconcile_invite_queue(
            invite_queue,
            member_ids={"joined-user"},
            api_pending_ids={"still-pending"},
            member_fetcher=member_fetcher,
            api_invites_ok=True,
        )

        self.assertEqual(newly_joined, [{"id": "joined-user", "name": "Newbie"}])
        statuses = {record["user_id"]: record["status"] for record in invite_queue}
        self.assertEqual(statuses["joined-user"], "joined")
        self.assertEqual(statuses["deleted-user"], "user_not_found")
        self.assertEqual(statuses["declined-user"], "expired")
        self.assertEqual(statuses["other-party-user"], "joined_other_party")
        self.assertEqual(statuses["still-pending"], "pending")

    def test_reconcile_invite_queue_keeps_pending_when_api_invites_failed(self) -> None:
        invite_queue = [
            {
                "user_id": "maybe-pending",
                "name": "Maybe",
                "status": "pending",
                "invited_at": "2026-11-05T00:00:00+00:00",
            }
        ]

        reconcile_invite_queue(
            invite_queue,
            member_ids=set(),
            api_pending_ids=set(),
            member_fetcher=lambda _: ({"profile": {"name": "Maybe"}, "party": {}}, 200),
            api_invites_ok=False,
        )

        self.assertEqual(invite_queue[0]["status"], "pending")

    def test_free_capacity_skips_error_and_protected_sources(self) -> None:
        invite_queue = [
            {"user_id": "u0", "name": "Err", "status": "pending", "invited_at": "2026-05-01T00:00:00+00:00", "source": "lfp"},
            {"user_id": "u1", "name": "Rejoin", "status": "pending", "invited_at": "2026-05-02T00:00:00+00:00", "source": "reinvite"},
            {"user_id": "u2", "name": "Cold", "status": "pending", "invited_at": "2026-05-03T00:00:00+00:00", "source": "lfp"},
        ] + [
            {"user_id": f"u{i}", "name": f"User {i}", "status": "pending", "invited_at": f"2026-05-{i + 1:02d}T00:00:00+00:00", "source": "lfp"}
            for i in range(3, 10)
        ]
        effective_pending_ids = {f"u{i}" for i in range(10)}
        attempted: list[str] = []

        def fake_remover(user_id: str, _name: str) -> str:
            attempted.append(user_id)
            return "error" if user_id == "u0" else "cancelled"

        with patch("scripts.manage_members.save_invite_queue"):
            slots = free_capacity_for_new_invites(
                invite_queue,
                member_count=6,
                effective_pending_ids=effective_pending_ids,
                remover=fake_remover,
                skip_sources={"reinvite"},
            )

        self.assertEqual(slots, 1)
        self.assertEqual(attempted, ["u0", "u2"])

    def test_prune_removed_members_enforces_ttl(self) -> None:
        now = datetime(2026, 12, 16, 0, 0, 0, tzinfo=timezone.utc)
        records = {
            "recent": {"removed_at": (now - timedelta(days=30)).isoformat(), "rejoin_count": 0},
            "expired": {"removed_at": (now - timedelta(days=200)).isoformat(), "rejoin_count": 0},
        }
        pruned = prune_removed_members(records, window_days=180, now=now)
        self.assertEqual(list(pruned.keys()), ["recent"])

    def test_filter_invitable_candidates_skips_self_members_pending_and_duplicates(self) -> None:
        candidates = [
            {"id": "self-user", "name": "Self"},
            {"id": "member-user", "name": "Member"},
            {"id": "pending-user", "name": "Pending"},
            {"id": "fresh-user", "name": "Fresh"},
            {"id": "fresh-user", "name": "Fresh Duplicate"},
        ]

        result = filter_invitable_candidates(
            candidates,
            "self-user",
            {"member-user"},
            {"pending-user"},
        )

        self.assertEqual(result, [{"id": "fresh-user", "name": "Fresh"}])


class PollPartyTests(unittest.TestCase):
    def test_auto_force_start_quest_defaults_to_disabled(self) -> None:
        self.assertFalse(DEFAULT_AUTO_FORCE_START_QUEST)
        self.assertFalse(parse_bool_env(None, default=DEFAULT_AUTO_FORCE_START_QUEST))

    def test_compute_quest_deadline_respects_min_and_max_wait(self) -> None:
        # Invited at 14:30 UTC -> 15:00 UTC same day is too soon (<12h), so next day 15:00 UTC capped at +24h (14:30)
        seen_late = datetime(2026, 12, 16, 14, 30, 0, tzinfo=timezone.utc)
        deadline_late = compute_quest_deadline(seen_late, target_utc_hour=15, min_wait_hours=12, max_wait_hours=24)
        self.assertEqual(deadline_late, datetime(2026, 12, 17, 14, 30, 0, tzinfo=timezone.utc))

        # Invited at 01:00 UTC -> +12h is 13:00 UTC, next 15:00 UTC is same day 15:00 UTC
        seen_early = datetime(2026, 12, 16, 1, 0, 0, tzinfo=timezone.utc)
        deadline_early = compute_quest_deadline(seen_early, target_utc_hour=15, min_wait_hours=12, max_wait_hours=24)
        self.assertEqual(deadline_early, datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc))

    def test_should_force_start_quest_early_start_and_waiting(self) -> None:
        first_seen = datetime(2026, 12, 16, 0, 0, 0, tzinfo=timezone.utc)
        now = datetime(2026, 12, 16, 11, 0, 0, tzinfo=timezone.utc)
        recent_ts = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old_ts = (now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")

        quest = {
            "key": "boss1",
            "active": False,
            "members": {
                "bot": False,
                "m1": True,
                "m2": True,
                "m3": True,
                "m4": None,  # active today, minority (1 of 4)
                "m5": None,  # inactive today
            },
        }
        members_full = [
            {"id": "bot", "auth": {"timestamps": {"updated": recent_ts}}},
            {"id": "m1", "auth": {"timestamps": {"updated": recent_ts}}},
            {"id": "m2", "auth": {"timestamps": {"updated": recent_ts}}},
            {"id": "m3", "auth": {"timestamps": {"updated": recent_ts}}},
            {"id": "m4", "auth": {"timestamps": {"updated": recent_ts}}},
            {"id": "m5", "auth": {"timestamps": {"updated": old_ts}}},
        ]

        should_start, reason = should_force_start_quest(
            quest, first_seen, now, members_full, bot_user_id="bot"
        )
        self.assertTrue(should_start)
        self.assertEqual(reason, "early_start_minority_pending")

        # Too early (<10h): should wait
        too_early = datetime(2026, 12, 16, 5, 0, 0, tzinfo=timezone.utc)
        should_start_early, _ = should_force_start_quest(
            quest, first_seen, too_early, members_full, bot_user_id="bot"
        )
        self.assertFalse(should_start_early)

    def test_quest_reminder_mentions_and_timing(self) -> None:
        first_seen = datetime(2026, 12, 16, 0, 0, 0, tzinfo=timezone.utc)
        quest = {
            "key": "boss1",
            "active": False,
            "members": {
                "bot": False,
                "m1": True,
                "m2": None,
                "m3": None,
                "m4": False,
            },
        }
        members_full = [
            {"id": "bot", "profile": {"name": "Bot"}, "auth": {"local": {"username": "bot_user"}}},
            {"id": "m1", "profile": {"name": "Alice"}, "auth": {"local": {"username": "alice_u"}}},
            {"id": "m2", "profile": {"name": "Bob Display"}, "auth": {"local": {"username": "bob_handle"}}},
            {"id": "m3", "profile": {"name": "Cara"}, "auth": {"local": {"username": "cara_u"}}},
            {"id": "m4", "profile": {"name": "Dan"}, "auth": {"local": {"username": "dan_u"}}},
        ]

        mentions = build_pending_quest_mentions(quest, members_full, bot_user_id="bot")
        self.assertEqual(mentions, ["@bob_handle", "@cara_u"])
        self.assertEqual(extract_username(members_full[2]), "bob_handle")

        # 7h after invite (< 10h - 2h = 8h): too early for reminder
        send_7h, _ = should_send_quest_reminder(
            quest, first_seen, datetime(2026, 12, 16, 7, 0, 0, tzinfo=timezone.utc), "bot", reminder_hours_before=2
        )
        self.assertFalse(send_7h)

        # 8h after invite (== 10h - 2h): send reminder
        send_8h, deadline = should_send_quest_reminder(
            quest, first_seen, datetime(2026, 12, 16, 8, 0, 0, tzinfo=timezone.utc), "bot", reminder_hours_before=2
        )
        self.assertTrue(send_8h)
        self.assertEqual(deadline, datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc))

        # Disabled when reminder_hours_before == 0
        send_disabled, _ = should_send_quest_reminder(
            quest, first_seen, datetime(2026, 12, 16, 9, 0, 0, tzinfo=timezone.utc), "bot", reminder_hours_before=0
        )
        self.assertFalse(send_disabled)

    def test_handle_party_quest_sends_reminder_once_and_start_notice(self) -> None:
        first_seen = datetime(2026, 12, 16, 0, 0, 0, tzinfo=timezone.utc)
        at_8h = datetime(2026, 12, 16, 8, 30, 0, tzinfo=timezone.utc)
        at_15h = datetime(2026, 12, 16, 15, 5, 0, tzinfo=timezone.utc)

        party_info = {
            "quest": {
                "key": "boss1",
                "leader": "m1",
                "active": False,
                "members": {"bot": False, "m1": True, "m2": None},
            }
        }
        members_full = [
            {"id": "bot", "profile": {"name": "Bot"}, "auth": {"local": {"username": "bot_u"}}},
            {"id": "m1", "profile": {"name": "Alice"}, "auth": {"local": {"username": "alice_u"}}},
            {"id": "m2", "profile": {"name": "Bob"}, "auth": {"local": {"username": "bob_u"}}},
        ]
        quest_state = {
            "quest_key": "boss1",
            "quest_leader": "m1",
            "first_seen_at": first_seen.isoformat(),
            "force_started": False,
            "reminder_sent": False,
        }
        sent_messages: list[str] = []

        def fake_chat(msg: str, _headers: dict, _logger: object) -> bool:
            sent_messages.append(msg)
            return True

        with (
            patch("scripts.poll_party.HABITICA_USER_ID", "bot"),
            patch("scripts.poll_party.send_party_chat_message", side_effect=fake_chat),
            patch("scripts.poll_party.force_start_party_quest", return_value=True) as mock_force,
        ):
            # At 8.5h: sends reminder mentioning @bob_u once
            handle_party_quest(
                party_info, {}, quest_state, True, at_8h, lambda: members_full,
                auto_force_start=True, reminder_hours_before=2,
            )
            self.assertEqual(len(sent_messages), 1)
            self.assertIn("@bob_u", sent_messages[0])
            self.assertTrue(quest_state["reminder_sent"])
            mock_force.assert_not_called()

            # Repeat poll at 8.5h: does not resend reminder
            handle_party_quest(
                party_info, {}, quest_state, True, at_8h, lambda: members_full,
                auto_force_start=True, reminder_hours_before=2,
            )
            self.assertEqual(len(sent_messages), 1)

            # At 15:05 UTC: force-starts and sends quest started notice
            handle_party_quest(
                party_info, {}, quest_state, True, at_15h, lambda: members_full,
                auto_force_start=True, reminder_hours_before=2,
            )
            mock_force.assert_called_once()
            self.assertTrue(quest_state["force_started"])
            self.assertEqual(len(sent_messages), 2)
            self.assertIn("Quest Started", sent_messages[1])
            self.assertIn(format_quest_start_reason("scheduled_deadline"), sent_messages[1])

    def test_reinvite_eligibility_cooldown_and_watermark(self) -> None:
        removed = {
            "u-ok": {"rejoin_count": 1},
            "u-capped": {"rejoin_count": 2},
        }
        self.assertEqual(check_reinvite_eligibility("u-ok", removed, allow_any=False, max_auto_rejoins=2)[0], "eligible")
        self.assertEqual(check_reinvite_eligibility("u-capped", removed, allow_any=False, max_auto_rejoins=2)[0], "limit_reached")
        self.assertEqual(check_reinvite_eligibility("stranger", removed, allow_any=False, max_auto_rejoins=2)[0], "not_allowed")
        self.assertEqual(check_reinvite_eligibility("stranger", removed, allow_any=True, max_auto_rejoins=2)[0], "eligible")

        now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        state = {
            "watermark_timestamp": "2026-12-16T10:00:00+00:00",
            "processed_message_ids": ["seen-msg"],
            "user_cooldowns": {"u-cool": "2026-12-16T06:00:00+00:00"},
        }
        self.assertTrue(is_user_on_cooldown("u-cool", state, now, cooldown_hours=24))
        self.assertFalse(is_user_on_cooldown("u-fresh", state, now, cooldown_hours=24))

        messages = [
            {"id": "old-msg", "uuid": "u1", "sent": False, "timestamp": "2026-12-16T09:00:00Z"},
            {"id": "seen-msg", "uuid": "u2", "sent": False, "timestamp": "2026-12-16T11:00:00Z"},
            {"id": "sent-by-bot", "uuid": "u3", "sent": True, "timestamp": "2026-12-16T11:30:00Z"},
            {"id": "fresh-msg", "uuid": "u4", "sent": False, "timestamp": "2026-12-16T11:45:00Z"},
        ]
        incoming = extract_new_incoming_messages(messages, state, own_user_id="bot")
        self.assertEqual([m["id"] for m in incoming], ["fresh-msg"])

    def test_detect_newly_joined_members_first_run_and_subsequent(self) -> None:
        members_full = [
            {"id": "bot", "profile": {"name": "Bot"}, "auth": {"local": {"username": "bot_u"}}},
            {"id": "vet", "profile": {"name": "Veteran"}, "auth": {"local": {"username": "vet_u"}}},
            {"id": "new1", "profile": {"name": "Drax"}, "auth": {"local": {"username": "sumeets"}}},
        ]
        invite_queue = [{"user_id": "new1", "status": "pending"}]

        # First run: only welcomes pending queue joiner, not veterans
        first_new, all_ids = detect_newly_joined_members(
            members_full, known_member_ids=set(), invite_queue=invite_queue, bot_user_id="bot", is_first_run=True
        )
        self.assertEqual([u["id"] for u in first_new], ["new1"])
        self.assertEqual(first_new[0]["username"], "sumeets")
        self.assertEqual(all_ids, ["bot", "new1", "vet"])

        # Subsequent run: detects manually invited newcomer not in invite_queue
        members_later = members_full + [
            {"id": "manual", "profile": {"name": "Guest"}, "auth": {"local": {"username": "guest_u"}}}
        ]
        later_new, _ = detect_newly_joined_members(
            members_later, known_member_ids=set(all_ids), invite_queue=[], bot_user_id="bot", is_first_run=False
        )
        self.assertEqual([u["id"] for u in later_new], ["manual"])
        welcome_text = render_welcome_message(later_new)
        self.assertIn("@guest_u", welcome_text)

    def test_daily_quote_cache_fetches_once_per_utc_day(self) -> None:
        day1 = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)
        day1_later = datetime(2026, 12, 19, 22, 0, 0, tzinfo=timezone.utc)
        day2 = datetime(2026, 12, 20, 0, 15, 0, tzinfo=timezone.utc)
        calls = 0

        def fake_fetch() -> dict:
            nonlocal calls
            calls += 1
            return {"content": f"Quote {calls}", "note": f"译文 {calls}"}

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "daily_quote.json"
            with patch("scripts.update_description.DAILY_QUOTE_CACHE_PATH", cache_path):
                q1 = get_cached_daily_quote(now=day1, fetcher=fake_fetch)
                q2 = get_cached_daily_quote(now=day1_later, fetcher=fake_fetch)
                q3 = get_cached_daily_quote(now=day2, fetcher=fake_fetch)

        self.assertEqual(q1, ("Quote 1", "译文 1"))
        self.assertEqual(q2, ("Quote 1", "译文 1"))
        self.assertEqual(q3, ("Quote 2", "译文 2"))
        self.assertEqual(calls, 2)


class CommonAndTemplateTests(unittest.TestCase):
    def test_sanitize_headers_redacts_sensitive_fields(self) -> None:
        sanitized = sanitize_headers(
            {
                "Content-Type": "application/json",
                "Set-Cookie": "connect:sess=secret",
                "x-api-key": "my-secret",
            }
        )
        self.assertEqual(sanitized["Content-Type"], "application/json")
        self.assertEqual(sanitized["Set-Cookie"], "<redacted>")
        self.assertEqual(sanitized["x-api-key"], "<redacted>")

    def test_rate_limited_request_retries_on_429(self) -> None:
        resp_429 = MagicMock(status_code=429, headers={"Retry-After": "3"})
        resp_200 = MagicMock(status_code=200, headers={"X-RateLimit-Remaining": "25"})
        fake_method = MagicMock(side_effect=[resp_429, resp_200])
        fake_method.__name__ = "get"
        sleeps: list[float] = []

        result = rate_limited_request(
            fake_method,
            "https://habitica.com/api/v3/groups/party",
            MagicMock(),
            sleep_fn=sleeps.append,
        )
        self.assertIs(result, resp_200)
        self.assertIn(3.0, sleeps)
        self.assertEqual(parse_retry_after_seconds({"Retry-After": "120"}), 65.0)

    def test_env_parsers_and_extractors(self) -> None:
        self.assertEqual(parse_user_id_set(" id1, id2 ; id3 "), {"id1", "id2", "id3"})
        self.assertEqual(parse_positive_int_env("30", 10), 30)
        self.assertEqual(parse_positive_int_env("-5", 30), 30)
        self.assertTrue(parse_bool_env("true", False))
        self.assertFalse(parse_bool_env("0", True))
        self.assertEqual(extract_party_leader_id({"leader": {"_id": "abc"}}), "abc")
        self.assertEqual(extract_party_leader_id({"leader": "xyz"}), "xyz")
        self.assertTrue(is_member_resting({"preferences": {"sleep": True}}))
        self.assertEqual(
            extract_last_login({"auth": {"timestamps": {"updated": "2026-12-16T00:00:00Z"}}}),
            "2026-12-16T00:00:00Z",
        )

    def test_timestamp_duration_and_resting_display(self) -> None:
        dt_ms = parse_habitica_timestamp("2026-12-16T00:00:00.123Z")
        dt_no_ms = parse_habitica_timestamp("2026-12-16T00:00:00Z")
        self.assertEqual(dt_ms.year, 2026)
        self.assertEqual(dt_no_ms.year, 2026)
        self.assertEqual(format_duration(timedelta(days=2, hours=3, minutes=5)), "2d 3h 5m")
        self.assertEqual(format_duration(timedelta(seconds=10)), "just now")
        self.assertEqual(
            format_member_activity_line(1, {"name": "Alice", "since_last_login": "2d", "resting": True}),
            "1. Alice: 2d (Resting)",
        )

    def test_templates_and_quote_fallback(self) -> None:
        self.assertEqual(
            resolve_daily_quote({}),
            (FALLBACK_QUOTE_CONTENT, FALLBACK_QUOTE_TRANSLATION),
        )
        rendered_desc = render_party_description(
            "Hello", "你好", "1. Alice: just now", "2026-12-16 00:00 UTC"
        )
        self.assertIn("Delta-Water/habitica-party-bot/blob/main/documents/party_description.md", rendered_desc)
        self.assertNotIn("Powered by", rendered_desc)
        self.assertNotIn("x.com/", rendered_desc)

        rendered_new = TEMPLATE_NEW.format(list_str="- Alice")
        self.assertNotIn("Powered by", rendered_new)

        rendered_welcome = TEMPLATE_WELCOME.format(list_str="- Alice")
        self.assertIn("Delta-Water/habitica-party-bot/blob/main/documents/party_description.md", rendered_welcome)

        rendered_remove = TEMPLATE_REMOVE.format(name="Bob", id="123", inactive_days=30)
        self.assertIn("30 days", rendered_remove)

        rendered_pm = TEMPLATE_MESSAGE.format(name="Bob", inactive_days=30)
        self.assertIn("30 days", rendered_pm)
        self.assertIn("private message", rendered_pm.lower())


if __name__ == "__main__":
    unittest.main()

<div align="center">

[简体中文](/README.md)

</div>

# Habitica Party Bot

Lightweight Python automation for managing a Habitica party: member activity checks with Resting-in-the-Inn grace periods, invite queue reconciliation and recruiting, bounded self-service PM re-invitations for removed members, bot quest-blocking prevention & auto quest force-start, and daily party description updates.

## Key Features

- **Batched API & Rate-Limit Compliance**: Fetches all party members' activity and Inn sleep status in one request (`includeAllPublicFields=true`) with throttling and `429 Retry-After` backoff.
- **Inactivity Cleanup with Triple Protection**: Defaults to `30` days (`60` days while resting in the Inn) and always excludes the bot itself, the current party leader, and IDs listed in `HABITICA_EXEMPT_USER_IDS`.
- **Invite Queue Reconciliation & Recruiting**: Tracks invitations in `state/invite_queue.json`, resolves joined (with a welcome message), joined-other-party, deleted-account (`404`), and declined/expired invites, and invites eligible `looking-for-party` players safely within party limits.
- **Bounded Self-Service PM Auto-Reinvite**: Polls `GET /api/v3/inbox/messages` so previously removed members can send any PM to receive a fresh invite automatically—protected by first-run inbox watermarking, a 180-day allowlist window, max auto-rejoin cap (`2`), 24h per-user cooldown, other-party checks, and capacity guards.
- **Quest Automation & Bot Hygiene**: Keeps the bot resting in the Inn, auto-rejects pending quest invites for the bot so it never stalls quests, and optionally force-starts quests on schedule (e.g., `15:00 UTC` deadline or 10h early-start once today's active members have responded).
- **Daily Description Updates & Sanitized Logging**: Renders the daily quote (with fallback) and human-only member activity board (marking `(Resting)`), with rotating logs that redact sensitive HTTP headers.

## Quick Start

1. **Install dependencies** (Python 3.10+ recommended)

   ```bash
   pip install -r requirements.txt
   ```

2. **Configure environment variables**

   Copy `.env.example` to `.env` in the repository root:

   ```env
   HABITICA_USER_ID=your-bot-user-id
   HABITICA_API_KEY=your-bot-api-key
   HABITICA_INACTIVE_DAYS=30
   HABITICA_RESTING_INACTIVE_DAYS=60
   HABITICA_EXEMPT_USER_IDS=protected-user-id-1,protected-user-id-2
   ```

   > **Leader Permission Note**: Habitica requires **party leader** permission to edit the party description, remove members, cancel pending invites, and force-start quests. Transfer leadership to the bot account and list your personal user ID in `HABITICA_EXEMPT_USER_IDS`.

3. **Recommended Schedule**

   - **Daily** (e.g. `00:00 UTC`): `python start.py` (`manage_members.py` + `update_description.py`)
   - **Every 15 minutes**: `python scripts/poll_party.py` (bot Inn/quest hygiene, auto quest force-start, PM auto-reinvite; only 2 GET requests when idle)

4. **Run Tests**

   ```bash
   python -m unittest discover -s tests -v
   ```

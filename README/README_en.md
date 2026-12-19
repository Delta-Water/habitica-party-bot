<div align="center">

[简体中文](/README.md)

</div>

# Habitica Party Bot

Lightweight Python automation for managing a Habitica party: member activity checks with Resting-in-the-Inn grace periods, invite queue reconciliation and recruiting, bounded self-service PM re-invitations for removed members, bot quest-blocking prevention & auto quest force-start, and daily party description updates.

## Key Features

- **Batched API & Rate-Limit Compliance**: Fetches all party members' activity and Inn sleep status in one request (`includeAllPublicFields=true`) with throttling and `429 Retry-After` backoff.
- **Inactivity Cleanup with Triple Protection**: Defaults to `30` days (`60` days while **Pause Damage / Rest in the Inn** is enabled) and always excludes the bot itself, the current party leader, and IDs listed in `HABITICA_EXEMPT_USER_IDS`.
- **Invite Queue Reconciliation & Recruiting**: Tracks invitations in `state/invite_queue.json`, resolves joined (with a welcome message), joined-other-party, deleted-account (`404`), and declined/expired invites, and invites eligible `looking-for-party` players safely within party limits.
- **Bounded Self-Service PM Auto-Reinvite**: Polls `GET /api/v3/inbox/messages` so previously removed members can send any PM to receive a fresh invite automatically—protected by first-run inbox watermarking, a 180-day allowlist window, max auto-rejoin cap (`2`), 24h per-user cooldown, other-party checks, and capacity guards.
- **Bot Quest Hygiene (Optional Auto Force-Start & Notices)**: Keeps the bot resting in the Inn and auto-rejects pending quest invites for the bot so it never stalls quests. Automatic quest force-start (`HABITICA_AUTO_FORCE_START_QUEST`) is disabled by default; when enabled, the bot sends a pre-start `@username` reminder to unresponded members and posts a brief party chat notice when force-starting.
- **15-Minute Welcome & Party Description Refresh**: Reuses a single batched member fetch every 15 minutes to welcome any newly joined member (bot-invited or manually invited) with an `@username` mention and refresh the human-only Member Activity board (marking `(Resting)`), while caching the daily quote once per UTC day.

## Resting in the Inn (Pause Damage)

Habitica's former **Rest in the Inn** feature is now labeled **Pause Damage** in the UI, backed by `preferences.sleep` in the API:

- **How members enable it**: Go to **Settings → Site → Pause Damage** in Habitica web/app (API endpoint: `POST /api/v3/user/sleep`). Missed Dailies will not deal self-damage or boss damage to the party while enabled.
- **Bot behavior**:
  - The bot keeps itself sleeping via `HABITICA_BOT_KEEP_IN_INN=true`.
  - Sleeping members receive the extended `HABITICA_RESTING_INACTIVE_DAYS=60` grace period (set to `30` to disable) and are marked `(Resting)` in the Member Activity board.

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
   - **Every 15 minutes**: `python scripts/poll_party.py` (new member welcomes, party description activity refresh, bot Inn/quest hygiene, PM auto-reinvite, and optional auto quest force-start; only 4 Habitica requests when idle)

4. **Run Tests**

   ```bash
   python -m unittest discover -s tests -v
   ```

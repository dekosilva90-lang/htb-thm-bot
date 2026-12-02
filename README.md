# HTB + THM Discord Progress Bot

A Python Discord bot (`discord.py` 2.x, `app_commands`) that tracks Hack The Box
and TryHackMe progress **without HTB/THM API keys**. It reads public profile
pages with `requests` + `beautifulsoup4`, caches every result in SQLite for ten
minutes, and degrades gracefully when a platform only serves data through
JavaScript.

## Commands

| Command | Description |
| --- | --- |
| `/htb login <url-or-id>` | Validate and link either a new `profile.hackthebox.com/profile/<uuid>` URL or a numeric Labs ID/URL. Reply is ephemeral. |
| `/thm login <username>` | Validate and link a TryHackMe profile. Reply is ephemeral. |
| `/stats` | HTB and THM embeds: Experience level/XP/badges or Labs rank/points/owns, plus THM rank, rooms and badges. Unlinked platforms show **not linked**. |
| `/leaderboard` | Combined score: `HTB points/XP + THM level × 100`, with 🥇🥈🥉 for the top three. |
| `/unlink <platform>` | Remove an `htb` or `thm` link. Reply is ephemeral. |

Colors: HTB `#1EC07B`, THM `#9FEF00`. Progress bars use `▓` and `░`.

## Setup

1. **Python 3.10+** is recommended (tested on Python 3.14).
2. Create and activate a virtual environment, then install the pinned
   dependencies:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
3. Create a Discord application at <https://discord.com/developers/applications>:
   - Add a **Bot**.
   - Copy the bot token.
   - No privileged intents are required. Slash commands do not need the
     Message Content intent.
4. Enable Developer Mode in Discord, right-click your server, and copy the
   **Server ID**.
5. Create `.env` from the example and fill in **only** these two values:
   ```bash
   cp .env.example .env
   ```
   ```dotenv
   DISCORD_TOKEN=your_bot_token_here
   GUILD_ID=your_guild_id_here
   ```
6. Invite the bot to your server with both scopes:
   - `bot`
   - `applications.commands`

   It needs **Send Messages** and **Embed Links** permissions.
7. Start the bot:
   ```bash
   python main.py
   ```
   Commands are synced to `GUILD_ID` immediately on startup.

### Verify commands without connecting

Useful for CI or before putting a token in `.env`:

```bash
python main.py --check
```

This loads the cog, prints every slash command, and serialises the exact
`tree.sync()` payload. It does not contact Discord.

## How it works

### Scraping

- `scraper.py` uses a realistic desktop Chrome `User-Agent`, normal HTML
  headers, a timeout and limited retries. Only public pages are requested.
- **HTB** (two public profile formats):
  - New Experience profiles:
    `/htb login https://profile.hackthebox.com/profile/<uuid>`.
    The bot reads the same public JSON routes the page calls:
    `/api/v1/public/profile/<uuid>`,
    `/api/experience/v1/account/<account_id>` and
    `/api/v1/public/profile/<uuid>/badges/<labs|academy>`.
    It shows Experience level, total XP, level progress, weekly streak and
    awarded badges. These routes need no key, cookie or login.
  - Numeric Labs profiles: `/htb login 12345` and
    `/htb login https://app.hackthebox.com/users/12345` both work.
    Stats come from `labs.hackthebox.com/api/v4/profile/<id>`, which adds Labs
    rank, points, ownership % and machine owns.
  - HTB does **not** expose an unauthenticated username-to-ID lookup, so a
    plain username is rejected with instructions instead of being stored as a
    broken link.
  - The `__NEXT_DATA__` / embedded-state HTML parser remains in `scraper.py`
    for future server-rendered HTB payloads and for tests.
- **THM** (`https://tryhackme.com/p/<username>`):
  - Parses embedded `self.__next_f` RSC payload and JSON script tags.
  - The live THM page keeps the numbers out of the server-rendered payload, so
    the bot falls back to the same unauthenticated public JSON endpoint the
    profile page calls (`/api/v2/public-profile`). No key or login is used.
- **No bypassing**: there are no HTB/THM API keys, no cookies, no headless
  browsers, no CAPTCHA/challenge solving and no attempt to get past a login
  wall or Cloudflare challenge. If a site blocks plain requests, the bot says
  `couldn't fetch stats right now, try again later`.

### Caching

`stats_cache` stores the result of every scrape for **10 minutes**:

```sql
CREATE TABLE stats_cache (
    platform   TEXT NOT NULL,
    username   TEXT NOT NULL,
    data_json  TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    PRIMARY KEY (platform, username)
);
```

A per-user `asyncio.Lock` prevents concurrent duplicate fetches. Failed and
not-found results are cached too, so the same profile is never scraped more
than once per ten minutes even when the site is down. This is intentionally
conservative and polite.

Linked users live in:

```sql
CREATE TABLE users (
    discord_id   INTEGER PRIMARY KEY,
    htb_username TEXT,
    thm_username TEXT,
    created_at   TEXT NOT NULL
);
```

The database is created automatically at `data/bot.db`.

## Limitations and manual fallback

### HTB

HTB currently exposes two public profile formats, and they expose different
statistics:

| URL format | What the bot can show |
| --- | --- |
| `https://profile.hackthebox.com/profile/<uuid>` | Experience level, total XP, level progress, weekly streak and awarded badges. |
| `https://app.hackthebox.com/users/<numeric-id>` | Labs rank, points, ownership % and machine owns. |

Paste either URL into `/htb login`:

```text
/htb login https://profile.hackthebox.com/profile/019f5bbd-340b-73bf-bb43-7d82e9dfc6f5
/htb login https://app.hackthebox.com/users/12345
```

The new Experience profile URL does **not** expose Labs rank/points/owns, so
the embed explicitly marks those as unavailable. To show those Labs numbers,
link the numeric Labs URL instead. You can find it by logging in to
<https://app.hackthebox.com>, opening your profile, and copying the number from
the URL.

HTB has no public username-to-ID resolver: the API rejects usernames, the
search/rankings routes require authentication, and the web profile is a
client-rendered SPA. A plain username such as `/htb login 0xdf` is therefore
rejected with instructions. This is deliberate: accepting it would save a link
that can never produce stats. The database stores the resolved UUID or numeric
ID, and the embed links back to the matching public profile page.

HTB's Labs API reports `points: 0` for some legacy accounts even when they own
many machines. The numeric embed therefore also shows machine owns and rank,
which are not affected by that quirk. Experience profiles use total XP in the
leaderboard instead of Labs points.

If you prefer to link directly in SQLite, store either the UUID or the numeric
ID:

```bash
sqlite3 data/bot.db <<'SQL'
INSERT INTO users (discord_id, htb_username, created_at)
VALUES (
    123456789012345678,
    '019f5bbd-340b-73bf-bb43-7d82e9dfc6f5',
    datetime('now')
)
ON CONFLICT(discord_id) DO UPDATE SET htb_username = excluded.htb_username;
SQL
```

### TryHackMe

THM may return a challenge or JavaScript-only response. The bot first tries the
page payload and then the public JSON endpoint. If validation becomes
unreliable because THM changes or blocks the endpoint, **do not** add a
headless browser or challenge solver. Instead, trust the username manually:

```bash
sqlite3 data/bot.db <<'SQL'
INSERT INTO users (discord_id, thm_username, created_at)
VALUES (123456789012345678, 'your_thm_username', datetime('now'))
ON CONFLICT(discord_id) DO UPDATE SET thm_username = excluded.thm_username;
SQL
```

Replace the Discord ID and username. The next `/stats` call will try to fetch
the profile (and cache the result for ten minutes).

Private THM profiles may not expose all fields.

#### CTF completion

THM does **not** expose per-room completion or CTF status through its
unauthenticated public profile API (its room/completion endpoints require
authentication). As a result, the `ctf_complete` field is always `None` for
THM profiles, and the `/stats` embed shows:

```
CTF — (THM does not expose per-room CTF completion publicly)
```

If you want to manually mark a CTF as complete, update the SQLite row directly
(the bot reads `ctf_complete` from the cached profile data, so this would need
a scraper change to honor a manual flag). The safest approach is to treat the
CTF field as informational only until THM exposes it publicly.

## Project structure

```text
.
├── main.py              # bot startup, guild sync, --check mode
├── config.py            # env loading, colors, TTL, URLs
├── db.py                # SQLite users + stats_cache
├── scraper.py           # HTB/THM fetching, parsing, caching
├── cogs/
│   └── commands.py      # all slash commands and embeds
├── tests/
│   ├── test_commands.py
│   └── test_scraper.py
├── requirements.txt
├── .env.example
└── README.md
```

## Tests

```bash
python -m unittest discover -s tests -v
```

The suite covers `__NEXT_DATA__` and RSC parsing, percent normalisation, HTB
numeric/UUID URL parsing, HTB Labs and Experience normalisation, badge counting,
cache hits/expiry including cached failures, database linking/unlinking,
command tree payloads, embed colors, progress bars and username validation.

## Troubleshooting

- **`Synced 5 commands` but nothing appears**: make sure the bot was invited
  with the `applications.commands` scope, then restart it. Guild commands appear
  immediately; global commands can take longer.
- **`LoginFailure`**: the token in `.env` is wrong or was regenerated.
- **`couldn't fetch stats right now`**: the platform blocked/changed the public
  page. The failure is cached for ten minutes by design, so retry after that.
- **Sync returns 403**: the bot lacks the `applications.commands` scope.
- **Permission errors on `data/`**: run the bot as a user that can write to the
  project directory.

Never commit `.env`. If a token is exposed, regenerate it in the Discord
Developer Portal.

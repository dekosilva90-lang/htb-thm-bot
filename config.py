"""Configuration for the HTB / THM progress bot.

Only Discord credentials belong in .env. Everything else lives here so the
deployment surface stays small.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent

# --- Discord ---------------------------------------------------------------
DISCORD_TOKEN: str = os.getenv("DISCORD_TOKEN", "").strip()
try:
    GUILD_ID: int = int(os.getenv("GUILD_ID", "0") or "0")
except ValueError:
    GUILD_ID = 0

# --- Storage ---------------------------------------------------------------
DB_PATH: Path = BASE_DIR / "data" / "bot.db"

# --- Scraping --------------------------------------------------------------
# Public profile pages only. No API keys, cookies, login walls or challenge
# solving are used anywhere in this project.
# HTB has two public profile surfaces:
#  * labs.hackthebox.com/api/v4/profile/<numeric id> returns Labs rank,
#    points, ownership and machine owns.
#  * profile.hackthebox.com/profile/<uuid> is the newer Experience profile.
#    Its public JSON routes expose level, XP, streaks and badges, but not the
#    Labs rank/points/owns.
HTB_PROFILE_URL = "https://app.hackthebox.com/public/users/{username}"
HTB_PUBLIC_PROFILE_API = "https://labs.hackthebox.com/api/v4/profile/{user_id}"
HTB_EXPERIENCE_PROFILE_URL = "https://profile.hackthebox.com/profile/{profile_id}"
HTB_EXPERIENCE_PROFILE_API = (
    "https://profile.hackthebox.com/api/v1/public/profile/{profile_id}"
)
HTB_EXPERIENCE_ACCOUNT_API = (
    "https://profile.hackthebox.com/api/experience/v1/account/{account_id}"
)
HTB_EXPERIENCE_BADGES_API = (
    "https://profile.hackthebox.com/api/v1/public/profile/{profile_id}/badges/{category}"
)
THM_PROFILE_URL = "https://tryhackme.com/p/{username}"
# This is the same public endpoint the THM profile page calls. It requires no
# authentication and is only used when the page itself is JS-only.
THM_PUBLIC_PROFILE_API = "https://tryhackme.com/api/v2/public-profile"

CACHE_TTL_SECONDS = 10 * 60  # 10 minutes, per requirements

REQUEST_TIMEOUT = (10, 25)  # (connect, read) seconds
MAX_USERNAME_LENGTH = 64

# --- Presentation ----------------------------------------------------------
HTB_COLOR = 0x1EC07B
THM_COLOR = 0x9FEF00
LEADERBOARD_COLOR = 0xF1C40F

FETCH_ERROR_MESSAGE = "couldn't fetch stats right now, try again later"

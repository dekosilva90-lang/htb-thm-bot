"""Slash commands for the HTB / THM progress bot."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

import config
import db
import scraper

logger = logging.getLogger(__name__)

_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PLATFORM_LABELS = {"htb": "Hack The Box", "thm": "TryHackMe"}
_PLATFORM_LOGIN_HINT = {
    "htb": "`/htb login <id-or-profile-url>`",
    "thm": "`/thm login <username>`",
}
_MEDALS = ("🥇", "🥈", "🥉")

_HTB_ID_HELP = (
    "❌ HTB doesn't provide a public username lookup, so I can't turn a "
    "username into a profile by itself.\n\n"
    "Paste your **full HTB profile URL** instead:\n"
    "• New profile: "
    "`/htb login https://profile.hackthebox.com/profile/<uuid>`\n"
    "• Labs profile: `/htb login https://app.hackthebox.com/users/12345`\n\n"
    "The new URL shows Experience level, XP and badges. The numeric Labs URL "
    "also shows rank, points and machine owns."
)


def _valid_username(username: str) -> str | None:
    username = username.strip()
    if not username:
        return "Username cannot be empty."
    if len(username) > config.MAX_USERNAME_LENGTH:
        return f"Username must be {config.MAX_USERNAME_LENGTH} characters or fewer."
    if username in {".", ".."} or "/" in username or "\\" in username:
        return "That username contains invalid characters."
    if not _USERNAME_RE.match(username):
        return "Use only letters, numbers, dots, hyphens and underscores."
    return None


def _progress_bar(percentage: float | None, length: int = 10) -> str:
    if percentage is None:
        return "░" * length
    value = max(0.0, min(100.0, float(percentage)))
    filled = int(round(value / 100.0 * length))
    if value > 0 and filled == 0:
        filled = 1
    return "▓" * filled + "░" * (length - filled)


def _format_number(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value)


def _format_percent(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.1f}%"
    except (TypeError, ValueError):
        return str(value)


def _safe_http_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if value.startswith("https://") or value.startswith("http://"):
        return value
    return None


def _platform_embed(
    platform: str,
    *,
    profile: dict[str, Any] | None = None,
    result: scraper.ProfileResult | None = None,
    username: str | None = None,
) -> discord.Embed:
    label = _PLATFORM_LABELS[platform]
    color = config.HTB_COLOR if platform == "htb" else config.THM_COLOR
    embed = discord.Embed(title=label, color=color)

    hint = _PLATFORM_LOGIN_HINT[platform]
    if profile is None:
        if username is None:
            embed.description = (
                "not linked\n"
                f"Use {hint} to link your {label} profile."
            )
        elif result is not None and result.valid is False:
            if result.error == "htb_id_required":
                embed.description = result.message or config.FETCH_ERROR_MESSAGE
            else:
                embed.description = (
                    f"Profile `{username}` could not be found.\n"
                    f"Use {hint} to link a different profile."
                )
        else:
            embed.description = config.FETCH_ERROR_MESSAGE
            embed.add_field(name="Linked profile", value=f"`{username}`", inline=False)
        embed.set_footer(text="Data is cached for 10 minutes.")
        return embed

    display_name = profile.get("display_name") or profile.get("username") or username or label
    embed.set_author(name=str(display_name))
    url = _safe_http_url(profile.get("url"))
    if url:
        embed.url = url
    avatar = _safe_http_url(profile.get("avatar"))
    if avatar:
        embed.set_thumbnail(url=avatar)

    if platform == "htb":
        is_experience = (
            profile.get("profile_kind") == "experience"
            or profile.get("points_kind") == "xp"
        )
        if is_experience:
            embed.add_field(
                name="Rank",
                value=str(profile.get("level_title") or profile.get("rank") or "—"),
                inline=True,
            )
            level_value = _format_number(profile.get("level"))
            if profile.get("level_grade"):
                level_value += f" · Grade {profile['level_grade']}"
            embed.add_field(name="Level", value=level_value, inline=True)
            embed.add_field(
                name="Total XP",
                value=_format_number(
                    profile.get("experience_points") or profile.get("points")
                ),
                inline=True,
            )
            embed.add_field(
                name="Badges",
                value=_format_number(profile.get("badges")),
                inline=True,
            )
            progress = profile.get("level_progress_pct")
            embed.add_field(
                name="Level progress",
                value=f"`{_progress_bar(progress)}` {_format_percent(progress)}",
                inline=False,
            )
            streak = _format_number(profile.get("streak"))
            if profile.get("max_streak") is not None:
                streak += f" (best {_format_number(profile['max_streak'])})"
            embed.add_field(name="Weekly streak", value=streak, inline=True)
            embed.add_field(
                name="Labs rank / points",
                value="Not exposed by the new profile URL",
                inline=False,
            )
        else:
            rank = profile.get("rank") or "—"
            ranking = profile.get("ranking")
            if ranking is not None:
                rank = f"{rank}\nGlobal #{_format_number(ranking)}"
            embed.add_field(name="Rank", value=str(rank), inline=True)
            embed.add_field(
                name="Level",
                value=_format_number(profile.get("level")),
                inline=True,
            )
            embed.add_field(
                name="Points",
                value=_format_number(profile.get("points")),
                inline=True,
            )

            ownership = profile.get("ownership_pct")
            embed.add_field(
                name="Ownership",
                value=f"`{_progress_bar(ownership)}` {_format_percent(ownership)}",
                inline=False,
            )
            user_owns = profile.get("user_owns")
            system_owns = profile.get("system_owns")
            if user_owns is not None or system_owns is not None:
                embed.add_field(
                    name="Machines owned",
                    value=(
                        f"User: **{_format_number(user_owns)}** · "
                        f"System: **{_format_number(system_owns)}**"
                    ),
                    inline=False,
                )
    else:
        embed.add_field(name="Rank", value=str(profile.get("rank") or "—"), inline=True)
        embed.add_field(name="Level", value=_format_number(profile.get("level")), inline=True)
        embed.add_field(
            name="Completed rooms",
            value=_format_number(profile.get("completed_rooms")),
            inline=True,
        )
        embed.add_field(name="Badges", value=_format_number(profile.get("badges")), inline=True)
        embed.add_field(name="Points", value=_format_number(profile.get("points")), inline=True)
        embed.add_field(
            name="Streak",
            value=_format_number(profile.get("streak")),
            inline=True,
        )

        ctf = profile.get("ctf_complete")
        if ctf is True:
            ctf_value = "✅ Completed"
        elif ctf is False:
            ctf_value = "❌ Not completed"
        else:
            ctf_value = "— (THM does not expose per-room CTF completion publicly)"
        embed.add_field(name="CTF", value=ctf_value, inline=True)

        top_percentage = profile.get("top_percentage")
        if top_percentage is not None:
            percentile = max(0.0, min(100.0, 100.0 - float(top_percentage)))
            embed.add_field(
                name="Rank percentile",
                value=f"`{_progress_bar(percentile)}` Top {_format_number(top_percentage)}%",
                inline=False,
            )

    if result is not None and result.fetched_at:
        embed.set_footer(
            text=f"Public profile · cached 10 min · updated <t:{int(result.fetched_at)}:R>"
        )
    else:
        embed.set_footer(text="Public profile · cached 10 minutes")
    return embed


class Commands(commands.Cog):
    htb = app_commands.Group(name="htb", description="Hack The Box commands")
    thm = app_commands.Group(name="thm", description="TryHackMe commands")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ------------------------------------------------------------------ login
    @htb.command(name="login", description="Link your Hack The Box public profile")
    @app_commands.describe(
        username="Full HTB profile URL (or a numeric Labs profile ID)"
    )
    async def htb_login(self, interaction: discord.Interaction, username: str) -> None:
        await self._login(interaction, "htb", username)

    @thm.command(name="login", description="Link your TryHackMe public profile")
    @app_commands.describe(username="Your TryHackMe username")
    async def thm_login(self, interaction: discord.Interaction, username: str) -> None:
        await self._login(interaction, "thm", username)

    async def _login(
        self,
        interaction: discord.Interaction,
        platform: str,
        username: str,
    ) -> None:
        username = username.strip()

        if platform == "htb":
            # HTB has no unauthenticated username resolver. Accept an ID or
            # any profile URL and store the canonical numeric ID.
            htb_id = scraper.parse_htb_identifier(username)
            if htb_id is None:
                await interaction.response.send_message(_HTB_ID_HELP, ephemeral=True)
                return
            username = htb_id

        problem = _valid_username(username)
        if problem:
            await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            result = await scraper.get_profile(platform, username)
        except Exception:
            logger.exception("Login scrape failed for %s/%s", platform, username)
            await interaction.followup.send(
                f"❌ {config.FETCH_ERROR_MESSAGE}", ephemeral=True
            )
            return

        label = _PLATFORM_LABELS[platform]
        if result.valid is False:
            await interaction.followup.send(
                f"❌ {result.message or scraper.ProfileNotFound.user_message}",
                ephemeral=True,
            )
            return
        if result.valid is not True:
            await interaction.followup.send(
                f"❌ {config.FETCH_ERROR_MESSAGE}", ephemeral=True
            )
            return

        database = db.get_db()
        existing = database.get_user(interaction.user.id)
        database.upsert_link(interaction.user.id, platform, username)

        was_update = bool(existing and existing.get(f"{platform}_username"))
        verb = "Updated" if was_update else "Linked"
        embed = _platform_embed(
            platform,
            profile=result.profile,
            result=result,
            username=username,
        )
        if result.profile is None:
            embed.description = (
                f"{verb} **{discord.utils.escape_markdown(username)}** to your "
                f"{label} profile.\n\n"
                "⚠️ The link was saved, but stats are unavailable right now. "
                "`/stats` will retry after the 10-minute cache expires."
            )
        else:
            embed.description = (
                f"{verb} **{discord.utils.escape_markdown(username)}** to your "
                f"{label} profile."
            )
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ------------------------------------------------------------------ stats
    @app_commands.command(name="stats", description="Show your HTB and THM progress")
    async def stats(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        database = db.get_db()
        user = database.get_user(interaction.user.id)

        htb_username = user.get("htb_username") if user else None
        thm_username = user.get("thm_username") if user else None

        htb_result, thm_result = await asyncio.gather(
            self._safe_fetch("htb", htb_username),
            self._safe_fetch("thm", thm_username),
        )

        embeds = [
            _platform_embed(
                "htb",
                profile=htb_result.profile if htb_result else None,
                result=htb_result,
                username=htb_username,
            ),
            _platform_embed(
                "thm",
                profile=thm_result.profile if thm_result else None,
                result=thm_result,
                username=thm_username,
            ),
        ]
        await interaction.followup.send(embeds=embeds)

    async def _safe_fetch(
        self,
        platform: str,
        username: str | None,
        semaphore: asyncio.Semaphore | None = None,
    ) -> scraper.ProfileResult | None:
        if not username:
            return None
        try:
            if semaphore is not None:
                async with semaphore:
                    return await scraper.get_profile(platform, username)
            return await scraper.get_profile(platform, username)
        except Exception:
            logger.exception("Failed to fetch %s/%s", platform, username)
            return scraper.ProfileResult(
                platform=platform,
                username=username,
                valid=None,
                profile=None,
                error="fetch_failed",
                message=config.FETCH_ERROR_MESSAGE,
            )

    # -------------------------------------------------------------- leaderboard
    @app_commands.command(
        name="leaderboard",
        description="Combined HTB points/XP + THM level × 100 leaderboard",
    )
    async def leaderboard(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        database = db.get_db()
        users = [
            user
            for user in database.list_users()
            if user.get("htb_username") or user.get("thm_username")
        ]

        if not users:
            await interaction.followup.send(
                "No accounts are linked yet. Use `/htb login` or `/thm login` first."
            )
            return

        semaphore = asyncio.Semaphore(5)

        async def build_row(user: dict[str, Any]) -> tuple[dict[str, Any], bool]:
            htb_username = user.get("htb_username")
            thm_username = user.get("thm_username")
            htb_result, thm_result = await asyncio.gather(
                self._safe_fetch("htb", htb_username, semaphore),
                self._safe_fetch("thm", thm_username, semaphore),
            )

            htb_profile = htb_result.profile if htb_result else None
            thm_profile = thm_result.profile if thm_result else None
            failed = bool(
                (htb_username and htb_profile is None)
                or (thm_username and thm_profile is None)
            )

            htb_points = int(htb_profile.get("points") or 0) if htb_profile else 0
            thm_level = int(thm_profile.get("level") or 0) if thm_profile else 0
            score = htb_points + thm_level * 100

            row = {
                "discord_id": int(user["discord_id"]),
                "htb_username": htb_username,
                "thm_username": thm_username,
                "htb_points": htb_points,
                "thm_level": thm_level,
                "score": score,
            }
            return row, failed

        results = await asyncio.gather(*(build_row(user) for user in users))
        rows = [row for row, _ in results]
        had_failure = any(failed for _, failed in results)

        rows.sort(
            key=lambda row: (
                -row["score"],
                -row["htb_points"],
                -row["thm_level"],
                row["discord_id"],
            )
        )

        lines: list[str] = []
        for index, row in enumerate(rows[:10]):
            medal = _MEDALS[index] if index < len(_MEDALS) else f"`#{index + 1}`"
            name = self._display_name(interaction, row["discord_id"])
            htb_part = (
                f"HTB {row['htb_points']:,}" if row["htb_username"] else "HTB —"
            )
            thm_part = (
                f"THM Lv {row['thm_level']}" if row["thm_username"] else "THM —"
            )
            lines.append(
                f"{medal} **{name}** — **{row['score']:,}**\n"
                f"　{htb_part} · {thm_part}"
            )

        embed = discord.Embed(
            title="🏆 Progress leaderboard",
            description="\n".join(lines),
            color=config.LEADERBOARD_COLOR,
        )
        footer = "Score = HTB points/XP + THM level × 100 · cache 10 minutes"
        if len(rows) > 10:
            footer += f" · showing top 10 of {len(rows)}"
        if had_failure:
            footer += " · some profiles could not be fetched"
        embed.set_footer(text=footer)
        await interaction.followup.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @staticmethod
    def _display_name(interaction: discord.Interaction, discord_id: int) -> str:
        member = None
        if interaction.guild is not None:
            member = interaction.guild.get_member(discord_id)
        if member is None:
            member = interaction.client.get_user(discord_id)
        if member is not None:
            return discord.utils.escape_markdown(
                getattr(member, "display_name", None) or member.name
            )
        return f"Unknown user ({discord_id})"

    # ----------------------------------------------------------------- unlink
    @app_commands.command(name="unlink", description="Remove a linked platform")
    @app_commands.describe(platform="Platform to unlink")
    @app_commands.choices(
        platform=[
            app_commands.Choice(name="Hack The Box", value="htb"),
            app_commands.Choice(name="TryHackMe", value="thm"),
        ]
    )
    async def unlink(
        self,
        interaction: discord.Interaction,
        platform: app_commands.Choice[str],
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        value = platform.value.lower()
        removed = db.get_db().unlink(interaction.user.id, value)
        label = _PLATFORM_LABELS[value]
        if removed:
            await interaction.followup.send(
                f"✅ Removed your **{label}** link.", ephemeral=True
            )
        else:
            await interaction.followup.send(
                f"ℹ️ You don't have a **{label}** link to remove.", ephemeral=True
            )

    # ------------------------------------------------------------------ errors
    async def cog_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        logger.exception("Application command error", exc_info=error)
        message = "Something went wrong while running that command. Try again later."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ {message}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ {message}", ephemeral=True)
        except discord.HTTPException:
            logger.exception("Could not send command error response")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Commands(bot))

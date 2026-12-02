"""Entry point for the HTB / THM progress bot."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
import db
import scraper

logger = logging.getLogger("htb-thm-bot")


class ProgressBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        # We need members intent to be able to mention users.
        intents.members = True
        super().__init__(command_prefix="!", intents=intents, help_command=None)

    async def setup_hook(self) -> None:
        db.configure()
        await self.load_extension("cogs.commands")
        # Start the background badge-monitor loop.
        self.badges_task.start()

    async def _sync_application_commands(self) -> list[app_commands.AppCommand]:
        if config.GUILD_ID:
            guild = discord.Object(id=config.GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            logger.info("Synced %d commands to guild %s", len(synced), config.GUILD_ID)
            return synced

        synced = await self.tree.sync()
        logger.info("Synced %d global commands", len(synced))
        return synced

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (ID: %s)", self.user, getattr(self.user, "id", "?"))
        logger.info("Connected to %d guild(s)", len(self.guilds))

    # ------------------------------------------------------------------ badge task
    @tasks.loop(minutes=3.0)
    async def badges_task(self) -> None:
        """Every 3 minutes, check each linked HTB user for new badges.

        If new badges are found, post a mention in the guild channel.
        """
        try:
            await self.wait_until_ready()
            loop = asyncio.get_running_loop()
            while not self.is_closed():
                try:
                    await self._check_new_badges()
                except Exception as exc:  # Defensive: never let the loop die
                    logger.exception("Badge check loop error: %s", exc)
                # Run every 3 minutes.
                await asyncio.sleep(180)
        except asyncio.CancelledError:
            logger.info("Badge check loop cancelled")

    async def _check_new_badges(self) -> None:
        """Every 3 minutes, check each linked HTB user for new badges.

        If new badges are found, post a mention in the guild channel.
        """
        guild = self.get_guild(config.GUILD_ID) if config.GUILD_ID else None
        if guild is None:
            return

        users = db.get_db().list_users()
        for user in users:
            htb_id = user.get("htb_username")
            if not htb_id or "/" in htb_id or "\\" in htb_id:
                continue
            # Fetch current badges (offloaded to thread so HTTP doesn't block)
            try:
                current_badges = await asyncio.to_thread(scraper._fetch_htb_badges, htb_id)
            except Exception as exc:
                logger.debug("Failed to fetch HTB badges for %s: %s", htb_id, exc)
                continue

            stored = user.get("htb_badges_json") or "[]"
            try:
                prev_badges = json.loads(stored)
            except (json.JSONDecodeError, TypeError):
                prev_badges = []

            new_badges = [b for b in current_badges if b not in prev_badges]
            if not new_badges:
                continue

            # Update stored badges
            db.get_db().set_htb_badges(user["discord_id"], current_badges)

            # Announce in the guild channel
            member = guild.get_member(user["discord_id"])
            if member is None:
                try:
                    member = await guild.fetch_member(user["discord_id"])
                except discord.NotFound:
                    member = None
            if member is None:
                # Can't find member; skip mention but still update DB
                mention = ""
            else:
                mention = f"<@!{member.id}> "

            # Format badge list
            badge_list = ", ".join(new_badges[:5])  # show at most 5
            if len(new_badges) > 5:
                badge_list += f" + {len(new_badges) - 5} more"

            channel = guild.system_channel or (guild.text_channels[0] if guild.text_channels else None)
            if channel is None:
                logger.warning("No text channel to post badge announcement in guild %s", guild.id)
                continue

            try:
                await channel.send(
                    f"{mention}omg you got this achievement! New HTB badge(s): {badge_list}"
                )
                logger.info(
                    "Posted badge announcement for discord %s, badges %s",
                    user["discord_id"],
                    new_badges,
                )
            except discord.HTTPException as exc:
                logger.error("Failed to send badge announcement: %s", exc)

def _walk_commands(
    tree: app_commands.CommandTree,
    guild: discord.abc.Snowflake | None = None,
) -> list[app_commands.AppCommand]:
    return list(tree.get_commands(guild=guild))


def _command_lines(commands_: list[app_commands.AppCommand]) -> list[str]:
    lines: list[str] = []
    for command in commands_:
        if isinstance(command, app_commands.Group):
            for subcommand in command.commands:
                lines.append(f"/{command.name} {subcommand.name}")
        else:
            lines.append(f"/{command.name}")
    return sorted(lines)


async def check_commands() -> int:
    """Load the cog and validate the exact payload discord.py would sync.

    This does not contact Discord, so it is safe to run without a token.
    """
    db.configure()
    bot = ProgressBot()
    await bot.load_extension("cogs.commands")

    commands_ = _walk_commands(bot.tree)
    lines = _command_lines(commands_)
    print("Application commands loaded:")
    for line in lines:
        print(f"  {line}")

    # to_dict() is the payload used by tree.sync(). Serialising every command
    # catches missing names/descriptions/options before a live sync.
    payload = [command.to_dict(bot.tree) for command in commands_]
    json.dumps(payload)
    print(f"\n{len(commands_)} top-level command group(s)/command(s) serialised OK.")

    if config.GUILD_ID:
        guild = discord.Object(id=config.GUILD_ID)
        bot.tree.copy_global_to(guild=guild)
        guild_commands = _walk_commands(bot.tree, guild)
        print(f"\nGuild copies for {config.GUILD_ID}:")
        for line in _command_lines(guild_commands):
            print(f"  {line}")
        json.dumps([command.to_dict(bot.tree) for command in guild_commands])

    print("\nCommand-check OK.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="HTB / THM progress bot")
    parser.add_argument(
        "--check",
        action="store_true",
        help="load and validate slash commands without connecting to Discord",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    if args.check:
        return asyncio.run(check_commands())

    if not config.DISCORD_TOKEN:
        logger.error(
            "DISCORD_TOKEN is missing. Copy .env.example to .env and fill it in."
        )
        return 1
    if not config.GUILD_ID:
        logger.error("GUILD_ID is missing. Set it in .env.")
        return 1

    bot = ProgressBot()
    try:
        bot.run(config.DISCORD_TOKEN, log_handler=None)
    except discord.LoginFailure:
        logger.error("Discord rejected the bot token (LoginFailure).")
        return 1
    except KeyboardInterrupt:
        logger.info("Shutting down.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
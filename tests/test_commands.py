from __future__ import annotations

import asyncio
import unittest

import discord
from discord.ext import commands

import config
from cogs.commands import Commands, _platform_embed, _progress_bar, _valid_username
import scraper


class CommandTreeTests(unittest.TestCase):
    def test_commands_are_registered_and_serialisable(self) -> None:
        async def build() -> tuple[dict[str, object], list[dict]]:
            bot = commands.Bot(
                command_prefix="!",
                intents=discord.Intents.default(),
                help_command=None,
            )
            await bot.load_extension("cogs.commands")
            top_level = {command.name: command for command in bot.tree.get_commands()}
            payload = [command.to_dict(bot.tree) for command in bot.tree.get_commands()]
            return top_level, payload

        top_level, payload = asyncio.run(build())
        self.assertEqual(
            set(top_level),
            {"htb", "thm", "stats", "leaderboard", "unlink"},
        )

        htb = top_level["htb"]
        thm = top_level["thm"]
        self.assertEqual({command.name for command in htb.commands}, {"login"})
        self.assertEqual({command.name for command in thm.commands}, {"login"})

        htb_payload = next(item for item in payload if item["name"] == "htb")
        login_payload = htb_payload["options"][0]
        self.assertEqual(login_payload["name"], "login")
        login_option = login_payload["options"][0]
        self.assertEqual(login_option["name"], "username")
        self.assertTrue(login_option["required"])

        unlink_payload = next(item for item in payload if item["name"] == "unlink")
        platform_option = unlink_payload["options"][0]
        self.assertEqual(platform_option["name"], "platform")
        self.assertEqual(
            {choice["value"] for choice in platform_option["choices"]},
            {"htb", "thm"},
        )


class PresentationTests(unittest.TestCase):
    def test_progress_bar(self) -> None:
        self.assertEqual(_progress_bar(0), "░" * 10)
        self.assertEqual(_progress_bar(100), "▓" * 10)
        self.assertEqual(_progress_bar(50), "▓" * 5 + "░" * 5)
        self.assertEqual(_progress_bar(None), "░" * 10)

    def test_unlinked_embeds(self) -> None:
        htb = _platform_embed("htb")
        thm = _platform_embed("thm")
        self.assertEqual(htb.color.value, config.HTB_COLOR)
        self.assertEqual(thm.color.value, config.THM_COLOR)
        self.assertIn("not linked", htb.description or "")
        self.assertIn("not linked", thm.description or "")

    def test_stats_embed_fields(self) -> None:
        result = scraper.ProfileResult(
            platform="thm",
            username="tester",
            valid=True,
            profile={
                "display_name": "tester",
                "rank": "Top 15%",
                "level": 7,
                "points": 3094,
                "completed_rooms": 13,
                "badges": 3,
                "top_percentage": 15,
                "url": "https://tryhackme.com/p/tester",
            },
        )
        embed = _platform_embed("thm", profile=result.profile, result=result)
        self.assertEqual(embed.color.value, config.THM_COLOR)
        field_names = {field.name for field in embed.fields}
        self.assertTrue(
            {"Rank", "Level", "Completed rooms", "Badges"}.issubset(field_names)
        )
        self.assertIn("▓", next(f.value for f in embed.fields if f.name == "Rank percentile"))

    def test_thm_ctf_embed_field(self) -> None:
        result = scraper.ProfileResult(
            platform="thm",
            username="tester",
            valid=True,
            profile={
                "display_name": "tester",
                "rank": "Top 15%",
                "level": 7,
                "points": 3094,
                "completed_rooms": 13,
                "badges": 3,
                "top_percentage": 15,
                "ctf_complete": None,
                "url": "https://tryhackme.com/p/tester",
            },
        )
        embed = _platform_embed("thm", profile=result.profile, result=result)
        field_names = {field.name for field in embed.fields}
        self.assertIn("CTF", field_names)
        ctf_field = next(f for f in embed.fields if f.name == "CTF")
        self.assertIn("does not expose", ctf_field.value)

    def test_htb_stats_embed_fields(self) -> None:
        result = scraper.ProfileResult(
            platform="htb",
            username="12345",
            valid=True,
            profile={
                "display_name": "tester",
                "rank": "Hacker",
                "level": 3,
                "points": 27,
                "ownership_pct": 42.5,
                "user_owns": 19,
                "system_owns": 19,
                "ranking": 1010,
                "url": "https://app.hackthebox.com/public/users/12345",
            },
        )
        embed = _platform_embed("htb", profile=result.profile, result=result)
        self.assertEqual(embed.color.value, config.HTB_COLOR)
        self.assertEqual(embed.url, "https://app.hackthebox.com/public/users/12345")
        field_names = {field.name for field in embed.fields}
        self.assertTrue(
            {"Rank", "Level", "Points", "Ownership", "Machines owned"}.issubset(
                field_names
            )
        )
        self.assertIn("▓", next(f.value for f in embed.fields if f.name == "Ownership"))

    def test_htb_experience_embed_fields(self) -> None:
        uuid = "019f5bbd-340b-73bf-bb43-7d82e9dfc6f5"
        result = scraper.ProfileResult(
            platform="htb",
            username=uuid,
            valid=True,
            profile={
                "display_name": "fac1ess",
                "profile_kind": "experience",
                "level_title": "Beginner",
                "level": 9,
                "level_grade": "2",
                "points": 1975,
                "experience_points": 1975,
                "badges": 8,
                "streak": 0,
                "max_streak": 5,
                "level_progress_pct": 15.1,
                "url": f"https://profile.hackthebox.com/profile/{uuid}",
            },
        )
        embed = _platform_embed("htb", profile=result.profile, result=result)
        self.assertEqual(embed.color.value, config.HTB_COLOR)
        self.assertEqual(
            embed.url, f"https://profile.hackthebox.com/profile/{uuid}"
        )
        field_names = {field.name for field in embed.fields}
        self.assertTrue(
            {
                "Rank",
                "Level",
                "Total XP",
                "Badges",
                "Level progress",
                "Weekly streak",
            }.issubset(field_names)
        )
        self.assertIn(
            "▓", next(f.value for f in embed.fields if f.name == "Level progress")
        )
        self.assertIn(
            "best 5", next(f.value for f in embed.fields if f.name == "Weekly streak")
        )

    def test_htb_id_required_embed(self) -> None:
        result = scraper.ProfileResult(
            platform="htb",
            username="0xdf",
            valid=False,
            profile=None,
            error="htb_id_required",
            message="Use a full HTB profile URL.",
        )
        embed = _platform_embed("htb", result=result, username="0xdf")
        self.assertIn("profile URL", embed.description or "")

    def test_username_validation(self) -> None:
        self.assertIsNone(_valid_username("0xdf"))
        self.assertIsNone(_valid_username("some_user-1"))
        self.assertIsNone(_valid_username("12345"))
        self.assertIsNotNone(_valid_username("../etc/passwd"))
        self.assertIsNotNone(_valid_username("bad name"))
        self.assertIsNotNone(_valid_username(""))


if __name__ == "__main__":
    unittest.main()

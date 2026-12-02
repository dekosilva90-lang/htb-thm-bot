from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import db
import scraper


class ParsingTests(unittest.TestCase):
    def test_htb_next_data(self) -> None:
        payload = {
            "props": {
                "pageProps": {
                    "profile": {
                        "name": "tester",
                        "rank": "Pro Hacker",
                        "rank_id": 7,
                        "points": 1234,
                        "rank_ownership": 42.5,
                        "user_owns": 20,
                        "system_owns": 10,
                        "ranking": 999,
                        "avatar": "https://example.test/avatar.png",
                    }
                }
            }
        }
        html = (
            '<html><script id="__NEXT_DATA__" type="application/json">'
            f"{json.dumps(payload)}</script></html>"
        )
        profile = scraper._parse_htb_html(html, "tester")
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile["rank"], "Pro Hacker")
        self.assertEqual(profile["level"], 7)
        self.assertEqual(profile["points"], 1234)
        self.assertEqual(profile["ownership_pct"], 42.5)
        self.assertEqual(profile["ranking"], 999)

    def test_htb_window_state(self) -> None:
        state = {
            "profile": {
                "name": "tester",
                "points": 500,
                "rank_ownership": 12,
                "user_owns": 4,
                "system_owns": 2,
            }
        }
        html = f"<html><script>window.__INITIAL_STATE__ = {json.dumps(state)};</script></html>"
        profile = scraper._parse_htb_html(html, "tester")
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile["points"], 500)
        self.assertEqual(profile["ownership_pct"], 12.0)

    def test_thm_rsc_payload(self) -> None:
        payload = (
            '7:{"username":"tester","level":7,"totalPoints":3094,'
            '"completedRoomsNumber":13,"badgesNumber":3,"rank":"Top 15%",'
            '"topPercentage":15,"streak":4,"largestStreak":50}'
        )
        escaped = json.dumps(payload)
        html = f"<html><script>self.__next_f.push([1,{escaped}])</script></html>"
        profile = scraper._parse_thm_html(html, "tester")
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile["level"], 7)
        self.assertEqual(profile["points"], 3094)
        self.assertEqual(profile["completed_rooms"], 13)
        self.assertEqual(profile["badges"], 3)
        self.assertEqual(profile["top_percentage"], 15)

    def test_thm_next_data(self) -> None:
        payload = {
            "props": {
                "pageProps": {
                    "profile": {
                        "username": "tester",
                        "level": 9,
                        "totalPoints": 100,
                        "completedRoomsNumber": 20,
                        "badgesNumber": 2,
                        "rank": "Top 5%",
                    }
                }
            }
        }
        html = (
            '<html><script id="__NEXT_DATA__" type="application/json">'
            f"{json.dumps(payload)}</script></html>"
        )
        profile = scraper._parse_thm_html(html, "tester")
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile["level"], 9)
        self.assertEqual(profile["completed_rooms"], 20)

    def test_thm_ctf_complete_defaults_none(self) -> None:
        payload = {
            "props": {
                "pageProps": {
                    "profile": {
                        "username": "tester",
                        "level": 7,
                        "totalPoints": 3094,
                        "completedRoomsNumber": 13,
                        "badgesNumber": 3,
                        "rank": "Top 15%",
                    }
                }
            }
        }
        html = (
            '<html><script id="__NEXT_DATA__" type="application/json">'
            f"{json.dumps(payload)}</script></html>"
        )
        profile = scraper._parse_thm_html(html, "tester")
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertIsNone(profile.get("ctf_complete"))

    def test_percent_normalisation(self) -> None:
        self.assertEqual(scraper._as_percent("42%"), 42.0)
        self.assertEqual(scraper._as_percent(42), 42.0)
        self.assertEqual(scraper._as_percent(0.5), 50.0)
        self.assertEqual(scraper._as_percent(1), 1.0)

    def test_htb_identifier_parsing(self) -> None:
        parse = scraper.parse_htb_identifier
        uuid = "019f5bbd-340b-73bf-bb43-7d82e9dfc6f5"

        self.assertEqual(parse("12345"), "12345")
        self.assertEqual(parse(" 12345/ "), "12345")
        self.assertEqual(parse("#12345"), "12345")
        self.assertEqual(
            parse("https://app.hackthebox.com/users/12345"), "12345"
        )
        self.assertEqual(
            parse("https://app.hackthebox.com/public/users/12345?tab=profile"),
            "12345",
        )
        self.assertEqual(
            parse("https://app.hackthebox.com/profile/12345"), "12345"
        )
        self.assertEqual(
            parse("https://labs.hackthebox.com/api/v4/profile/12345"), "12345"
        )
        self.assertEqual(parse("profile/12345"), "12345")
        self.assertEqual(parse("https://app.hackthebox.com/users/12345/"), "12345")

        self.assertEqual(parse(uuid), uuid)
        self.assertEqual(parse(uuid.upper()), uuid)
        self.assertEqual(
            parse(
                f"https://profile.hackthebox.com/profile/{uuid}"
                "?utm_medium=copy_url"
            ),
            uuid,
        )
        self.assertEqual(
            parse(f"https://profile.hackthebox.com/profile/{uuid}/"),
            uuid,
        )
        self.assertEqual(parse(f"profile/{uuid}"), uuid)

        self.assertIsNone(parse("0xdf"))
        self.assertIsNone(parse("https://app.hackthebox.com/users/0xdf"))
        self.assertIsNone(parse("https://example.com/users/12345"))
        self.assertIsNone(parse(f"https://example.com/profile/{uuid}"))
        self.assertIsNone(parse(""))
        self.assertIsNone(parse("0"))

    def test_htb_experience_normalisation(self) -> None:
        uuid = "019f5bbd-340b-73bf-bb43-7d82e9dfc6f5"
        data = {
            "id": uuid,
            "account_id": "a23fd588-cca7-4b98-9b0e-6e1be433873d",
            "name": "fac1ess",
            "full_name": "Deko Silva",
            "avatar": None,
            "country": {"name": "Antarctica", "iso2": "AQ"},
        }
        experience = {
            "level": 9,
            "levelTitle": "Beginner",
            "levelGrade": "2",
            "totalExperiencePoints": 1975,
            "levelExperiencePoints": 48,
            "experienceUntilNextLevel": 270,
            "streakData": {"counter": 0, "maxStreak": 5},
        }
        profile = scraper._normalise_htb_experience(data, experience, uuid, 8)
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile["display_name"], "fac1ess")
        self.assertEqual(profile["level"], 9)
        self.assertEqual(profile["level_title"], "Beginner")
        self.assertEqual(profile["points"], 1975)
        self.assertEqual(profile["experience_points"], 1975)
        self.assertEqual(profile["badges"], 8)
        self.assertEqual(profile["country"], "Antarctica")
        self.assertEqual(profile["profile_kind"], "experience")
        self.assertEqual(
            profile["url"], f"https://profile.hackthebox.com/profile/{uuid}"
        )
        self.assertAlmostEqual(profile["level_progress_pct"], 48 / 318 * 100)

    def test_awarded_badge_count(self) -> None:
        payload = {
            "categories": [
                {"badges": [{"awarded": True}, {"awarded": False}]},
                {"badges": [{"awarded": True}, {"awarded": None}]},
            ]
        }
        self.assertEqual(scraper._count_awarded_badges(payload), 2)
        self.assertIsNone(scraper._count_awarded_badges({}))
        self.assertIsNone(scraper._count_awarded_badges([]))

    def test_htb_api_normalisation_uses_public_url(self) -> None:
        profile = scraper._normalise_htb(
            {
                "id": 12345,
                "name": "tester",
                "rank": "Hacker",
                "rank_id": 3,
                "points": 27,
                "user_owns": 19,
                "system_owns": 19,
                "ranking": 1010,
                "avatar": "https://example.test/avatar.png",
                "country_name": "Testland",
            },
            "12345",
        )
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile["display_name"], "tester")
        self.assertEqual(profile["points"], 27)
        self.assertEqual(profile["user_owns"], 19)
        self.assertEqual(
            profile["url"], "https://app.hackthebox.com/public/users/12345"
        )


class HtbFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()) / "htb.db"
        db.configure(self.tmp)
        scraper.clear_locks()

    def test_fetch_htb_uses_numeric_api(self) -> None:
        payload = {
            "platform": "htb",
            "username": "12345",
            "display_name": "tester",
            "rank": "Hacker",
            "level": 3,
            "points": 27,
            "user_owns": 19,
            "system_owns": 19,
            "ranking": 1010,
        }
        fake = MagicMock(return_value=payload)
        with patch("scraper._fetch_htb_api", fake):
            result = asyncio.run(
                scraper._fetch_htb(
                    "https://app.hackthebox.com/public/users/12345"
                )
            )
        self.assertTrue(result.valid)
        self.assertEqual(result.username, "12345")
        self.assertEqual(result.profile, payload)
        fake.assert_called_once_with("12345")

    def test_fetch_htb_uses_experience_api_for_uuid(self) -> None:
        uuid = "019f5bbd-340b-73bf-bb43-7d82e9dfc6f5"
        payload = {
            "platform": "htb",
            "username": uuid,
            "display_name": "fac1ess",
            "level": 9,
            "points": 1975,
            "profile_kind": "experience",
        }
        fake = MagicMock(return_value=payload)
        with patch("scraper._fetch_htb_experience", fake):
            result = asyncio.run(
                scraper._fetch_htb(
                    f"https://profile.hackthebox.com/profile/{uuid}"
                    "?utm_medium=copy_url"
                )
            )
        self.assertTrue(result.valid)
        self.assertEqual(result.username, uuid)
        self.assertEqual(result.profile, payload)
        fake.assert_called_once_with(uuid)

    def test_fetch_htb_experience_combines_public_routes(self) -> None:
        uuid = "019f5bbd-340b-73bf-bb43-7d82e9dfc6f5"
        account_id = "a23fd588-cca7-4b98-9b0e-6e1be433873d"
        calls: list[str] = []

        def fake_json(url: str, *, referer: str, label: str) -> dict:
            calls.append(url)
            if url.endswith("/badges/labs"):
                return {
                    "categories": [
                        {"badges": [{"awarded": True}, {"awarded": False}]}
                    ]
                }
            if url.endswith("/badges/academy"):
                return {
                    "categories": [
                        {"badges": [{"awarded": True}, {"awarded": True}]}
                    ]
                }
            if "/public/profile/" in url:
                return {
                    "data": {
                        "id": uuid,
                        "account_id": account_id,
                        "name": "fac1ess",
                        "full_name": "Deko Silva",
                    }
                }
            if "/experience/v1/account/" in url:
                return {
                    "level": 9,
                    "levelTitle": "Beginner",
                    "levelGrade": "2",
                    "totalExperiencePoints": 1975,
                    "levelExperiencePoints": 48,
                    "experienceUntilNextLevel": 270,
                    "streakData": {"counter": 0, "maxStreak": 5},
                }
            raise AssertionError(f"unexpected URL: {url}")

        with patch("scraper._fetch_json", side_effect=fake_json):
            profile = scraper._fetch_htb_experience(uuid)

        self.assertEqual(profile["display_name"], "fac1ess")
        self.assertEqual(profile["level"], 9)
        self.assertEqual(profile["experience_points"], 1975)
        self.assertEqual(profile["badges"], 3)
        self.assertTrue(any(account_id in url for url in calls))
        self.assertTrue(any(url.endswith("/badges/labs") for url in calls))
        self.assertTrue(any(url.endswith("/badges/academy") for url in calls))

    def test_fetch_htb_rejects_plain_username(self) -> None:
        with self.assertRaises(scraper.HtbIdRequired):
            asyncio.run(scraper._fetch_htb("0xdf"))

    def test_get_profile_returns_helpful_htb_message(self) -> None:
        result = asyncio.run(scraper.get_profile("htb", "0xdf"))
        self.assertFalse(result.valid)
        self.assertEqual(result.error, "htb_id_required")
        self.assertIn("profile URL", result.message or "")
        cached = asyncio.run(scraper.get_profile("htb", "0xdf"))
        self.assertTrue(cached.from_cache)


class CacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()) / "cache.db"
        db.configure(self.tmp)
        scraper.clear_locks()
        self.result = scraper.ProfileResult(
            platform="thm",
            username="tester",
            valid=True,
            profile={"platform": "thm", "username": "tester", "level": 7},
        )

    def test_second_call_uses_cache(self) -> None:
        fake = AsyncMock(return_value=self.result)
        with patch("scraper._fetch_thm", fake):
            first = asyncio.run(scraper.get_profile("thm", "tester"))
            second = asyncio.run(scraper.get_profile("thm", "tester"))
        self.assertFalse(first.from_cache)
        self.assertTrue(second.from_cache)
        self.assertEqual(fake.await_count, 1)
        self.assertEqual(second.profile, self.result.profile)

    def test_expired_cache_scrapes_again(self) -> None:
        fake = AsyncMock(return_value=self.result)
        with patch("scraper._fetch_thm", fake):
            asyncio.run(scraper.get_profile("thm", "tester"))
            database = db.get_db()
            data, _ = database.get_cache("thm", "tester")  # type: ignore[misc]
            database.set_cache("thm", "tester", data, time.time() - 601)
            asyncio.run(scraper.get_profile("thm", "tester"))
        self.assertEqual(fake.await_count, 2)

    def test_failures_are_cached_too(self) -> None:
        fake = AsyncMock(side_effect=scraper.ScrapeError("network down"))
        with patch("scraper._fetch_thm", fake):
            first = asyncio.run(scraper.get_profile("thm", "tester"))
            second = asyncio.run(scraper.get_profile("thm", "tester"))
        self.assertEqual(first.valid, None)
        self.assertEqual(second.valid, None)
        self.assertEqual(fake.await_count, 1)

    def test_not_found_is_cached(self) -> None:
        fake = AsyncMock(side_effect=scraper.ProfileNotFound("nope"))
        with patch("scraper._fetch_thm", fake):
            first = asyncio.run(scraper.get_profile("thm", "tester"))
            second = asyncio.run(scraper.get_profile("thm", "tester"))
        self.assertFalse(first.valid)
        self.assertFalse(second.valid)
        self.assertTrue(second.from_cache)
        self.assertEqual(fake.await_count, 1)


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()) / "users.db"
        db.configure(self.tmp)

    def test_link_update_and_unlink(self) -> None:
        database = db.get_db()
        database.upsert_link(123, "htb", "alice")
        database.upsert_link(123, "thm", "alice_thm")
        row = database.get_user(123)
        assert row is not None
        self.assertEqual(row["htb_username"], "alice")
        self.assertEqual(row["thm_username"], "alice_thm")
        self.assertEqual(len(database.list_users()), 1)

        self.assertTrue(database.unlink(123, "htb"))
        self.assertFalse(database.unlink(123, "htb"))
        row = database.get_user(123)
        assert row is not None
        self.assertIsNone(row["htb_username"])
        self.assertEqual(row["thm_username"], "alice_thm")


if __name__ == "__main__":
    unittest.main()

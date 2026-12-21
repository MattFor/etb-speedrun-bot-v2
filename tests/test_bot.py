# pyright: reportUninitializedInstanceVariable=false
from __future__ import annotations

import asyncio
import json
import unittest
from typing import Any, final, override
from unittest import mock

from etb_bot.bot import Bot
from etb_bot.clients.speedrun import SRC, SRCError
from etb_bot.config import (
    ETB_GAMES,
    FULL_CHECK_DELAY,
    ROLE_ANY,
    ROLE_OTHER,
    ROLE_RUN,
)


@final
class Response:
    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        self.payload = payload

    async def read(self) -> bytes:
        return json.dumps(self.payload).encode()

    async def __aenter__(self) -> Response:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


@final
class Session:
    """Answers each speedrun.com endpoint with a fixed status and payload."""

    def __init__(self, answers: dict[str, tuple[int, Any]]) -> None:
        self.answers = answers

    def get(self, url: str, **_: Any) -> Response:
        for part, (status, payload) in self.answers.items():
            if part in url:
                return Response(status, payload)
        return Response(404, {"issues": []})


def src(**answers: tuple[int, Any]) -> SRC:
    return SRC(Session(answers))  # pyright: ignore[reportArgumentType]


class SpeedrunTest(unittest.IsolatedAsyncioTestCase):
    async def test_counts_sent_as_strings_are_added(self) -> None:
        client = src(GetGameSummary=(200, {"game": {"runCount": "3301"}}))
        self.assertEqual(await client.run_count(), 3301 * len(ETB_GAMES))

    async def test_place_sent_as_string_is_a_record(self) -> None:
        run = {"gameId": ETB_GAMES[0], "categoryId": "zdn7gnek", "valueIds": None}
        runs = [{**run, "place": "1"}, {**run, "place": "2"}, {**run, "place": None}]
        client = src(GetUserLeaderboard=(200, {"runs": runs}))
        self.assertEqual(await client.etb_wrs("u"), ([("zdn7gnek", ())], True))

    async def test_profile_is_read_by_url(self) -> None:
        payload = {
            "user": {"id": "u", "powerLevel": 1},
            "userSocialConnectionList": [
                {"networkId": 5, "value": "name", "verified": True}
            ],
        }
        client = SRC(
            Session({"GetUserSummary?url=x": (200, payload)})  # pyright: ignore[reportArgumentType]
        )
        self.assertEqual(await client.discord_connection("x"), ("u", "name", True))

    async def test_a_failed_answer_is_not_an_empty_run_list(self) -> None:
        answers: list[tuple[int, Any]] = [
            (503, {}),
            (404, {}),
            (200, {}),
            (200, {"issues": []}),
            (200, {"user": {}, "games": []}),
        ]
        for answer in answers:
            with self.assertRaises(SRCError):
                _ = await src(GetUserLeaderboard=answer).etb_wrs("u")

    async def test_a_profile_without_runs_has_no_run_list(self) -> None:
        client = src(GetUserLeaderboard=(200, {"user": {}, "userProfile": {}}))
        self.assertEqual(await client.etb_wrs("u"), ([], False))


class FakeDB:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self.rows: list[tuple[str, str]] = rows

    async def all(self) -> list[tuple[str, str]]:
        return list(self.rows)

    async def contains(self, discord_id: str) -> bool:
        return any(row[1] == discord_id for row in self.rows)

    async def save(self, src_id: str, discord_id: str) -> bool:
        if any(row[0] == src_id for row in self.rows):
            return False
        self.rows.append((src_id, discord_id))
        return True

    async def delete(self, discord_id: str) -> None:
        self.rows = [row for row in self.rows if row[1] != discord_id]


class FakeSRC:
    def __init__(self) -> None:
        self.failing: set[str] = set()

    async def run_count(self) -> int:
        return 7

    async def etb_wrs(self, src_id: str) -> tuple[list[Any], bool]:
        if src_id in self.failing:
            raise SRCError("HTTP 503")
        return [("zdn7gnek", ())], True

    async def discord_connection(self, username: str) -> tuple[str, str, bool]:
        return username, "me", True


class FakeRest:
    def __init__(self) -> None:
        self.roles: dict[str, set[str]] = {}

    async def get_member(self, _guild: str, user: str) -> dict[str, list[str]]:
        return {"roles": list(self.roles.setdefault(user, set()))}

    async def set_roles(
        self, _guild: str, user: str, roles: list[str], _reason: str
    ) -> None:
        self.roles[user] = set(roles)


class BotCase(unittest.IsolatedAsyncioTestCase):
    @override
    async def asyncSetUp(self) -> None:
        self.rest: FakeRest = FakeRest()
        self.src: FakeSRC = FakeSRC()
        self.db: FakeDB = FakeDB([("a", "1"), ("b", "2")])
        self.bot: Bot = Bot("token", mock.Mock(), self.db)  # pyright: ignore[reportArgumentType]
        self.bot.rest = self.rest  # pyright: ignore[reportAttributeAccessIssue]
        self.bot.src = self.src  # pyright: ignore[reportAttributeAccessIssue]


@final
class CheckLoopTest(BotCase):
    async def cycles(self, *steps: Any) -> None:
        """Runs the loop; each step runs in the pause after a cycle."""
        left = list(steps)

        async def pause(delay: float) -> None:
            if delay == FULL_CHECK_DELAY:
                if left:
                    await left.pop(0)()
                else:
                    self.bot.stop.set()

        with mock.patch.object(asyncio, "sleep", pause):
            await self.bot.check_loop()

    async def test_an_outage_keeps_the_roles_and_is_tried_again(self) -> None:
        self.rest.roles["1"] = {ROLE_OTHER, "x"}
        self.src.failing = {"a"}
        seen: list[set[str]] = []

        async def recover() -> None:
            seen.append(set(self.rest.roles["1"]))
            self.src.failing = set()

        await self.cycles(recover)
        self.assertEqual(seen, [{ROLE_OTHER, "x"}])
        self.assertEqual(self.rest.roles["1"], {ROLE_RUN, ROLE_ANY, "x"})
        self.assertEqual(self.rest.roles["2"], {ROLE_RUN, ROLE_ANY})

    async def test_unlink_and_relink_in_one_cycle_is_checked(self) -> None:
        async def relink() -> None:
            _ = await self.bot.unlink("1")
            self.assertEqual(self.rest.roles["1"], set())
            _ = await self.bot.link("1", "me", "a")

        await self.cycles(relink)
        self.assertEqual(self.rest.roles["1"], {ROLE_RUN, ROLE_ANY})


@final
class LinkTest(BotCase):
    async def test_a_profile_linked_to_someone_else_is_refused(self) -> None:
        taken = await self.bot.link("9", "me", "a")
        self.assertEqual(taken["title"], "Error")
        self.assertIn("another Discord account", taken["description"])

    async def test_a_free_profile_is_linked(self) -> None:
        self.assertEqual((await self.bot.link("9", "me", "new"))["title"], "Success")
        self.assertIn(("new", "9"), self.db.rows)

    async def test_a_name_cannot_write_control_characters_to_the_log(self) -> None:
        with self.assertLogs("etb") as logs:
            _ = await self.bot.link("9", "me", "\x1b]52;c;eA==\x07\nx")
        self.assertNotRegex("".join(logs.output), "[\x00-\x1f]")


if __name__ == "__main__":
    _ = unittest.main()

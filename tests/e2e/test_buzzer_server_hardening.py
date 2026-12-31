"""Test the buzzer server rejects bad input and hides Final answers (#62).

These tests drive a real ``BuzzerController`` through Tornado's test client.
The game is a small stand-in that records wagers and answers.
"""

import base64
import json
from types import SimpleNamespace

import pytest
from tornado import gen
from tornado.testing import AsyncHTTPTestCase as TornadoAsyncHTTPTestCase
from tornado.testing import gen_test
from tornado.websocket import websocket_connect

from jparty.app.config import MAXPLAYERS
from jparty.domain.models import Player
from jparty.web import controller as controller_module
from jparty.web.controller import BuzzerController
from jparty.web.handlers import (
    BUZZER_REPLACED_CLOSE_CODE,
    LECTERN_REPLACED_CLOSE_CODE,
    MAX_ANSWER_LENGTH,
    MAX_NAME_LENGTH,
)

pytestmark = pytest.mark.e2e
TornadoAsyncHTTPTestCase.__test__ = False


class RecordingGame(SimpleNamespace):
    """Stand-in game that records buzzes, wagers and answers sent by phones."""

    def __init__(self) -> None:
        """Start with no players and nothing recorded."""
        self.buzzes = []
        self.wagers = []
        self.answers = []
        super().__init__(
            players=[],
            buzz_trigger=SimpleNamespace(emit=self.buzzes.append),
            wager_trigger=SimpleNamespace(
                emit=lambda i_player, amount: self.wagers.append((i_player, amount))
            ),
            answer_trigger=SimpleNamespace(emit=self.answer),
            new_player_trigger=SimpleNamespace(emit=lambda: None),
        )

    def answer(self, player: Player, guess: str) -> None:
        """Record a Final answer."""
        self.answers.append((player.name, guess))


class FakeWaiter:
    """Stand-in socket for players who are not connected in the test."""

    def send(self, msg: str, text: str = "") -> None:
        """Ignore outgoing messages."""

    def close(self) -> None:
        """Ignore close requests."""


class BuzzerServerHardeningTest(TornadoAsyncHTTPTestCase):
    """Drive the real controller through the buzzer and lectern endpoints."""

    __test__ = True

    def runTest(self) -> None:
        """Satisfy ``unittest`` when the case is built without a method name."""

    def get_app(self) -> object:
        """Build the app around a real controller and a recording game."""
        self.game = RecordingGame()
        self.controller = BuzzerController(self.game)
        return self.controller.app

    def ws_url(self, path: str) -> str:
        """Return the websocket URL for ``path``."""
        return self.get_url(path).replace("http", "ws")

    async def join(self, name: str) -> tuple[object, Player]:
        """Connect a phone, join as ``name``, and return its socket and player."""
        ws = await websocket_connect(self.ws_url("/buzzersocket"))
        ws.write_message(json.dumps({"message": "NAME", "text": name}))
        reply = json.loads(await ws.read_message())
        assert reply["message"] == "TOKEN"
        player = self.controller.connected_players[-1]
        self.game.players.append(player)
        return ws, player

    async def round_trip(self, ws: object) -> None:
        """Wait until the server has handled every message sent on ``ws``."""
        ws.write_message(json.dumps({"message": "CHECK_IF_EXISTS", "text": "none"}))
        assert json.loads(await ws.read_message())["message"] == "NEW"

    @gen_test
    async def test_lectern_socket_gets_no_final_answer_before_reveal(self) -> None:
        """A lectern that connects during Final must not see the answer."""
        player = Player("Alice", FakeWaiter(), 0)
        player.finalanswer = "Who is Lincoln?"
        self.game.players.append(player)

        lectern = await websocket_connect(self.ws_url("/lecternsocket?player=0"))
        message = json.loads(await lectern.read_message())

        assert message["message"] == "PLAYER_STATE"
        state = json.loads(message["text"])
        assert state["name"] == "Alice"
        assert state["finalanswer"] is None
        lectern.close()

    @gen_test
    async def test_wagers_are_clamped_and_only_accepted_once(self) -> None:
        """Wagers below zero or above the score are clamped; extras are ignored."""
        ws_low, low = await self.join("Low")
        ws_high, high = await self.join("High")
        ws_broke, broke = await self.join("Broke")
        low.score, high.score, broke.score = 1000, 1000, -400
        self.controller.open_wagers()
        for ws in (ws_low, ws_high, ws_broke):
            assert json.loads(await ws.read_message())["message"] == "PROMPTWAGER"

        ws_low.write_message(json.dumps({"message": "WAGER", "text": "-5000"}))
        ws_high.write_message(json.dumps({"message": "WAGER", "text": "99999"}))
        ws_broke.write_message(json.dumps({"message": "WAGER", "text": "abc"}))
        # A wager the server can't read opens the phone's wager box again.
        assert json.loads(await ws_broke.read_message())["message"] == "PROMPTWAGER"
        ws_broke.write_message(json.dumps({"message": "WAGER", "text": "300"}))
        # A second wager from the same phone is ignored.
        ws_low.write_message(json.dumps({"message": "WAGER", "text": "500"}))
        for ws in (ws_low, ws_high, ws_broke):
            await self.round_trip(ws)

        assert self.game.wagers == [(0, 0), (1, 1000), (2, 0)]
        assert low.page == high.page == broke.page == "null"

    @gen_test
    async def test_answer_is_ignored_outside_the_answer_phase(self) -> None:
        """Answers before the prompt, or after time runs out, are ignored."""
        ws, player = await self.join("Alice")

        ws.write_message(json.dumps({"message": "ANSWER", "text": "too early"}))
        await self.round_trip(ws)
        assert self.game.answers == []

        self.controller.prompt_answers()
        assert json.loads(await ws.read_message())["message"] == "PROMPTANSWER"
        self.controller.toolate()
        assert json.loads(await ws.read_message())["message"] == "TOOLATE"
        assert player.page == "null"

        # The phone resubmits its answer box when time runs out. That one
        # answer is kept.
        ws.write_message(json.dumps({"message": "ANSWER", "text": "Lincoln"}))
        await self.round_trip(ws)
        assert self.game.answers == [("Alice", "Lincoln")]

        # A phone that reconnects late cannot answer again.
        reconnect = await websocket_connect(self.ws_url("/buzzersocket"))
        reconnect.write_message(
            json.dumps({"message": "CHECK_IF_EXISTS", "text": player.token.hex()})
        )
        exists = json.loads(await reconnect.read_message())
        assert exists["message"] == "EXISTS"
        assert json.loads(exists["text"])["page"] == "null"
        reconnect.write_message(json.dumps({"message": "ANSWER", "text": "Grant"}))
        await self.round_trip(reconnect)

        assert self.game.answers == [("Alice", "Lincoln")]
        ws.close()
        reconnect.close()

    @gen_test
    async def test_player_who_answered_gets_no_extra_answer_after_time_runs_out(
        self,
    ) -> None:
        """A player who already answered gets no extra answer after time runs out."""
        ws, _player = await self.join("Alice")
        self.controller.prompt_answers()
        assert json.loads(await ws.read_message())["message"] == "PROMPTANSWER"
        ws.write_message(json.dumps({"message": "ANSWER", "text": "Lincoln"}))
        await self.round_trip(ws)

        self.controller.toolate()
        assert json.loads(await ws.read_message())["message"] == "TOOLATE"
        ws.write_message(json.dumps({"message": "ANSWER", "text": "Grant"}))
        await self.round_trip(ws)

        assert self.game.answers == [("Alice", "Lincoln")]
        ws.close()

    async def reconnect(self, player: Player) -> object:
        """Reconnect ``player`` on a new socket and return it."""
        ws = await websocket_connect(self.ws_url("/buzzersocket"))
        ws.write_message(
            json.dumps({"message": "CHECK_IF_EXISTS", "text": player.token.hex()})
        )
        exists = json.loads(await ws.read_message())
        assert exists["message"] == "EXISTS"
        assert json.loads(exists["text"])["page"] == "null"
        return ws

    @gen_test
    async def test_phone_disconnected_when_time_runs_out_cannot_answer_later(
        self,
    ) -> None:
        """A phone offline at ``TOOLATE`` can't reconnect and answer (#62)."""
        ws, player = await self.join("Alice")
        self.controller.prompt_answers()
        assert json.loads(await ws.read_message())["message"] == "PROMPTANSWER"
        ws.close()
        for _ in range(100):
            if not player.connected:
                break
            await gen.sleep(0.01)
        assert player.connected is False

        self.controller.toolate()
        reconnect = await self.reconnect(player)
        reconnect.write_message(json.dumps({"message": "ANSWER", "text": "Grant"}))
        await self.round_trip(reconnect)

        assert self.game.answers == []
        reconnect.close()

    @gen_test
    async def test_late_answer_only_comes_from_the_socket_open_at_time_up(
        self,
    ) -> None:
        """After ``TOOLATE``, a new socket for the same player can't answer (#62)."""
        ws, player = await self.join("Alice")
        self.controller.prompt_answers()
        assert json.loads(await ws.read_message())["message"] == "PROMPTANSWER"
        self.controller.toolate()
        assert json.loads(await ws.read_message())["message"] == "TOOLATE"

        reconnect = await self.reconnect(player)
        reconnect.write_message(json.dumps({"message": "ANSWER", "text": "Grant"}))
        await self.round_trip(reconnect)

        assert self.game.answers == []
        ws.close()
        reconnect.close()

    @gen_test
    async def test_late_answer_is_ignored_after_the_grace_period(self) -> None:
        """A phone that ignores ``TOOLATE`` can't answer once judging starts (#62)."""
        original = controller_module.LATE_ANSWER_GRACE_SECONDS
        controller_module.LATE_ANSWER_GRACE_SECONDS = -1.0
        try:
            ws, _player = await self.join("Alice")
            self.controller.prompt_answers()
            assert json.loads(await ws.read_message())["message"] == "PROMPTANSWER"
            self.controller.toolate()
            assert json.loads(await ws.read_message())["message"] == "TOOLATE"

            ws.write_message(json.dumps({"message": "ANSWER", "text": "Grant"}))
            await self.round_trip(ws)
        finally:
            controller_module.LATE_ANSWER_GRACE_SECONDS = original

        assert self.game.answers == []
        ws.close()

    def test_lectern_page_rejects_bad_player_numbers(self) -> None:
        """The lectern page returns 400 unless ``player`` is a valid slot."""
        for bad in ("0;alert(1)//", "abc", "-1", str(MAXPLAYERS), ""):
            response = self.fetch(f"/lectern?player={bad}")
            assert response.code == 400, bad
            assert b"alert(1)" not in response.body

    def test_lectern_page_renders_player_number(self) -> None:
        """A valid ``player`` value renders the lectern page."""
        response = self.fetch("/lectern?player=3")
        assert response.code == 200
        assert b"var playerNumber = 3;" in response.body

    @gen_test
    async def test_full_game_sends_message_the_phone_handles(self) -> None:
        """A phone joining a full game gets the ``GAMEFULL`` message."""
        # Only the count matters here. Stand-ins are used because buzzer keys
        # exist for fewer seats than MAXPLAYERS.
        self.controller.connected_players = [
            SimpleNamespace(name=f"P{i}") for i in range(MAXPLAYERS)
        ]
        ws = await websocket_connect(self.ws_url("/buzzersocket"))
        ws.write_message(json.dumps({"message": "NAME", "text": "Late"}))

        assert json.loads(await ws.read_message())["message"] == "GAMEFULL"
        ws.close()

    @gen_test
    async def test_buzz_frame_buzzes_the_player(self) -> None:
        """The phone's ``BUZZ`` message buzzes in that player."""
        ws_alice, _alice = await self.join("Alice")
        ws_bob, _bob = await self.join("Bob")

        ws_bob.write_message(json.dumps({"message": "BUZZ", "text": ""}))
        await self.round_trip(ws_bob)

        assert self.game.buzzes == [1]
        ws_alice.close()
        ws_bob.close()

    @gen_test
    async def test_name_containing_buzz_joins(self) -> None:
        """A name with "BUZZ" in it joins instead of being read as a buzz."""
        ws, player = await self.join("BUZZ Lightyear")

        assert player.name == "BUZZ Lightyear"
        assert self.game.buzzes == []
        ws.close()

    @gen_test
    async def test_final_answer_containing_buzz_is_recorded(self) -> None:
        """A Final answer with "BUZZ" in it is kept and does not buzz."""
        ws, _player = await self.join("Alice")
        self.controller.prompt_answers()
        assert json.loads(await ws.read_message())["message"] == "PROMPTANSWER"

        ws.write_message(json.dumps({"message": "ANSWER", "text": "WHAT IS A BUZZARD"}))
        await self.round_trip(ws)

        assert self.game.answers == [("Alice", "WHAT IS A BUZZARD")]
        assert self.game.buzzes == []
        ws.close()

    @gen_test
    async def test_buzz_before_joining_is_ignored(self) -> None:
        """A ``BUZZ`` from a phone that never joined is ignored, not a crash."""
        ws = await websocket_connect(self.ws_url("/buzzersocket"))
        ws.write_message(json.dumps({"message": "BUZZ", "text": ""}))
        await self.round_trip(ws)

        assert self.game.buzzes == []
        ws.close()

    async def send(self, ws: object, msg: str, text: object) -> dict:
        """Send one message on ``ws`` and return the server's reply."""
        ws.write_message(json.dumps({"message": msg, "text": text}))
        return json.loads(await ws.read_message())

    async def wait_for_socket_count(self, count: int) -> None:
        """Wait until the server has ``count`` buzzer sockets open."""
        for _ in range(100):
            if len(self.controller.active_buzzer_sockets) == count:
                return
            await gen.sleep(0.01)
        raise AssertionError("socket did not close")

    @gen_test
    async def test_bad_names_send_the_phone_back_and_add_no_player(self) -> None:
        """Names the host can't draw are rejected before a player exists (#99)."""
        ws = await websocket_connect(self.ws_url("/buzzersocket"))
        bad_names = [
            123,
            {"a": 1},
            None,
            ["x"],
            "",
            "   ",
            "data:image/png;base64,abc",
            "data:image/png;base64,",
            "data:image/png;base64X",
        ]
        for name in bad_names:
            reply = await self.send(ws, "NAME", name)
            assert reply["message"] == "NEW", name

        assert self.controller.connected_players == []
        # The phone can still join after a rejected name.
        assert (await self.send(ws, "NAME", "Alice"))["message"] == "TOKEN"
        assert [p.name for p in self.controller.connected_players] == ["Alice"]
        ws.close()

    @gen_test
    async def test_valid_signature_and_long_name_are_accepted(self) -> None:
        """A drawn signature joins as is; a long typed name is shortened (#99)."""
        signature = "data:image/png;base64," + base64.b64encode(b"\x89PNG").decode()
        ws_sig, sig_player = await self.join(signature)
        ws_long, long_player = await self.join("x" * (MAX_NAME_LENGTH + 50))

        assert sig_player.name == signature
        assert long_player.name == "x" * MAX_NAME_LENGTH
        ws_sig.close()
        ws_long.close()

    @gen_test
    async def test_answer_that_is_not_text_is_ignored(self) -> None:
        """A dict sent as a Final answer is dropped; a real answer still counts."""
        ws, _player = await self.join("Alice")
        self.controller.prompt_answers()
        assert json.loads(await ws.read_message())["message"] == "PROMPTANSWER"

        for bad in ({"a": 1}, None, 5, ["x"]):
            ws.write_message(json.dumps({"message": "ANSWER", "text": bad}))
        await self.round_trip(ws)
        assert self.game.answers == []

        long_answer = "y" * (MAX_ANSWER_LENGTH + 5)
        ws.write_message(json.dumps({"message": "ANSWER", "text": long_answer}))
        await self.round_trip(ws)
        assert self.game.answers == [("Alice", "y" * MAX_ANSWER_LENGTH)]
        ws.close()

    @gen_test
    async def test_second_name_on_one_socket_adds_no_player(self) -> None:
        """A double-tap on "Play!" gives back the same token, not a ghost (#99)."""
        ws, player = await self.join("Alice")

        reply = await self.send(ws, "NAME", "Alice")

        assert reply == {"message": "TOKEN", "text": player.token.hex()}
        assert self.controller.connected_players == [player]
        ws.close()

    @gen_test
    async def test_one_socket_claims_only_one_saved_player(self) -> None:
        """A phone that already claimed a saved player can't claim another (#99)."""
        self.controller.begin_saved_player_reclaim(
            [
                {"player_number": 0, "name": "Alice"},
                {"player_number": 1, "name": "Bob"},
            ]
        )
        ws = await websocket_connect(self.ws_url("/buzzersocket"))
        claimed = await self.send(ws, "CLAIM_PLAYER", "0")
        assert claimed["message"] == "CLAIMED"
        token = json.loads(claimed["text"])["token"]

        again = await self.send(ws, "CLAIM_PLAYER", "1")
        assert again["message"] == "CLAIMED"
        assert json.loads(again["text"])["token"] == token
        named = await self.send(ws, "NAME", "Ghost")
        assert named == {"message": "TOKEN", "text": token}

        assert [p.name for p in self.controller.connected_players] == ["Alice"]
        assert self.controller.saved_player_profiles[1].player is None
        ws.close()

    @gen_test
    async def test_claim_with_overflowing_number_shows_chooser(self) -> None:
        """A player number too big for an int shows the chooser, not a crash."""
        self.controller.begin_saved_player_reclaim(
            [{"player_number": 0, "name": "Alice"}]
        )
        ws = await websocket_connect(self.ws_url("/buzzersocket"))
        ws.write_message('{"message": "CLAIM_PLAYER", "text": 1e400}')

        assert json.loads(await ws.read_message())["message"] == "SHOW_CHOOSER"
        ws.close()

    @gen_test
    async def test_exponent_and_overflow_wagers_do_not_stall_final(self) -> None:
        """``1e3`` is a wager of 1000; ``1e400`` prompts the phone again (#99)."""
        ws_exp, exp = await self.join("Exp")
        ws_big, big = await self.join("Big")
        exp.score, big.score = 5000, 800
        self.controller.open_wagers()
        for ws in (ws_exp, ws_big):
            assert json.loads(await ws.read_message())["message"] == "PROMPTWAGER"

        ws_exp.write_message(json.dumps({"message": "WAGER", "text": "1e3"}))
        await self.round_trip(ws_exp)
        for bad in ("1e400", "nan", "-inf"):
            reply = await self.send(ws_big, "WAGER", bad)
            assert reply == {"message": "PROMPTWAGER", "text": "800"}, bad
        assert big.page == "wager"
        ws_big.write_message(json.dumps({"message": "WAGER", "text": "250.9"}))
        await self.round_trip(ws_big)

        assert self.game.wagers == [(0, 1000), (1, 250)]
        assert exp.page == big.page == "null"
        ws_exp.close()
        ws_big.close()

    @gen_test
    async def test_old_socket_closing_after_reconnect_keeps_player_connected(
        self,
    ) -> None:
        """A stale socket closing late does not drop the late answer (#99)."""
        old_ws, player = await self.join("Alice")
        self.controller.prompt_answers()
        assert json.loads(await old_ws.read_message())["message"] == "PROMPTANSWER"
        new_ws = await websocket_connect(self.ws_url("/buzzersocket"))
        exists = await self.send(new_ws, "CHECK_IF_EXISTS", player.token.hex())
        assert exists["message"] == "EXISTS"

        old_ws.close()
        await self.wait_for_socket_count(1)
        assert player.connected is True

        self.controller.toolate()
        assert json.loads(await new_ws.read_message())["message"] == "TOOLATE"
        new_ws.write_message(json.dumps({"message": "ANSWER", "text": "Lincoln"}))
        await self.round_trip(new_ws)

        assert self.game.answers == [("Alice", "Lincoln")]
        new_ws.close()

    async def wait_until(self, condition: object) -> None:
        """Wait up to a second for ``condition`` to become true."""
        for _ in range(100):
            if condition():
                return
            await gen.sleep(0.01)
        raise AssertionError("condition was not met in time")

    @gen_test
    async def test_old_lectern_closing_keeps_the_new_lectern(self) -> None:
        """A second lectern on a slot replaces the first, and the first closing is harmless."""
        first = await websocket_connect(self.ws_url("/lecternsocket?player=0"))
        assert json.loads(await first.read_message())["message"] == "NO_PLAYER"
        first_handler = self.controller.lectern_connections[0]

        second = await websocket_connect(self.ws_url("/lecternsocket?player=0"))
        assert json.loads(await second.read_message())["message"] == "NO_PLAYER"
        second_handler = self.controller.lectern_connections[0]
        assert second_handler is not first_handler

        # The old lectern closing must leave the live lectern in place.
        # Wait for the old handler's ``on_close`` itself. Tornado clears
        # ``ws_connection`` before ``on_close`` runs, so waiting on that
        # would pass even if ``on_close`` removed the new lectern.
        first.close()
        await self.wait_until(lambda: first_handler._on_close_called)
        assert self.controller.lectern_connections.get(0) is second_handler

        self.controller.broadcast_to_lecterns(0, {"name": "Alice"})
        assert json.loads(await second.read_message())["message"] == "PLAYER_STATE"
        second.close()

    @gen_test
    async def test_new_lectern_closes_the_one_it_replaces(self) -> None:
        """The server closes a lectern socket once another takes its slot."""
        first = await websocket_connect(self.ws_url("/lecternsocket?player=0"))
        assert json.loads(await first.read_message())["message"] == "NO_PLAYER"
        second = await websocket_connect(self.ws_url("/lecternsocket?player=0"))
        assert json.loads(await second.read_message())["message"] == "NO_PLAYER"

        assert await first.read_message() is None
        assert first.close_code == LECTERN_REPLACED_CLOSE_CODE
        second.close()

    @gen_test
    async def test_lectern_reconnect_from_the_same_page_can_retry(self) -> None:
        """A late handshake from the same page must not retire the live page."""
        url = self.ws_url("/lecternsocket?player=0&page=left")
        active = await websocket_connect(url)
        assert json.loads(await active.read_message())["message"] == "NO_PLAYER"

        # A timed-out attempt arrives after its replacement. The page retries.
        for _ in range(2):
            replacement = await websocket_connect(url)
            assert (
                json.loads(await replacement.read_message())["message"] == "NO_PLAYER"
            )
            assert await active.read_message() is None
            assert active.close_code == 1000
            active = replacement

        self.controller.broadcast_to_lecterns(0, {"name": "Alice"})
        assert json.loads(await active.read_message())["message"] == "PLAYER_STATE"
        active.close()

    @gen_test
    async def test_different_lectern_pages_still_replace_each_other(self) -> None:
        """Two screens sharing a seat must not keep reconnecting over each other."""
        url = self.ws_url("/lecternsocket?player=0")
        first = await websocket_connect(url + "&page=left")
        assert json.loads(await first.read_message())["message"] == "NO_PLAYER"
        second = await websocket_connect(url + "&page=right")
        assert json.loads(await second.read_message())["message"] == "NO_PLAYER"
        assert await first.read_message() is None
        assert first.close_code == LECTERN_REPLACED_CLOSE_CODE
        second.close()

    async def assert_lectern_rejected(self, player: str) -> None:
        """Check a lectern socket for ``player`` is closed and not stored."""
        ws = await websocket_connect(self.ws_url(f"/lecternsocket?player={player}"))
        assert await ws.read_message() is None
        assert self.controller.lectern_connections == {}

    @gen_test
    async def test_lectern_socket_rejects_player_past_the_last_slot(self) -> None:
        """``player=6`` is one past the last slot, so the socket is closed."""
        await self.assert_lectern_rejected(str(MAXPLAYERS))

    @gen_test
    async def test_lectern_socket_rejects_negative_player(self) -> None:
        """``player=-1`` is not a slot, so the socket is closed."""
        await self.assert_lectern_rejected("-1")

    @gen_test
    async def test_lectern_socket_rejects_non_number_player(self) -> None:
        """``player=abc`` is not a number, so the socket is closed."""
        await self.assert_lectern_rejected("abc")

    @gen_test
    async def test_reconnect_closes_and_unbinds_the_old_socket(self) -> None:
        """When a phone reconnects, its old socket no longer acts for the player."""
        old_ws, player = await self.join("Alice")
        old_handler = player.waiter

        new_ws = await websocket_connect(self.ws_url("/buzzersocket"))
        exists = await self.send(new_ws, "CHECK_IF_EXISTS", player.token.hex())
        assert exists["message"] == "EXISTS"

        assert old_handler.player is None
        assert await old_ws.read_message() is None
        # Its own close code tells the old page to stay closed, not reload.
        assert old_ws.close_code == BUZZER_REPLACED_CLOSE_CODE
        await self.wait_for_socket_count(1)
        assert player.waiter is not old_handler
        assert player.connected is True
        new_ws.close()

    @gen_test
    async def test_malformed_messages_are_ignored(self) -> None:
        """Bad frames are logged and ignored, and the socket stays open."""
        ws, _player = await self.join("Alice")
        for bad in (
            "not json",
            "[]",
            '"BUZZ"',
            "null",
            '{"text": "x"}',
            '{"message": "WHAT", "text": ""}',
            '{"message": 5}',
        ):
            ws.write_message(bad)
        # A frame without "text" still works.
        ws.write_message('{"message": "BUZZ"}')
        await self.round_trip(ws)

        assert self.game.buzzes == [0]
        ws.close()

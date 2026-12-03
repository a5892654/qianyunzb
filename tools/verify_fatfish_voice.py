"""Offline checks for Fatfish launch, telemetry, and shared presenter pacing."""

import asyncio
from pathlib import Path
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
import sys
import time

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from climb_voice import ClimbPresenter, OPERATION_GAP, VOICE_GAP
from fatfish_web import FatfishSession, bind_fatfish
from main import App


class FatfishTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pipe = NS(paused=False, current=None, pending_replies=set(),
                       narrate=Mock(return_value=1), narrate_fresh=Mock(return_value=2))
        self.app = NS(_active_game=lambda: "fatfish", cfg={"fatfish": {}, "tts": {"enabled": True}},
                      pipe=self.pipe)
        self.game = FatfishSession(self.app, Path(__file__).resolve().parents[1])
        self.app.fatfish = self.game
        self.app.cfg["web_port"] = 8796

    def telemetry(self, state="running", run=1):
        return {"kind": "state", "state": state, "run": run, "phase": 1,
                "cast": 0, "total": 234, "eaten": 12}

    async def test_normal_launcher_opens_local_arena_and_arms_commentary(self):
        with patch("main.open_ui") as open_ui:
            result = App.open_fatfish(self.app, run=True)
        self.assertTrue(result["ok"])
        open_ui.assert_called_once_with("http://127.0.0.1:8796/fatfish/")
        self.assertTrue(self.game.enabled)

    async def test_socket_receives_real_game_events_and_returns_live_inputs(self):
        routes = web.RouteTableDef()
        bind_fatfish(routes, self.app)
        webapp = web.Application()
        webapp.add_routes(routes)
        self.game.control(True, reset=True)
        async with TestClient(TestServer(webapp)) as client:
            result = await client.get("/fatfish/")
            self.assertEqual(result.status, 200)
            self.assertIn("大肥鱼吞噬天地", await result.text())
            asset = await client.get("/fatfish/app.mjs")
            self.assertEqual(asset.status, 200)
            self.assertIn("/api/fatfish/control", await asset.text())
            headers = {"Origin": str(client.make_url("/")).rstrip("/")}
            async with client.ws_connect("/api/fatfish/control", headers=headers) as sock:
                self.assertEqual(await sock.receive_json(), {"kind": "control", "running": True, "reset": True})
                await sock.send_json(self.telemetry())
                await sock.send_json({"kind": "cue", "run": 1, "cue": "prank", "id": "banana", "blocked": True})
                for _ in range(30):
                    if self.game.reaction:
                        break
                    await asyncio.sleep(.01)
                self.assertTrue(self.game.playing)
                self.assertIn("被泡泡护盾挡住", self.game.take_voice().fact)
                self.game.on_live_event({"type": "danmaku", "name": "测试观众", "text": "#捣蛋"})
                self.assertEqual((await sock.receive_json())["event"]["text"], "#捣蛋")
                self.game.control(False)
                self.assertFalse((await sock.receive_json())["running"])
                self.assertFalse(self.game.narrating)

    async def test_same_voice_intervals_block_busy_operation_but_admit_reaction(self):
        self.game.socket = NS(closed=False)
        self.game.enabled = True
        self.game.receive_state(self.telemetry())
        narrator = ClimbPresenter(self.app, game=self.game, status_attr="fatfish_ai_status")
        narrator._write = AsyncMock()
        try:
            self.game.opening = False
            op = self.game.take_operation_voice()
            now = time.monotonic()
            narrator.last_voice = now - VOICE_GAP
            narrator.last_operation_voice = now - OPERATION_GAP + .1
            narrator.drafts["operation"] = (op, "先拐个弯，小的都归我。", "")
            narrator.tick(now)
            self.pipe.narrate.assert_not_called()
            self.pipe.pending_replies.add(1)
            self.game.receive_cue({"run": 1, "cue": "gift", "id": "ward"})
            reaction = self.game.take_voice()
            narrator.drafts["reaction"] = (reaction, "护盾一亮，我看谁敢来！", "")
            narrator.tick(now + .2)
            self.pipe.narrate.assert_not_called()
            self.pipe.narrate_fresh.assert_called_once()
            self.pipe.pending_replies.clear()
            narrator.tick(now + VOICE_GAP - .1)
            self.pipe.narrate.assert_not_called()
            narrator.tick(now + VOICE_GAP + .4)
            self.pipe.narrate.assert_called_once()
        finally:
            await narrator.close()


if __name__ == "__main__":
    unittest.main()


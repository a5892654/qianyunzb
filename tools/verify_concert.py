"""Run with .venv/Scripts/python tools/verify_concert.py. No model or livestream required."""
import asyncio
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import wave

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concert import Concert, GIFT_SONGS, bind_concert
from dtgame.games import GameLauncher
from live_schedule import PROGRAM_GAMES
from tools.verify_proactive_interaction import make_app, wait_until


def wav():
    stream = io.BytesIO()
    with wave.open(stream, "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(bytes(32000))
    return stream.getvalue()


class ConcertTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.room = Concert(folder.name)
        app = web.Application()
        routes = web.RouteTableDef()
        bind_concert(routes, SimpleNamespace(concert=self.room), None)
        app.add_routes(routes)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def upload(self, kind="local", lyrics="晚安", title="潮水"):
        data = FormData()
        data.add_field("title", title)
        data.add_field("kind", kind)
        data.add_field("lyrics", lyrics)
        data.add_field("backing", wav(), filename="music.wav")
        if kind == "singing":
            data.add_field("source", b"X:1\nK:C\nC D|", filename="score.abc")
        else:
            data.add_field("source", wav(), filename="original.wav")
        r = await self.client.post("/api/concert/import", data=data)
        return await r.json()

    async def test_local_and_danmaku(self):
        result = await self.upload()
        self.assertTrue(result["ok"], result)
        song = result["song"]
        self.assertEqual(song["duration"], 1)
        self.assertEqual(Concert(self.room.root).current, song["id"])
        for track in ("vocal", "backing"):
            r = await self.client.get(song[track])
            self.assertEqual(await r.read(), wav())
        self.assertEqual((await self.client.get(song["vocal"].replace("source.wav","song.json"))).status,404)
        for text in ["点唱+潮水", "点歌：潮水", "点唱+不存在"]:
            self.assertTrue(self.room.event(dict(type="danmaku", text=text, name="鲸鱼")))
        self.assertEqual(self.room.state()["queue"], [])
        self.room.control({"action":"queue", "id":song["id"]})
        self.room.transport(True, 30)
        self.assertIsNotNone(self.room.state()["intermission"])
        self.room.control({"action":"next"})
        self.assertEqual(self.room.state()["by"], "主播")
        self.assertEqual(self.room.current, song["id"])
        self.room.control({"action":"pause"})
        self.assertFalse(self.room.state()["playing"])
        self.room.event(dict(type="gift"))
        self.assertEqual(self.room.cheer,1)

    async def test_intermission_counts_speech_and_accepts_late_gift(self):
        first = (await self.upload(title="情歌"))["song"]
        await self.upload(title="雨爱")
        app, _ = make_app()
        with patch("concert.time") as clock:
            clock.monotonic.return_value = 100
            room = self.room
            room.control(dict(action="select", id=first["id"]))
            clock.monotonic.return_value = 101.2
            state = room.state()
            self.assertFalse(state["playing"])
            self.assertTrue(state["requested_playing"])
            self.assertEqual(state["pos"], 1)
            self.assertEqual(state["intermission"]["seconds"], 20)
            self.assertEqual(state["intermission"]["next"]["title"], "雨爱")
            room.speech_event("speak", dict(id=1, text="想聊什么？"))
            clock.monotonic.return_value = 106
            room.speech_event("speak_end", dict(id=1))
            self.assertEqual(room.state()["intermission"]["seconds"], 15)
            room.event(dict(type="gift", gift="棒棒糖", uid=8, name="小鱼"), app)
            self.assertEqual(room.state()["intermission"]["next"]["title"], "情歌")
            self.assertEqual(room.state()["queue"], ["情歌"])
            clock.monotonic.return_value = 120.99
            self.assertFalse(room.state()["playing"])
            clock.monotonic.return_value = 121
            self.assertTrue(room.state()["playing"])
            self.assertEqual(room.state()["by"], "小鱼")
            self.assertEqual(room.state()["queue"], [])
            self.assertEqual(room.state()["pos"], 0)
            clock.monotonic.return_value = 122
            self.assertEqual(room.state()["intermission"]["seconds"], 20)
            clock.monotonic.return_value = 142
            self.assertEqual(room.state()["song"]["title"], "雨爱")

    async def test_intermission_pause_overrun_and_seek(self):
        room = self.room
        with patch("concert.time") as clock:
            clock.monotonic.return_value = 100
            room.transport(True, room.tracks[room.current]["duration"])
            self.assertEqual(room.state()["intermission"]["seconds"], 20)
            clock.monotonic.return_value = 107
            room.control(dict(action="pause"))
            clock.monotonic.return_value = 155
            self.assertEqual(room.state()["intermission"]["seconds"], 13)
            room.control(dict(action="play"))
            clock.monotonic.return_value = 167
            room.speech_event("speak", dict(id=7, text="谢谢大家"))
            clock.monotonic.return_value = 171
            self.assertEqual(room.state()["intermission"]["seconds"], 0)
            self.assertFalse(room.state()["playing"])
            room.speech_event("speak_end", dict(id=7))
            self.assertTrue(room.state()["playing"])
            self.assertIsNone(room.state()["intermission"])
            self.assertEqual(room.state()["pos"], 0)
            clock.monotonic.return_value = 201
            self.assertIsNotNone(room.state()["intermission"])
            room.control(dict(action="seek", pos=3))
            self.assertIsNone(room.state()["intermission"])
            self.assertEqual(room.state()["pos"], 3)

    async def test_intermission_allows_chat_without_song_rate_limit(self):
        app, _ = make_app()
        app._is_concert = lambda: True
        app.concert = self.room
        app.cfg["events"]["danmaku"].update(enabled=True, probability=100)
        app.cfg["events"]["gift"].update(enabled=True, merge_window=0)
        self.room.transport(True, self.room.tracks["demo"]["duration"])
        self.room.state()
        app.pipe._next_concert_reply = float("inf")
        for uid in (11, 12):
            app.pipe.on_event(dict(type="danmaku", text="你好", uid=uid, name="观众"))
        app.pipe.on_event(dict(type="gift", gift="小花花", paid=True, value=.1, num=1, uid=13, name="小鱼"))
        self.assertEqual(len(app.pipe.jobs), 3)
        self.assertFalse(any(app.pipe._speech_blocked(job) for job in app.pipe.jobs))
        self.room.control(dict(action="next"))
        self.assertTrue(all(app.pipe._speech_blocked(job) for job in app.pipe.jobs))
        self.assertTrue(self.room.state()["playing"])

    async def test_gift_repertoire(self):
        self.assertEqual(self.room.state()["gift_songs"], [])
        expected = ["雨爱", "海屿你", "晴天", "情歌", "起风了", "爱错", "知我", "几分之几", "我们的明天"]
        for title in reversed(expected):
            await self.upload(title=title)
        room = Concert(self.room.root)
        rows = room.state()["gift_songs"]
        self.assertEqual([title for _, title in rows], expected)
        self.assertEqual(dict(rows), GIFT_SONGS)
        app, _ = make_app()
        app._is_concert = lambda: True
        app.bili.is_following = AsyncMock(side_effect=RuntimeError("未登录"))
        for uid, (gift, title) in enumerate(rows, 1):
            room.event(dict(type="gift", gift=gift, uid=uid, num=1), app)
            self.assertEqual(room.state()["queue"][-1], title)
        app.bili.is_following.assert_not_called()
        self.assertEqual(room.state()["queue"], expected)
        for title in expected:
            room.advance()
            self.assertEqual(room.state()["song"]["title"], title)

    async def test_gift_without_follow_and_deduplicates_by_uid(self):
        await self.upload(title="雨爱")
        await self.upload(title="海屿你")
        app,_=make_app()
        app._is_concert=lambda:True
        app.bili.is_following=AsyncMock(return_value=False)
        gift=dict(type="gift", gift="小花花", uid=8, name="鲸鱼", num=1)
        def send(**changes):
            self.room.event({**gift,**changes},app)
        send(test=True)
        send(uid=0)
        send(num=0)
        send(gift="其他礼物")
        self.assertEqual(self.room.state()["queue"],[])
        send(gift_tid="123")
        self.assertEqual(self.room.state()["queue"],["雨爱"])
        app.bili.is_following.assert_not_called()
        send(gift="牛哇牛哇")
        send(uid=9,gift="牛哇牛哇")
        self.assertEqual(self.room.state()["queue"],["雨爱","海屿你"])
        self.room.advance()
        send(gift_tid="123")
        self.assertEqual(self.room.state()["queue"],["海屿你"])
        send(gift_tid="124")
        self.assertEqual(self.room.state()["queue"],["海屿你","雨爱"])
        for uid in range(10,25):
            send(uid=uid)
        self.assertEqual(len(self.room.queue),16)
        self.assertIn("已满",self.room.state()["notice"])
        self.room.clear_queue()
        self.room.event(dict(type="danmaku", text="点歌+雨爱"))
        self.assertNotIn("关注",self.room.state()["notice"])
        self.assertEqual(self.room.state()["queue"],[])

    async def test_interruption_respects_manual_transport(self):
        r=self.room
        r.transport(True,10)
        r.speech_event("speak",dict(id=5,text="谢谢",env=[.5],fps=30))
        frozen=r.state()["pos"]
        self.assertFalse(r.state()["playing"])
        r.speech_event("speak_env",dict(id=5,env=[.8]))
        r.speech_event("speak_end",dict(id=4))
        await asyncio.sleep(.04)
        self.assertEqual(r.state()["speech"]["env"],[.5,.8])
        self.assertEqual(r.state()["pos"],frozen)
        r.speech_event("speak_end",dict(id=5))
        self.assertTrue(r.state()["playing"])
        self.assertLess(r.state()["pos"]-frozen,.03)
        r.speech_event("speak",dict(id=6,text="你好"))
        r.control(dict(action="pause"))
        r.control(dict(action="seek",pos=7))
        r.speech_event("speak_end",dict(id=6))
        self.assertFalse(r.state()["playing"])
        self.assertEqual(r.state()["pos"],7)

    async def test_pipeline_thanks_and_chat_resume(self):
        app,_=make_app()
        app._is_concert=lambda:True
        app.concert=self.room
        app.cfg["events"]["gift"].update(enabled=True,merge_window=3)
        app.cfg["events"]["danmaku"].update(enabled=True,probability=100)
        app.cfg["tts"].update(enabled=True,stream_enabled=False)
        app.cfg["events"]["guard"]["enabled"]=True
        app.cfg["fixed_replies"]=[dict(keywords="在吗",reply="在呀")]
        heard=[]
        def push(kind,data):
            if kind.startswith("speak"):
                self.room.speech_event(kind,data)
            if kind=="speak":
                self.assertFalse(self.room.state()["playing"])
                heard.append(data["text"])
        app.push=push
        app.player.play_blocking=Mock()
        pipe=app.pipe
        tasks=[asyncio.create_task(worker()) for worker in (pipe._gen_worker,pipe._synth_worker,pipe._play_worker)]
        self.room.transport(True,8)
        try:
            gift=dict(type="gift",name="星河",gift="星星",num=1,uid=30,paid=True)
            pipe.on_event(dict(gift,value=4))
            self.assertFalse(pipe.jobs)
            pipe.on_event(dict(gift,value=6))
            pipe.on_event(dict(type="guard",uid=42,name="海风",guard="舰长",level=3,num=1))
            pipe.on_event(dict(type="danmaku",uid=9,name="云",text="在吗"))
            await wait_until(lambda: len(heard)==3 and not self.room.speech)
            self.assertIn("星河",heard[0])
            self.assertIn("2个星星",heard[0])
            self.assertIn("海风",heard[1])
            self.assertIn("舰长",heard[1])
            self.assertEqual(heard[2],"在呀")
            self.assertTrue(self.room.state()["playing"])
            self.assertLess(self.room.elapsed(),8.2)
            app.songs.on_gift.assert_not_called()
            app.songs.on_danmaku.assert_not_called()
        finally:
            for task in tasks:task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)

    async def test_reject_missing_lyrics(self):
        self.assertFalse((await self.upload("singing", ""))["ok"])
        self.assertEqual(list(self.room.root.iterdir()), [])

    async def test_feiyu_protocol(self):
        calls = []
        async def service(req):
            self.assertEqual(req.headers["Authorization"], "Bearer local-test")
            path = req.path
            calls.append(path)
            if path == "/v1/capabilities":
                return web.json_response(dict(singing=dict(available=True),rvc=[dict(voice="feiyu",available=True)]))
            if path == "/v1/assets":
                self.assertIn("file", await req.post())
                return web.json_response(dict(id="abc"),status=201)
            if path in ("/v1/singing","/v1/voice-conversion"):
                body = await req.json()
                expected = dict(score_id="abc",lyrics="晚安") if path.endswith("singing") else dict(audio_id="abc")
                self.assertEqual(body,dict(voice="feiyu",**expected))
                return web.json_response(dict(id="xyz"),status=202)
            if path == "/v1/jobs/xyz":
                return web.json_response(dict(status="success"))
            if path == "/v1/jobs/xyz/audio":
                return web.Response(body=wav(),content_type="audio/wav")
            raise web.HTTPNotFound()

        fake = web.Application()
        fake.router.add_route("*","/{path:.*}",service)
        server = TestServer(fake)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.room.voice.base = str(server.make_url("")).rstrip("/")
        self.room.voice.key = "local-test"
        for kind in ("voice-conversion","singing"):
            song = (await self.upload(kind,title=kind))["song"]
            self.assertEqual(calls[-1],"/v1/jobs/xyz/audio")
            self.assertTrue(song["vocal"].endswith("/feiyu.wav"))
            self.assertNotIn(self.room.voice.key,json.dumps(self.room.state()))
            self.assertEqual((await self.client.get(song["vocal"])).status,200)

    async def test_program_mode(self):
        launcher = GameLauncher(dict(game=dict(active="concert")))
        self.assertIs(launcher.current(), launcher.program)
        self.assertIn(launcher.kind,PROGRAM_GAMES)
        r = await self.client.post("/api/concert/control",json=dict(action="theme",value="pink"))
        self.assertEqual((await r.json())["theme"], "pink")
        r = await self.client.post("/api/concert/control",json=dict(action="select",id="../"))
        self.assertEqual(r.status,400)


if __name__ == "__main__":
    unittest.main()

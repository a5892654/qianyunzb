"""Serve the local Fatfish arena and relay its live cues to Qianyin's narrator."""

import asyncio
import json
import os
from pathlib import Path
import time

from aiohttp import WSMsgType, web

from climb import REACTION_LIFETIME, VoiceCue
from climb_voice import ClimbPresenter

TITLE = "大肥鱼吞噬天地"
PERSONA = ("你是原创吞噬竞技游戏的直播选手。比自己小的物件和对手可以吃，吃了会变大，遇见更大的要闪。"
           "胜负欲强、嘴硬，顺风吹牛、翻车自嘲，跟观众开玩笑但不骂人、不索要礼物。"
           "根据实况即兴说短句，没发生的事别说成结果，不能照搬真人台词。")
OPERATION = "像边操作边自言自语，说此刻要找小东西涨体型、绕开危险或躲对手。只说最关键的一点，别宣称已经吃到。"
STAGES = ("城市街道", "繁华城区", "摩天都市", "海陆边际", "近地轨道", "行星游廊", "恒星熔炉", "宇宙星河")
CAST = ("大肥鱼", "克劳德", "大肥龙")
GIFTS = {"feast": "投喂鱼粮", "dash": "涡轮冲刺", "ward": "泡泡护盾", "meteor": "星雨空投",
         "banana": "香蕉皮", "ink": "墨汁弹", "vortex": "黑洞陷阱", "rival": "对手加餐"}
HAZARDS = {"impact": "坠物预警", "slow": "减速地带", "cache": "限时补给", "hunt": "对手猎食",
           "banana": "香蕉皮", "vortex": "黑洞牵引", "ink": "墨汁遮视野"}
ASSETS = {"index.html", "style.css", "app.mjs", "world.mjs", "scene.mjs", "models.mjs",
          "vendor/three.core.min.js", "vendor/three.module.min.js"}
INPUTS = {"投喂", "加速", "上", "下", "左", "右", "助攻", "捣蛋", "香蕉皮", "墨汁", "墨汁弹",
          "黑洞", "黑洞陷阱", "对手加餐", "给对手加餐"}
EFFECT_NAMES = {"impact": "坠物", "slow": "减速区", "cache": "三倍补给", "hunt": "猎食警报"}
RESULT_HOLD = 8.0


def small_int(value, maximum):
    return value if type(value) is int and 0 <= value <= maximum else None


class FatfishSession:
    def __init__(self, app, base_dir):
        self.app = app
        self.assets = Path(os.environ.get("FATFISH_GAME_DIR") or Path(base_dir).parent / "fatfish-world") / "dist"
        self.socket = None
        self.enabled = False
        self.reset_on_connect = False
        self.state = {}
        self.touched_at = float("-inf")
        self.result_until = 0.0
        self.epoch = 0
        self.opening = False
        self.reaction = None
        self.operation_at = float("-inf")

    @property
    def available(self):
        return all((self.assets / file).is_file() for file in ASSETS)

    @property
    def connected(self):
        return self.socket is not None and not self.socket.closed and time.monotonic() - self.touched_at < 8

    @property
    def playing(self):
        return self.enabled and self.connected and self.state.get("state") == "running"

    @property
    def narrating(self):
        return (self.app._active_game() == "fatfish" and self.enabled and self.connected
                and self.app.cfg.get("fatfish", {}).get("narrate", True) and not self.app.pipe.paused
                and (self.playing or self.state.get("state") == "lost" and time.monotonic() < self.result_until))

    def invalidate(self):
        self.epoch += 1
        self.reaction = None
        self.opening = False
        self.result_until = 0
        self.operation_at = float("-inf")

    async def send(self, message, socket=None):
        socket = socket if socket is not None else self.socket
        if socket is not None and not socket.closed:
            try:
                await socket.send_json(message)
            except (OSError, RuntimeError):
                pass

    def control(self, enabled, *, reset=False):
        self.enabled = enabled
        if not enabled or reset:
            self.invalidate()
        self.reset_on_connect = bool(enabled and reset and not self.connected)
        if self.socket is not None and not self.socket.closed:
            asyncio.create_task(self.send({"kind": "control", "running": enabled, "reset": reset}, self.socket))

    def receive_state(self, data):
        phase, cast = small_int(data.get("phase"), 7), small_int(data.get("cast"), 2)
        run = small_int(data.get("run"), 0xFFFFFFFF)
        state = data.get("state")
        total = small_int(data.get("total"), 10**9)
        eaten = small_int(data.get("eaten"), 10**7)
        if None in (phase, cast, run, total, eaten) or state not in ("ready", "running", "paused", "lost"):
            return
        now = time.monotonic()
        previous = self.state
        if run != previous.get("run"):
            self.invalidate()
        if state == "running" and (previous.get("state") != state or run != previous.get("run")):
            self.opening = True
        if state == "paused" and previous.get("state") == "running":
            self.invalidate()
        if state == "lost" and previous.get("state") != "lost":
            self.result_until = now + RESULT_HOLD
        hazard = data.get("hazard")
        self.state = {"run": run, "state": state, "phase": phase, "cast": cast, "total": total,
                      "eaten": eaten, "hazard": hazard if isinstance(hazard, str) and hazard in HAZARDS else "",
                      "shield": data.get("shield") is True}
        self.touched_at = now

    def receive_cue(self, data):
        if not self.narrating or data.get("run") != self.state.get("run"):
            return
        cue = data.get("cue")
        phase = small_int(data.get("phase"), 7)
        kind = data.get("id")
        kind = kind if isinstance(kind, str) else ""
        emotion, priority = "开心", 1
        if cue == "stage" and phase is not None:
            fact, priority = f"镜头拉远，已经在{STAGES[phase]}继续吃", 3
        elif cue == "gift" and kind in GIFTS:
            fact = f"观众刚触发了{GIFTS[kind]}，道具已在赛场生效或进入预警"
        elif cue == "hazard" and kind in EFFECT_NAMES:
            fact, emotion = f"赛场刚发出{EFFECT_NAMES[kind]}的预警", "惊讶"
        elif cue == "prank" and kind in GIFTS:
            result = "被泡泡护盾挡住" if data.get("blocked") is True else "刚生效"
            fact, emotion, priority = f"观众的{GIFTS[kind]}{result}", "惊讶", 2
        elif cue == "ko":
            hunter, prey = small_int(data.get("hunter"), 2), small_int(data.get("prey"), 2)
            if hunter is None or prey is None:
                return
            self_cast = self.state.get("cast")
            who = "自己" if prey == self_cast else CAST[prey]
            by = "自己" if hunter == self_cast else CAST[hunter]
            fact, emotion, priority = f"{by}吃掉了{who}", "震惊", 5 if prey == self_cast else 3
        elif cue == "champion":
            fact, priority = "刚吃完八章，成为星河霸主", 5
        elif cue == "combo":
            count = small_int(data.get("count"), 10**6)
            if not count or count < 20:
                return
            fact = f"刚刚连续吞噬了{count}件物品，连吃还在继续"
        else:
            return
        now = time.monotonic()
        if self.reaction and now < self.reaction[1].expires and priority < self.reaction[0]:
            return
        self.reaction = (priority, VoiceCue("reaction", fact, emotion, now + REACTION_LIFETIME, self.epoch))

    def take_voice(self):
        if self.reaction:
            _, cue = self.reaction
            self.reaction = None
            if cue.expires > time.monotonic():
                return cue
        if self.opening and self.playing:
            self.opening = False
            stage = STAGES[self.state["phase"]]
            return VoiceCue("opening", f"本局在{stage}开吃，靠吃比自己小的物件变大，要跟两名对手抢食",
                            "开心", time.monotonic() + REACTION_LIFETIME, self.epoch)
        return None

    def take_operation_voice(self):
        now = time.monotonic()
        if not self.playing or self.opening or now < self.operation_at:
            return None
        self.operation_at = now + 5
        s = self.state
        fact = f"自己正在{STAGES[s['phase']]}游走，累计吃了{s['eaten']}件，准备找比自己小的目标"
        if s["hazard"]:
            fact += "，当前有" + HAZARDS[s["hazard"]]
        if s["shield"]:
            fact += "，手上有泡泡护盾"
        return VoiceCue("operation", fact, "", now + 12, self.epoch)

    def voice_remaining(self, cue):
        if not self.narrating or cue.epoch != self.epoch or cue.kind == "operation" and not self.playing:
            return 0
        return max(0, cue.expires - time.monotonic())

    def on_live_event(self, event):
        if not self.playing or self.app._active_game() != "fatfish" or event.get("test"):
            return
        kind = event.get("type")
        payload = {"type": kind, "name": str(event.get("name") or "观众")[:40]}
        if kind == "danmaku":
            text = str(event.get("text") or "").strip()
            if text.lstrip("#!！") not in INPUTS:
                return
            payload["text"] = text
        elif kind in ("gift", "guard", "superchat"):
            payload.update(gift=str(event.get("gift") or "")[:70], count=event.get("num", 1))
        else:
            return
        asyncio.create_task(self.send({"kind": "live", "event": payload}, self.socket))


def bind_fatfish(routes, app):
    session = app.fatfish

    @routes.get("/fatfish/")
    @routes.get("/fatfish/{file:.+}")
    async def assets(request):
        file = request.match_info.get("file", "index.html")
        if file not in ASSETS or not (session.assets / file).is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(session.assets / file, headers={"Cache-Control": "no-cache"})

    @routes.get("/api/fatfish/control")
    async def control(request):
        if request.headers.get("Origin") != f"http://{request.host}":
            raise web.HTTPForbidden()
        if app._active_game() != "fatfish":
            raise web.HTTPConflict(text="请先在千音选择大肥鱼吞噬天地")
        socket = web.WebSocketResponse(heartbeat=10, max_msg_size=4096)
        await socket.prepare(request)
        previous = session.socket
        session.socket = socket
        session.state = {}
        session.touched_at = time.monotonic()
        session.invalidate()
        if previous is not None and not previous.closed:
            await previous.close(code=4001)
        try:
            reset, session.reset_on_connect = session.reset_on_connect, False
            await session.send({"kind": "control", "running": session.enabled, "reset": reset}, socket)
            async for frame in socket:
                if session.socket is not socket or frame.type == WSMsgType.ERROR:
                    break
                if frame.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(frame.data)
                    if not isinstance(data, dict):
                        continue
                    if data.get("kind") == "state":
                        session.receive_state(data)
                    elif data.get("kind") == "cue":
                        session.receive_cue(data)
                except (TypeError, ValueError):
                    continue
        finally:
            if session.socket is socket:
                session.socket = None
                session.invalidate()
        return socket


async def run_fatfish(app):
    session = app.fatfish
    presenter = ClimbPresenter(app, game=session, persona=PERSONA, operation=OPERATION, status_attr="fatfish_ai_status")
    was_voicing = False
    status = None
    warmup = None
    try:
        while True:
            await asyncio.sleep(.1)
            active = session.narrating
            tts = app.cfg["tts"].get("enabled", True)
            if active and tts and not was_voicing and app.engine_idle:
                warmup = asyncio.create_task(app.start_engine_for_live())
            was_voicing = active and tts
            ready = not tts or (app.engine_ready.is_set() and app.pipe.tts_ready.is_set())
            if active and ready:
                presenter.tick(time.monotonic())
            else:
                presenter.suspend()
            current = (session.socket, bool(app.bili.connected))
            if current != status:
                status = current
                await session.send({"kind": "status", "live": current[1], "ready": True})
    finally:
        await presenter.close()
        if warmup is not None:
            warmup.cancel()
            await asyncio.gather(warmup, return_exceptions=True)


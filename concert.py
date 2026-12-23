"""Shared transport for the concert controls, OBS and the internal broadcast renderer."""
import asyncio
import json
import math
import os
from pathlib import Path
import re
import shutil
import time
import uuid

import aiohttp
from aiohttp import web
import miniaudio

import config
import live2d

AUDIO = {".wav", ".mp3", ".ogg", ".flac"}
GIFT_SONGS = {
    "小花花": "雨爱",
    "牛哇牛哇": "海屿你",
    "人气票": "晴天",
    "棒棒糖": "情歌",
    "打call": "起风了",
    "比心": "爱错",
    "真好听": "知我",
    "这个好诶": "几分之几",
    "幸运泡泡": "我们的明天",
}
LARGE_GIFT = 10
INTERACTION_SECONDS = 20
DEMO = dict(id="demo", title="听海的呼吸", artist="大肥鱼 · 合成试听", duration=28.8,
            vocal="/static/concert/vocal.ogg", backing="/static/concert/tide.ogg",
            lines=[[4.8,"月光落在浪花里"], [9.6,"小鱼游过星河去"],
                   [14.4,"把这首歌送给你"], [19.2,"陪我听海的呼吸"], [24,""]])


def clip_info(path):
    try:
        duration = miniaudio.get_file_info(str(path)).duration
    except Exception as exc:
        raise ValueError("无法读取音频，请重新导出 WAV、MP3、FLAC 或 OGG") from exc
    if not .1 <= duration <= 900:
        raise ValueError("单曲长度需在 0.1 秒到 15 分钟之间")
    return duration


class Feiyu:
    """Only the local service gets the bearer token. It never goes back to the UI."""
    def __init__(self):
        self.base = os.getenv("FEIYU_BASE_URL", "http://127.0.0.1:9880").rstrip("/")
        self.key = os.getenv("FEIYU_API_KEY", "")

    async def request(self, endpoint, *, output=None, **kwargs):
        headers = {"Authorization": "Bearer " + self.key} if self.key else {}
        method = "POST" if kwargs else "GET"
        try:
            async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=120, sock_connect=4)) as client:
                async with client.request(method, self.base + "/v1/" + endpoint, allow_redirects=False, **kwargs) as r:
                    if r.status in (401, 403):
                        raise ValueError("声音服务鉴权失败，请检查 FEIYU_API_KEY")
                    if r.status not in (200, 201, 202):
                        raise ValueError(f"声音服务返回 {r.status}，请检查模型配置与输入文件")
                    if output:
                        with output.open("wb") as f:
                            async for block in r.content.iter_chunked(262144):
                                if f.tell() + len(block) > 160*1024**2:
                                    raise ValueError("生成音频过大")
                                f.write(block)
                        return
                    return await r.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise ValueError("肥鱼声音服务未连接，请检查服务地址和运行状态") from exc

    async def generate(self, kind, source, lyrics, output):
        caps = await self.request("capabilities")
        if not any(item.get("available") and item.get("voice") == "feiyu" for item in caps.get("rvc", [])):
            raise ValueError("声音服务未配置肥鱼 RVC")
        if kind == "singing" and not caps.get("singing", {}).get("available"):
            raise ValueError("按谱演唱需要启用 SoulX-Singer 并配置已对齐参考")
        with source.open("rb") as file:
            asset = await self.request("assets", data={"file": file})
        payload = {"voice": "feiyu"}
        if kind == "singing":
            payload.update(score_id=asset["id"], lyrics=lyrics)
        else:
            payload.update(audio_id=asset["id"])
        job = await self.request(kind, json=payload)
        if not re.fullmatch("[0-9a-zA-Z_-]+", job["id"]):
            raise ValueError("声音服务返回的任务编号无效")
        path = "jobs/" + job["id"]
        async with asyncio.timeout(1800):
            while True:
                row = await self.request(path)
                if row["status"] == "success":
                    await self.request(path + "/audio", output=output)
                    return
                if row["status"] not in ("running", "queued"):
                    raise ValueError("生成未完成，请检查声音服务任务 " + job["id"])
                await asyncio.sleep(1)


class Concert:
    def __init__(self, root=None):
        self.root = Path(root or Path(config.BASE_DIR)/"concert-library")
        self.tracks = {"demo": DEMO}
        for path in sorted(self.root.glob("*/song.json"), key=lambda p: p.stat().st_mtime):
            try:
                song = json.loads(path.read_text(encoding="utf8"))
                if (song["id"] == path.parent.name and re.fullmatch("[0-9a-f]{32}",song["id"])
                        and (path.parent / Path(song["vocal"]).name).is_file()
                        and (not song.get("backing") or (path.parent / Path(song["backing"]).name).is_file())):
                    self.tracks[song["id"]] = song
            except (OSError, ValueError, KeyError):
                continue
        self.current = list(self.tracks)[-1]
        self.queue = []
        self.by = ""
        self.theme = "auto"
        self.volume = .65
        self.playing = False
        self._break_until = None
        self.position = self.started = self.obs_until = 0
        self.program = False
        self.revision = 0
        self.voice = Feiyu()
        self.busy = False
        self.cheer = 0
        self.avatar = None
        self.speech = None
        self.changed = asyncio.Event()
        self.notice = ""
        self.notice_until = 0
        self._gift_ids = {}

    def skin(self):
        if self.avatar is None:
            cfg = dict(config.DEFAULTS["live2d"])
            live2d.switch_model(cfg, "DeepSeek免费公皮")
            cfg.update(enabled=True, lipsync=True, blink=True, breath=True, sway=True, bubble=False)
            self.avatar = cfg
        return self.avatar

    def elapsed(self):
        if not self.playing or self.speech or self._break_until is not None:
            return self.position
        return self.position + (time.monotonic() - self.started)

    @property
    def interacting(self):
        return self.playing and self._break_until is not None and time.monotonic() < self._break_until

    def _tick(self):
        if not self.playing or self.speech:
            return
        now = time.monotonic()
        if self._break_until is None:
            duration = self.tracks[self.current]["duration"]
            end = self.started + (duration - self.position)
            if now < end:
                return
            # Anchor to the song's end, independent of how many clients poll the room.
            self._break_until = end + INTERACTION_SECONDS
            self.position = duration
            self._changed()
        if now >= self._break_until:
            self.advance()

    def _changed(self):
        self.revision += 1
        self.changed.set()
        self.changed = asyncio.Event()

    def speech_event(self, kind, data):
        # playing tracks the operator's intent, including manual pauses during a reply.
        if kind == "speak":
            self._tick()
            self.position = self.elapsed()
            self.speech = dict(id=data["id"], text=data["text"], fps=data.get("fps",30),
                               env=list(data.get("env") or []), pos=-1, at=time.monotonic())
            self._changed()
        elif self.speech and self.speech["id"] == data.get("id"):
            if kind == "speak_env":
                self.speech["env"].extend(data["env"])
            elif kind == "speak_pos":
                self.speech.update(pos=data["pos"], at=time.monotonic())
            elif kind == "speak_end":
                self.speech = None
                if self._break_until is None:
                    self.started = time.monotonic()
                else:
                    self._tick()
                self._changed()

    def transport(self, play, pos=None):
        now = time.monotonic()
        if pos is not None:
            self._break_until = None
        elif self._break_until is not None and not self.playing:
            # Only an explicit pause freezes the countdown. Talking does not.
            self._break_until += now - self.started
        self.position = self.elapsed() if pos is None else pos
        self.started = now
        self.playing = play
        self._changed()

    def _next_id(self):
        if self.queue:
            return self.queue[0][0]
        # Skip the practice song once a real repertoire has been imported.
        ids = list(self.tracks)[1:] or ["demo"]
        return ids[(ids.index(self.current)+1) % len(ids)] if self.current in ids else ids[0]

    def advance(self):
        if self.queue:
            self.current, self.by, _ = self.queue.pop(0)
        else:
            self.current = self._next_id()
            self.by = ""
        self.transport(True, 0)

    def state(self):
        self._tick()
        intermission = None
        if self._break_until is not None:
            now = time.monotonic() if self.playing else self.started
            upcoming = self.tracks[self._next_id()]
            intermission = dict(duration=INTERACTION_SECONDS, seconds=max(0, math.ceil(self._break_until - now)),
                                next={k:upcoming[k] for k in ("id","title","vocal","backing")})
        speech = None
        if self.speech:
            speech = dict(self.speech)
            age = time.monotonic() - speech.pop("at")
            if speech["pos"] >= 0:
                speech["pos"] += min(age,.28)
        available = {song["title"] for song in self.tracks.values()}
        return dict(song=self.tracks[self.current], by=self.by, pos=self.elapsed(),
                    playing=self.playing and not self.speech and intermission is None,
                    requested_playing=self.playing, intermission=intermission,
                    speech=speech, gift_songs=[[gift,title] for gift,title in GIFT_SONGS.items() if title in available],
                    notice=self.notice if time.monotonic()<self.notice_until else "",
                    revision=self.revision, volume=self.volume, theme=self.theme, program=self.program,
                    obs=time.monotonic() < self.obs_until, cheer=self.cheer,
                    queue=[self.tracks[k]["title"] for k,_,_ in self.queue],
                    library=[dict(id=k, title=v["title"]) for k,v in self.tracks.items()])

    def notify(self, text):
        self.notice = text
        self.notice_until = time.monotonic()+5

    def _queue_gift(self, app, uid, name, title):
        key = next((k for k,v in reversed(self.tracks.items()) if v["title"] == title), None)
        if not key:
            self.notify(f"《{title}》暂未上架")
        elif len(self.queue)>=16:
            self.notify("点唱队列已满")
        elif any(entry[2] == uid for entry in self.queue):
            self.notify(f"{name} 已有一首待唱")
        else:
            self.queue.append((key, name, uid))
            self.notify(f"{name} 点了《{title}》")
            app.push("log", {"level":"info","msg":self.notice})

    def clear_queue(self):
        self.queue.clear()

    def event(self, ev, app=None):
        kind = ev.get("type")
        if kind == "gift":
            # B 站可能重发同一笔礼物。连击消息按一笔点唱处理。
            tid = str(ev.get("gift_tid") or "")
            now = time.monotonic()
            if tid and tid != "0" and not ev.get("test"):
                self._gift_ids = {k:v for k,v in self._gift_ids.items() if v>now}
                if tid in self._gift_ids:
                    return True
                self._gift_ids[tid] = now+180
            title = GIFT_SONGS.get(str(ev.get("gift","")).strip())
            uid = str(ev.get("uid") or "")
            if title and app and not ev.get("test") and int(ev.get("num",1))>0:
                if not uid.isdecimal() or int(uid)<=0:
                    self.notify("无法识别点歌用户 · 请主播检查登录")
                else:
                    name = str(ev.get("name") or "观众")[:12]
                    self._queue_gift(app, uid, name, title)
        if kind in ("gift", "guard", "superchat"):
            self.cheer += 1
        if kind != "danmaku":
            return False
        text = str(ev.get("text","")).strip()
        if text in ("打call", "应援", "安可"):
            self.cheer += 1
            return True
        match = re.fullmatch(r"[!！#]?(?:点唱|点歌|唱歌)[+＋:：\s]*(.+)", text)
        if not match:
            return False
        self.notify("送歌单上对应的礼物即可点歌")
        return True

    def control(self, d):
        op = d.get("action")
        if op in ("seek", "volume"):
            value = float(d["pos" if op == "seek" else "value"])
            if not math.isfinite(value):
                raise ValueError("参数无效")
        if op == "play":
            self.transport(True)
        elif op == "pause":
            self.transport(False)
        elif op == "next":
            self.advance()
        elif op == "seek":
            self.transport(self.playing, min(self.tracks[self.current]["duration"],max(0,value)))
        elif op == "volume":
            self.volume = min(1,max(0,value))
        elif op == "theme" and d.get("value") in ("auto","blue","pink","green"):
            self.theme = d["value"]
        elif op in ("select", "queue") and d.get("id") in self.tracks:
            if op == "queue":
                if len(self.queue) >= 16:
                    raise ValueError("点唱队列已满")
                self.queue.append((d["id"], "主播", None))
            else:
                self.current, self.by = d["id"], ""
                self.transport(True, 0)
        elif op == "clear":
            self.clear_queue()
        elif op == "cheer":
            self.cheer += 1
        else:
            raise ValueError("无效的歌房指令")

    async def add(self, request, folder):
        reader = await request.clone(client_max_size=129*1024**2).multipart()
        data, files = {}, {}
        total = 0
        async for field in reader:
            key = field.name
            if key in ("title","kind","lyrics"):
                content = bytearray()
                while block := await field.read_chunk(8192):
                    content.extend(block)
                    if len(content) > 16384:
                        raise ValueError("曲目信息过长")
                data[key] = content.decode("utf8").strip()[:4096]
            elif key in ("source","backing") and field.filename:
                ext = Path(field.filename).suffix.lower()
                if ext not in AUDIO and (key != "source" or ext not in (".mid",".midi",".abc")):
                    raise ValueError("不支持的文件类型")
                files[key] = folder/(key+ext)
                with files[key].open("wb") as f:
                    while block := await field.read_chunk(262144):
                        total += len(block)
                        if total > 128*1024**2:
                            raise ValueError("音频与伴奏总计不能超过 128 MB")
                        f.write(block)
        source, backing = files.get("source"), files.get("backing")
        kind = data.get("kind")
        lyrics = data.get("lyrics","")
        allowed = {"local": AUDIO, "singing": {".mid",".midi",".abc"}, "voice-conversion": {".wav",".flac"}}
        if not source or source.suffix not in allowed.get(kind, set()) or not data.get("title"):
            raise ValueError("请填写歌名并选择与制作方式匹配的文件")
        if kind == "singing" and not lyrics:
            raise ValueError("请填写与乐谱对应的中文歌词")
        duration = await asyncio.to_thread(clip_info,backing) if backing else 0
        vocal = source
        if kind != "local":
            vocal = folder/"feiyu.wav"
            await self.voice.generate(kind, source, lyrics, vocal)
            source.unlink()
        duration = max(duration,await asyncio.to_thread(clip_info,vocal))
        url = "/api/concert/media/"+folder.name+"/"
        song = dict(id=folder.name,title=data["title"][:48],duration=duration,
                    artist="本地音轨" if kind=="local" else "肥鱼 · AI 演唱",
                    vocal=url+vocal.name,backing=url+backing.name if backing else "",lines=[])
        (folder/"song.json").write_text(json.dumps(song,ensure_ascii=False),encoding="utf8")
        self.tracks[song["id"]] = song
        return song


def bind_concert(routes, app, page):
    room = app.concert

    @routes.get("/concert")
    async def concert_page(_):
        return page("concert/index.html")

    @routes.get("/api/concert/state")
    async def state(request):
        if request.query.get("obs") == "1":
            room.obs_until = time.monotonic()+1.6
        if request.query.get("since") == str(room.revision):
            delay = .1 if room.speech else .22
            if room.playing and not room.speech:
                remaining = (room._break_until - time.monotonic() if room._break_until is not None
                             else room.tracks[room.current]["duration"] - room.elapsed())
                delay = min(delay, max(0, remaining))
            try:
                await asyncio.wait_for(room.changed.wait(), delay)
            except asyncio.TimeoutError:
                pass
        return web.json_response(room.state(), headers={"Cache-Control":"no-store"})

    @routes.post("/api/concert/control")
    async def control(request):
        try:
            room.control(await request.json())
            return web.json_response({"ok":True, **room.state()})
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            return web.json_response({"ok":False,"error":str(e)},status=400)

    @routes.get("/api/concert/media/{id}/{file}")
    async def media(request):
        key, name = request.match_info["id"], request.match_info["file"]
        if key not in room.tracks or not re.fullmatch(r"(?:source|feiyu|backing)\.(?:mp3|wav|ogg|flac)",name):
            raise web.HTTPNotFound()
        return web.FileResponse(room.root/key/name, headers={"X-Content-Type-Options":"nosniff"})

    @routes.post("/api/concert/import")
    async def add(request):
        if room.busy:
            return web.json_response({"ok":False,"error":"已有曲目正在制作"},status=409)
        room.busy = True
        folder = room.root / uuid.uuid4().hex
        try:
            folder.mkdir(parents=True)
            song = await room.add(request,folder)
            return web.json_response({"ok":True,"song":song})
        except (ValueError, KeyError, OSError, TimeoutError, TypeError, AssertionError) as e:
            return web.json_response({"ok":False,"error":str(e) or "生成超时"},status=400)
        finally:
            if folder.name not in room.tracks:
                shutil.rmtree(folder,ignore_errors=True)
            room.busy = False

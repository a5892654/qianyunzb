import asyncio
import collections
import ctypes
import io
import json
import logging
import os
import re
import socket
import subprocess
import sys
import time
import uuid
import webbrowser

from aiohttp import web, WSMsgType, ClientSession

import config
import live2d
import styles
import tts_models
import tts_voices
from bili import BiliLive, QrLogin, SmsLogin
from brain import Brain, default_qoder_exe, list_qoder_models
from dtgame.bridge import BridgeError, GameBridge
from dtgame.games import GameLauncher
from dtgame.launcher import find_godot
from dtgame.player import Player as DTPlayer
from dtgame.rice import RiceTracker
from dtgame.stardew import StardewGame, StardewPlayer
from dtgame.sts2 import STS2Game, STS2Player
from gift_banner import GiftBanner
from birthday import BirthdayNotifier
from live_rice import RiceCounter, ai_context as rice_ai_context, validate_settings as validate_rice_settings
from live_broadcast import Broadcast
from live_marquee import validate_settings as validate_marquee_settings
from live_theme import preview_jpeg as theme_preview_jpeg, validate_settings as validate_theme_settings
from live_schedule import DailyBroadcastSchedule
from live_livehime import LivehimeController
from live_context import rice_question
from pipeline import Pipeline
from songs import SongManager
from netease import CAPTCHA_ID, DEVICE_APP_ID
from tts import GsvEngine, Player
from wage import WageEngine, WagePlayer, preview_jpeg as wage_preview_jpeg, validate_settings as validate_wage_settings
from wage_audio import WageSfx, SOUNDS as WAGE_SOUNDS
from climb import (BONUS_EVENTS, Climb, FOLLOW_EFFECTS, GIFTS, GUARD_EFFECTS,
                   TITLE as CLIMB_TITLE, validate_settings as validate_climb_settings)
from climb_web import bind_climb, climb_narrating, run_climb
from live_climb import ClimbScene
from concert import Concert, bind_concert
from fatfish_web import FatfishSession, TITLE as FATFISH_TITLE, bind_fatfish, run_fatfish
from wishlist import WishlistActions, validate_settings as validate_wishlist_settings

os.makedirs(config.LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    handlers=[logging.FileHandler(os.path.join(config.LOG_DIR, "app.log"), encoding="utf-8"),
              logging.StreamHandler(sys.stdout)])
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
log = logging.getLogger("app")

# aiohttp 默认只收 1MB 请求体，封面原图轻松超它；上限要比 5MB 的封面校验再宽一点。
MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_COVER_BYTES = 5 * 1024 * 1024
COVER_DIR = os.path.join(config.BASE_DIR, "covers")
COVER_UPLOAD_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
_COVER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")

_PHONE_RE = re.compile(r"\d{6,11}")

_CLIMB_GIFT_HINTS = {
    "boat": "大下坠时提前在空中接住",
    "step": "下一跳多一块更宽耐用的落脚板",
    "school": "鱼群护航 5 跳并给额外修正",
    "rocket": "立即点火向上推过几层",
    "magnet": "接下来 3 跳防滑，失手自动抓边",
    "feather": "摔落后拉回最高岩沿",
    "oil": "下次起跳蓄力漏力",
    "squall": "下次起跳被逆风推歪",
    "ink": "下次出杆墨团遮眼并推偏落点",
    "torpedo": "立即飞向打捞盆，命中把人掀飞",
}
_CLIMB_GIFT_TOPIC = re.compile(
    r"礼物|道具|效果|绑定|对应|送什么|送啥|送哪个|送哪种|上舰|上船|舰长|提督|总督|打捞|踏板|"
    r"鱼群|火箭|磁力|羽毛|打滑|逆风|墨团|鱼雷|心动卡|牛哇|薯条|打call|贴贴|千纸鹤|"
    r"流星雨|灯牌|小花花|饭团|关注|氮气|加速|应援|飞升", re.I)
_CLIMB_GIFT_ASK = re.compile(
    r"什么|啥|干[嘛吗]|作用|怎么|哪(个|些|种)|多少|吗|能|会|是不是|介绍|说下|说说|？|\?", re.I)


def _cover_path(name):
    name = str(name or "")
    if not _COVER_NAME.fullmatch(name):
        return None
    path = os.path.join(COVER_DIR, name)
    return path if os.path.isfile(path) else None


def _cover_problem(data):
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
    except Exception:
        return "这不是有效的图片文件"
    if width < 960 or height < 600:
        return f"封面尺寸至少 960×600，当前 {width}×{height}"
    return ""


def _sms_fail(e: Exception) -> str:
    """B站短信接口的报错原样给用户看，但兜底把手机号抹掉，别进日志。"""
    return _PHONE_RE.sub("<手机号>", str(e) or type(e).__name__)[:120]


class UiLogHandler(logging.Handler):
    def __init__(self, app):
        super().__init__(logging.WARNING)
        self.app = app

    def emit(self, record):
        if record.name in ("ai", "tts", "bili", "app"):
            self.app.push("log", {"level": "warn" if record.levelno < logging.ERROR else "error",
                                  "msg": record.getMessage()})


class App:
    def __init__(self):
        self.cfg = config.load()
        self.schedule = DailyBroadcastSchedule(self)
        self.loop = None
        self.ws = set()
        self.history = collections.deque(maxlen=300)
        self.brain = Brain(live_context=self.live_context)
        self.engine = GsvEngine()
        self.player = Player()
        self.bili = BiliLive(self.on_event, lambda m: self.push("log", {"level": "info", "msg": m}))
        self.pipe = Pipeline(self)
        self.songs = SongManager(self)
        self.wishlist = WishlistActions(self)
        self.qr = QrLogin()
        self.sms = SmsLogin()
        self.dt = None
        self.dt_task = None
        self.dt_resume_lock = asyncio.Lock()
        self.engine_ready = asyncio.Event()
        self._engine_booting = False
        self.engine_idle = False  # 没开播时主动卸掉流式语音引擎，开播/计划前再拉起
        self._engine_offline_since = None
        self.game = GameLauncher(self.cfg)
        self.rice = RiceCounter()
        self.wage = WageEngine(lambda: self.cfg.get("wage", {}), room_id=self.cfg.get("room_id"),
                               persist_path=os.path.join(config.BASE_DIR, "wage_state.json"))
        self.wage_sfx = WageSfx(self)
        self.climb = Climb(lambda: self.cfg.get("climb", {}))
        self.climb_scene = ClimbScene(self.climb, config.WEB_DIR)
        self.concert = Concert()
        self.fatfish = FatfishSession(self, config.BASE_DIR)
        self.gift_banner = GiftBanner()
        self.broadcast = Broadcast(self)
        self.birthday = BirthdayNotifier(self)
        self.livehime = LivehimeController(self)
        self.status = {}
        logging.getLogger().addHandler(UiLogHandler(self))

    # ---------- 推送到界面 ----------
    def push(self, kind, data):
        msg = {"kind": kind, "t": time.strftime("%H:%M:%S"), **data}
        if kind in ("speak", "speak_env", "speak_pos", "speak_end") and getattr(self,"concert",None):
            if self.concert.speech or (kind == "speak" and self._is_concert()):
                self.concert.speech_event(kind, data)
        if kind in ("speak", "speak_end", "overlay_config", "bye"):
            subtitles = getattr(getattr(self, "broadcast", None), "source_subtitles", None)
            if subtitles is not None:
                subtitles.event(kind, data)
        if kind == "event" and getattr(self, "broadcast", None):
            self.broadcast.theme.add_event(data)
        if kind in ("speak", "speak_end", "bye") and getattr(self, "wage", None) is not None and self._is_wage():
            try:
                self.wage.on_speak(kind, data)
            except Exception as error:
                log.warning("上班摸鱼台词同步失败：%s", error)
        if kind in ("event", "reply", "log"):
            self.history.append(msg)
        if kind == "log":
            print(f"[{msg['t']}] {data.get('msg')}", flush=True)
        elif kind == "reply":
            log.info("回复[%s] %s  <- %s", data.get("src"), data.get("text"), data.get("desc"))
        text = json.dumps(msg, ensure_ascii=False)
        for ws in list(self.ws):
            if not ws.closed:
                asyncio.ensure_future(ws.send_str(text))

    def on_event(self, ev):
        birthday = getattr(self, "birthday", None)
        if birthday is not None:
            birthday.handle(ev)
        self.rice_gift(ev)
        if getattr(self, "wage", None) is not None and self._is_wage():
            try:
                self.wage.on_event(ev)
            except Exception as error:
                log.warning("上班摸鱼互动处理失败：%s", error)
        climb = getattr(self, "climb", None)
        if (climb is not None and self._is_climb()
                and (climb.watchers or self.broadcast.capture.previewing)):
            climb.on_event(ev)
        if getattr(self, "fatfish", None) is not None:
            self.fatfish.on_live_event(ev)
        if getattr(self, "concert", None) and self._is_concert() and self.concert.event(ev, self):
            return
        self.pipe.on_event(ev)

    # ---------- 后台任务 ----------
    async def status_loop(self):
        while True:
            tts = self.cfg["tts"]
            if not tts.get("enabled", True):
                eng = "已关闭"
            elif tts.get("stream_enabled") and tts.get("qwen_enabled"):
                from dtgame import ttsd
                eng = ("在线" if await ttsd.alive(tts)
                       else "已卸载·待开播" if self.engine_idle
                       else "启动中" if not self.engine_ready.is_set() else "未启动")
            elif self.engine.lock.locked():
                eng = "合成中"
            else:
                a = await self.engine.alive(tts["api_url"])
                eng = {True: "在线", None: "忙碌", False: "未启动"}[a]
            ai = self.cfg["ai"]
            self.status = {
                "bili": ("已连接 " + str(self.bili.room_id)) if self.bili.connected else ("连接中…" if self.bili.client else "未连接"),
                "login": self.bili.login_name or "未登录",
                "ai": f"Qoder · {ai.get('qoder_model') or '默认'}" if ai.get("backend") != "openai" else f"API · {ai.get('openai_model')}",
                "engine": eng,
                "queue": len(self.pipe.jobs),
                "paused": self.pipe.paused,
                "speaking": bool(self.pipe.current),
            }
            self.push("status", {"status": self.status})
            await asyncio.sleep(2)

    async def startup(self):
        self.pipe.start()
        self.schedule.start()
        self.tasks = [asyncio.create_task(self.status_loop()), asyncio.create_task(self.songs.run()),
                      asyncio.create_task(self.brain.warm(self.cfg)), asyncio.create_task(self.wage_sfx.run()),
                      asyncio.create_task(self.broadcast.overlay_watchdog())]
        tts = self.cfg["tts"]
        idle_ok = bool(tts.get("enabled") and tts.get("auto_start")
                       and tts.get("qwen_enabled") and tts.get("stream_enabled"))
        if tts.get("enabled") and tts.get("auto_start") and not idle_ok:
            self.tasks.append(asyncio.create_task(self._ensure_engine()))
        elif idle_ok:
            # 没开播时不常驻 6.6G 内存 + 4.2G 显存，开播或计划到点前再拉起。
            self.engine_idle = True
            self.tasks.append(asyncio.create_task(self._watch_live_engine()))
        else:
            self.engine_ready.set()
        if self.cfg.get("auto_connect") and self.cfg.get("room_id"):
            asyncio.create_task(self.connect())
        if self._autoplay_enabled() and "--manual-dt" not in sys.argv:
            r = self.start_dt()
            if not r.get("ok"):
                self.push("log", {"level": "error", "msg": f"自动托管启动失败：{r.get('error')}"})

    async def _boot_engine(self):
        """先把语音引擎拉起来再去代打，否则开场几句会掉到系统语音。"""
        try:
            await self.engine.start(self.cfg["tts"],
                                    lambda m: self.push("log", {"level": "info", "msg": m}))
        except Exception as e:
            self.push("log", {"level": "error", "msg": f"语音引擎启动失败：{e}"})
        finally:
            self.engine_ready.set()

    async def _ensure_engine(self):
        """引擎就绪则复用；下播释放后重新热身。守卫避免重复拉起，托管靠 engine_ready 等它。"""
        if self.engine_ready.is_set() or self._engine_booting:
            return
        if not (self.cfg["tts"].get("enabled") and self.cfg["tts"].get("auto_start")):
            self.engine_ready.set()
            return
        self._engine_booting = True
        try:
            await self._boot_engine()
        finally:
            self._engine_booting = False

    LIVE_POLL_SECONDS = 30
    IDLE_UNLOAD_SECONDS = 300

    async def start_engine_for_live(self):
        """开播（含计划预热）时拉起流式语音；auto_start 关着就不动。"""
        if not (self.cfg["tts"].get("enabled") and self.cfg["tts"].get("auto_start")):
            return
        self.engine_idle = False
        if self.engine_ready.is_set() or self._engine_booting:
            return
        await self._ensure_engine()

    async def _unload_engine_idle(self):
        self.engine_idle = True
        await asyncio.to_thread(self.engine.stop, keep_comfyui=True)
        self.engine_ready.clear()
        self.push("log", {"level": "info", "msg":
            "当前没在直播，已释放流式语音引擎（约 6.6G 内存 / 4.2G 显存），开播会自动重新加载"})

    def _engine_power_action(self, info, now) -> str:
        """按平台直播状态决定引擎动作：start / unload / 空。读不到状态时什么都不做。"""
        known = bool(info.get("ok") and info.get("logged_in"))
        live = known and int(info.get("live_status") or 0) == 1
        if live:
            self._engine_offline_since = None
            return "start" if self.engine_idle else ""
        if not known:
            return ""
        fatfish = getattr(self, "fatfish", None)
        if self.cfg["tts"].get("enabled", True) and (
                (getattr(self, "climb", None) is not None and climb_narrating(self))
                or (fatfish is not None and fatfish.narrating)
                or (getattr(self,"concert",None) and self._is_concert() and self.concert.playing)):
            self._engine_offline_since = None
            return ""
        if self._engine_offline_since is None:
            self._engine_offline_since = now
        if not self.engine_idle and now - self._engine_offline_since >= self.IDLE_UNLOAD_SECONDS:
            return "unload"
        return ""

    async def _watch_live_engine(self):
        """开播就拉起流式语音，离线超过宽限期就卸掉，闲时不占内存和显存。"""
        live_before = None
        while True:
            try:
                info = await self.broadcast.account()
            except Exception as error:
                log.debug("读取直播状态失败：%s", error)
                info = {}
            action = self._engine_power_action(info, time.monotonic())
            if action == "start" and live_before is not True:
                # 只在「从没开播到开播」时自动拉起；直播中手动关掉的引擎不抢回来
                self.push("log", {"level": "info", "msg": "检测到开播，正在拉起流式语音引擎…"})
                await self.start_engine_for_live()
            elif action == "unload":
                await self._unload_engine_idle()
            known = bool(info.get("ok") and info.get("logged_in"))
            live_before = known and int(info.get("live_status") or 0) == 1
            await asyncio.sleep(self.LIVE_POLL_SECONDS)

    async def connect(self):
        self.push("log", {"level": "info", "msg": f"正在连接直播间 {self.cfg['room_id']} …"})
        try:
            await self.bili.start(self.cfg["room_id"], self.cfg.get("bili_cookie", ""))
        except Exception as e:
            self.push("log", {"level": "error", "msg": f"连接直播间失败：{e}"})

    # ---------- 游戏自动托管 ----------
    def _dt_bridge(self) -> GameBridge:
        c = self.cfg.get("dtgame", {})
        return GameBridge(c.get("bridge_host", "127.0.0.1"), int(c.get("bridge_port", 9787)),
                          grans_port=int(c.get("grans_bridge_port", 9788)))

    def _active_game(self) -> str:
        return str((self.cfg.get("game") or {}).get("active", "demontower"))

    def _is_stardew(self) -> bool:
        return self._active_game() == "stardew"

    def _is_sts2(self) -> bool:
        return self._active_game() == "sts2"

    def _is_wage(self) -> bool:
        return self._active_game() == "wage"

    def _is_concert(self):
        return self._active_game() == "concert"

    def _is_climb(self) -> bool:
        return self._active_game() == "climb"

    def _is_fatfish(self) -> bool:
        return self._active_game() == "fatfish"

    def _game_name(self) -> str:
        if self._is_concert():
            return "大肥鱼唱歌"
        if self._is_fatfish():
            return FATFISH_TITLE
        if self._is_climb():
            return CLIMB_TITLE
        if self._is_wage():
            return "上班摸鱼"
        if self._is_stardew():
            return "星露谷物语"
        if self._is_sts2():
            return "杀戮尖塔 2"
        return "恶魔之塔 Zero"

    async def sync_plan_cover(self, name):
        """按播放计划换本场直播间封面；失败只写日志，不影响直播。"""
        path = _cover_path(name)
        if path is None:
            self.push("log", {"level": "warn", "msg": "计划封面文件不存在，本次沿用直播间当前封面"})
            return {"ok": False, "error": "计划封面文件不存在"}
        try:
            result = await self.broadcast.update_cover(path)
        except Exception as error:
            result = {"ok": False, "error": str(error) or type(error).__name__}
        if result.get("ok"):
            self.push("log", {"level": "info", "msg": "直播间封面已按播放计划更换"})
        else:
            self.push("log", {"level": "warn",
                              "msg": f"直播间封面未能更换：{result.get('error') or '未知原因'}；继续开播"})
        return result

    def _game_cfg(self) -> dict:
        if self._is_concert():
            return {}
        if self._is_fatfish():
            return self.cfg.get("fatfish", {})
        if self._is_climb():
            return self.cfg.get("climb", {})
        if self._is_wage():
            return self.cfg.get("wage", {})
        if self._is_stardew():
            return self.cfg.get("stardew", {})
        if self._is_sts2():
            return self.cfg.get("sts2", {})
        return self.cfg.get("dtgame", {})

    def _autoplay_enabled(self) -> bool:
        if self._is_climb() or self._is_fatfish() or self._is_concert():
            return False
        if self._is_wage():
            return bool(self.cfg.get("wage", {}).get("enabled", True))
        return bool(self._game_cfg().get("enabled", True))

    def _dt_ai(self) -> dict:
        c = self.cfg.get("dtgame", {})
        ai = dict(self.cfg.get("ai", {}))
        ai["persona"] = styles.game_persona(self.cfg.get("ai", {}))
        ai["emotional_value"] = bool(self.cfg.get("interaction", {}).get("emotional_value", True))
        for key in ("openai_base", "openai_key", "openai_model"):
            if c.get(key):
                ai[key] = c[key]
        return ai

    def _stardew_ai(self) -> dict:
        c = self.cfg.get("stardew", {})
        ai = dict(self.cfg.get("ai", {}))
        ai["persona"] = styles.game_persona(self.cfg.get("ai", {}))
        ai["emotional_value"] = bool(self.cfg.get("interaction", {}).get("emotional_value", True))
        if str(c.get("openai_base") or "").strip() and str(c.get("openai_model") or "").strip():
            ai["backend"] = "openai"
        for key in ("openai_base", "openai_key", "openai_model"):
            if c.get(key):
                ai[key] = c[key]
        if c.get("persona"):
            ai["persona"] = c["persona"]
        for key in ("temperature", "max_tokens", "timeout", "tool_timeout"):
            if c.get(key) is not None:
                ai[key] = c[key]
        ai["narrate"] = bool(c.get("narrate", True))
        ai["step_interval"] = float(c.get("step_interval", 0.4))
        return ai

    def _sts2_ai(self) -> dict:
        c = self.cfg.get("sts2", {})
        ai = dict(self.cfg.get("ai", {}))
        ai["persona"] = styles.game_persona(self.cfg.get("ai", {}))
        ai["emotional_value"] = bool(self.cfg.get("interaction", {}).get("emotional_value", True))
        if str(c.get("openai_base") or "").strip() and str(c.get("openai_model") or "").strip():
            ai["backend"] = "openai"
        for key in ("openai_base", "openai_key", "openai_model"):
            if c.get(key):
                ai[key] = c[key]
        if c.get("persona"):
            ai["persona"] = c["persona"]
        for key in ("temperature", "max_tokens", "timeout", "tool_timeout"):
            if c.get(key) is not None:
                ai[key] = c[key]
        ai["narrate"] = bool(c.get("narrate", True))
        ai["step_interval"] = float(c.get("step_interval", 0.6))
        return ai

    def _wage_ai(self) -> dict:
        c = self.cfg.get("wage", {})
        ai = dict(self.cfg.get("ai", {}))
        ai["persona"] = styles.game_persona(self.cfg.get("ai", {}))
        ai["emotional_value"] = bool(self.cfg.get("interaction", {}).get("emotional_value", True))
        if c.get("persona"):
            ai["persona"] = c["persona"]
        ai["narrate"] = bool(c.get("narrate", True))
        return ai

    def _game_ai(self) -> dict:
        if self._is_wage():
            return self._wage_ai()
        if self._is_stardew():
            return self._stardew_ai()
        if self._is_sts2():
            return self._sts2_ai()
        return self._dt_ai()

    def _config_problem(self, stardew_alive=None, sts2_alive=None) -> str:
        """模型/启动配置检查，返回空串表示没问题。传入 *_alive 可复用已探测结果。"""
        if self._is_wage():
            return ""
        ai = self._game_ai()
        if not self._is_stardew() or str(ai.get("backend")) == "openai":
            if not str(ai.get("openai_base", "")).strip():
                return "还没填接口地址（AI 设置 → OpenAI 兼容 API）"
            if not str(ai.get("openai_model", "")).strip():
                return "还没填模型名"
            if not str(ai.get("openai_key", "")).strip():
                return "还没填 API Key（AI 设置 → OpenAI 兼容 API）"
        elif self._is_stardew() or self._is_sts2():
            exe = ai.get("qoder_exe") or default_qoder_exe()
            if not os.path.exists(exe):
                return f"找不到 qodercli：{exe}（请先安装或运行 qoder_login.bat）"
        if self._is_stardew():
            c = self.cfg.get("stardew", {})
            alive = self._stardew_alive() if stardew_alive is None else stardew_alive
            if not alive and c.get("auto_launch", True):
                game_dir = str(c.get("game_dir", "")).strip().rstrip("\\/")
                if not game_dir:
                    return "还没填星露谷游戏目录"
                exe = str(c.get("smapi_exe", "")).strip() or os.path.join(game_dir, "StardewModdingAPI.exe")
                if not os.path.exists(exe):
                    return f"找不到 StardewModdingAPI.exe：{exe}"
        if self._is_sts2():
            c = self.cfg.get("sts2", {})
            alive = self._sts2_alive() if sts2_alive is None else sts2_alive
            if not alive and c.get("auto_launch", True):
                game_dir = str(c.get("game_dir", "")).strip().rstrip("\\/")
                if not game_dir:
                    return "还没填杀戮尖塔2游戏目录"
                exe = str(c.get("exe", "")).strip() or os.path.join(game_dir, "SlayTheSpire2.exe")
                if not os.path.exists(exe):
                    return f"找不到 SlayTheSpire2.exe：{exe}"
        return ""

    def _stardew_alive(self) -> bool:
        c = self.cfg.get("stardew", {})
        host = str(c.get("mcp_host", "127.0.0.1"))
        port = int(c.get("mcp_port", 8770))
        try:
            with socket.create_connection((host, port), timeout=1.5):
                return True
        except OSError:
            return False

    async def _stardew_alive_async(self) -> bool:
        """状态轮询用：MCP 端口无监听时同步 connect 会卡满超时，不能放在事件循环里。"""
        c = self.cfg.get("stardew", {})
        host = str(c.get("mcp_host", "127.0.0.1"))
        port = int(c.get("mcp_port", 8770))
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=0.8)
        except (OSError, asyncio.TimeoutError):
            return False
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        return True

    def _sts2_alive(self) -> bool:
        try:
            return bool(self.game.sts2.discover_port())
        except Exception:
            return False

    async def _sts2_alive_async(self) -> bool:
        return await asyncio.to_thread(self._sts2_alive)

    def _game_alive(self) -> bool:
        if self._is_fatfish():
            return self.fatfish.connected
        if self._is_wage() or self._is_climb() or self._is_concert():
            return True
        if self._is_stardew():
            return self._stardew_alive()
        if self._is_sts2():
            return self._sts2_alive()
        return self._bridge_alive()

    def dt_ready(self) -> tuple[bool, str]:
        """托管前的体检：模型配好没有、游戏在不在。"""
        if self._is_fatfish():
            return (True, "") if self.fatfish.available else (False, "找不到大肥鱼吞噬天地的 dist 目录")
        if self._is_wage() or self._is_climb() or self._is_concert():
            return True, ""
        why = self._config_problem()
        if why:
            return False, why
        if self._is_stardew():
            if not self._stardew_alive():
                return False, "星露谷 MCP 没连上（游戏没开或 mod 没加载）"
            return True, ""
        if self._is_sts2():
            if not self._sts2_alive():
                return False, "杀戮尖塔2 API 没连上（游戏没开或 STS2-Agent mod 没加载）"
            health = self.game.sts2.health()
            if not health:
                return False, "杀戮尖塔2 API 没响应，请查看游戏窗口"
            if str(health.get("status") or "") != "ready":
                return False, f"杀戮尖塔2 还没准备好：{health.get('status') or '未知状态'}"
            return True, ""
        try:
            self._dt_bridge().screen()
        except BridgeError as e:
            return False, str(e)
        return True, ""

    def _remember_chars(self, names) -> None:
        """换角色要跨重启记住：进程一开就忘了上一局是谁，又会连着点同一个人。"""
        if list(self.cfg["dtgame"].get("recent_chars") or []) == list(names):
            return
        self.cfg["dtgame"]["recent_chars"] = list(names)
        config.save(self.cfg)

    def start_dt(self, new_run: bool = False) -> dict:
        """只建 Player 并丢进事件循环，游戏启动/体检放到 async 那一侧做。"""
        if self._is_concert():
            self.concert.transport(True, 0 if new_run else None)
            return {"ok": True}
        if self._is_fatfish():
            return self.open_fatfish(run=True, new_run=new_run)
        if self._is_climb():
            state = self.climb.snapshot()
            if state["auto"] and not new_run:
                return {"ok": True, "already": True}
            if new_run:
                self.climb.reset()
            self.climb.set_auto(True)
            return {"ok": True}
        if self.dt and self.dt.running:
            return {"ok": False, "error": "自动托管已经在跑"}
        if self._is_wage():
            p = WagePlayer(self, lambda: self.cfg.get("wage", {}))
            p.running = True
            self.dt = p
            self.dt_task = p.start()
            self.dt_task.add_done_callback(self._task_died)
            return {"ok": True}
        # 配置问题现在就报，别假装启动成功然后空转。
        why = self._config_problem()
        if why:
            return {"ok": False, "error": why}
        c = self._game_cfg()
        if self._is_sts2():
            p = STS2Player(
                self._sts2_ai(),
                STS2Game(c),
                speak=self.pipe.narrate,
                log_push=lambda level, msg: self.push("log", {"level": level, "msg": msg}),
                narrate=bool(c.get("narrate", True)),
                pipe=self.pipe,
                emotions=lambda: self.cfg["live2d"].get("emotions", []) if self.cfg["live2d"].get("enabled") else [],
                new_run=bool(c.get("new_run", False)) or new_run,
            )
        elif self._is_stardew():
            p = StardewPlayer(
                self._stardew_ai(),
                StardewGame(c),
                speak=self.pipe.narrate,
                log_push=lambda level, msg: self.push("log", {"level": level, "msg": msg}),
                narrate=bool(c.get("narrate", True)),
                pipe=self.pipe,
                emotions=lambda: self.cfg["live2d"].get("emotions", []) if self.cfg["live2d"].get("enabled") else [],
            )
        else:
            p = DTPlayer(
                self._dt_ai(),
                self._dt_bridge(),
                speak=self.pipe.narrate,
                log_push=lambda level, msg: self.push("log", {"level": level, "msg": msg}),
                narrate=bool(c.get("narrate", True)),
                pipe=self.pipe,
                emotions=lambda: self.cfg["live2d"].get("emotions", []) if self.cfg["live2d"].get("enabled") else [],
                chars=c.get("recent_chars") or (),
                on_chars=lambda names: self._remember_chars(names),
                auto_depth=bool(c.get("auto_depth", True)),
                depth=c.get("depth", 0),
                prefer_fish=lambda: bool(self.cfg.get("dtgame", {}).get("prefer_big_fat_fish", False)),
                observer=RiceTracker(self.rice, lambda: bool(self.cfg.get("rice_counter", {}).get("enabled")), self.rice_awarded),
            )
        p.running = True
        self.dt = p
        self.dt_task = asyncio.create_task(self._dt_supervise(p))
        self.dt_task.add_done_callback(self._task_died)
        return {"ok": True}

    def rice_state(self):
        settings = self.cfg.get("rice_counter", {})
        return {**self.rice.state(settings.get("enabled", False)),
                "layout": {"size": settings.get("overlay_size", 0.16),
                           "x": settings.get("overlay_x"), "y": settings.get("overlay_y")},
                "error": getattr(self.broadcast.capture, "rice_error", "")}

    def climb_gift_context(self):
        settings = self.cfg.get("climb", {})
        rows = []
        for kind, effect in GIFTS.items():
            gift = str(settings.get(kind + "_gift", "")).strip()
            rows.append(f"{gift or '暂未绑定'} → {effect}（{_CLIMB_GIFT_HINTS[kind]}）")
        rows.append("任意其他付费礼物 → " + BONUS_EVENTS["gift_support"] + "（缩短等待，并给后续起跳多一次修正）")
        rows.append("新关注（免费）→ " + FOLLOW_EFFECTS["nitro"] + "（约 3 秒加速上升）")
        rows.append("开通舰长 / 提督 / 总督 → " + GUARD_EFFECTS["ascension"] + "（打捞盆变战机，约 9 秒直冲山顶）")
        rows.append("UFO 牵引是随机事件，不需要礼物")
        return ("【攀爬模式的礼物与道具对应表，按当前实际绑定】\n" + "\n".join(rows)
                + "\n只有观众问到礼物、道具或效果时，才按这张表回答；没绑定的礼物说暂未开放。"
                  "不要编造表外的礼物、价格或效果。")

    def live_context(self, question=""):
        parts = []
        if rice_question(question):
            parts.append(rice_ai_context(self.cfg.get("rice_counter", {}), self.rice_state()))
        q = str(question or "")
        if self._is_climb() and _CLIMB_GIFT_ASK.search(q):
            settings = self.cfg.get("climb", {})
            bound = [str(settings.get(kind + "_gift", "")).strip().lower() for kind in GIFTS]
            if _CLIMB_GIFT_TOPIC.search(q) or any(name and name in q.lower() for name in bound):
                parts.append(self.climb_gift_context())
        return "\n\n".join(parts)

    def rice_awarded(self):
        self.push("rice", self.rice_state())
        self.push("log", {"level": "info", "msg": f"AI 击败第三幕 Boss，白饭 +1，累计 {self.rice.total} 碗！"})

    def rice_gift(self, ev):
        if ev.get("type") != "gift" or not self.cfg.get("rice_counter", {}).get("enabled"):
            return
        try:
            room = ev.get("room_id") or getattr(self.bili, "room_id", None) or self.cfg.get("room_id")
            threshold = self.cfg.get("rice_counter", {}).get("large_gift_yuan", 10)
            if self.rice.record_gift(ev, room, threshold):
                self.push("rice", self.rice_state())
        except (OSError, ValueError) as error:
            log.warning("礼物白饭计数保存失败：%s", error)

    @staticmethod
    def _task_died(task: asyncio.Task):
        if task.cancelled():
            return
        e = task.exception()
        if e is not None:
            log.error("代打任务异常退出：%r", e, exc_info=e)

    async def _dt_supervise(self, p):
        """等语音引擎和游戏都就绪再开跑，避免开场几句用错音色。"""
        c = self._game_cfg()
        if getattr(self, "engine_ready", None) is not None and not self.engine_ready.is_set():
            if self.engine_idle:
                self.push("log", {"level": "info", "msg": "未开播，语音引擎保持卸载状态"})
            else:
                self.push("log", {"level": "info", "msg": "等语音引擎就绪…"})
                try:
                    await asyncio.wait_for(self.engine_ready.wait(), 180)
                except asyncio.TimeoutError:
                    self.push("log", {"level": "warn", "msg": "语音引擎等待超时，先开始托管"})
        self.push("log", {"level": "info", "msg": "正在准备游戏…"})

        ok, why = await asyncio.to_thread(self.dt_ready)
        if not ok and c.get("auto_launch", True):
            res = await self.game.launch_and_wait(self._game_alive)
            if not res.get("ok"):
                self.push("log", {"level": "error", "msg": f"游戏启动失败：{res.get('error')}"})
                self.dt = None
                return
            self.push("log", {"level": "info", "msg": "游戏已就绪"})
            ok, why = await asyncio.to_thread(self.dt_ready)
        if not ok:
            self.push("log", {"level": "error", "msg": f"无法开始托管：{why}"})
            self.dt = None
            return

        a = self.cfg.get("audio", {})
        pids = self.game.audio_pids()
        if a.get("duck_game", True) and pids:
            level = max(0.0, min(1.0, float(a.get("duck_level", 25)) / 100.0))
            self.player.set_duck(pids, level)
            self.push("log", {"level": "info",
                              "msg": "说话时会把游戏声压到 %d%%（语音设置里可关）" % int(level * 100)})

        self.push("log", {"level": "info", "msg": "自动托管已启动"})
        try:
            await p.run_forever(float(c.get("step_interval", 0.4)))
        finally:
            if self.dt is p:
                self.dt = None

    def _bridge_alive(self) -> bool:
        try:
            self._dt_bridge().call("ping", timeout=1.5)
            return True
        except BridgeError:
            return False

    def open_fatfish(self, *, run=False, new_run=False):
        if not self.fatfish.available:
            return {"ok": False, "error": "找不到大肥鱼吞噬天地的 dist 目录，请把 fatfish-world 放在千音同级目录"}
        connected = self.fatfish.connected
        if not connected:
            try:
                open_ui(f"http://127.0.0.1:{int(self.cfg.get('web_port', 8787))}/fatfish/")
            except OSError as error:
                return {"ok": False, "error": f"无法打开吞噬游戏窗口：{error}"}
        if run:
            self.fatfish.control(True, reset=new_run or self.fatfish.state.get("state") == "lost")
        return {"ok": True, "already": connected}

    async def stop_dt(self) -> dict:
        if getattr(self, "concert", None) and self._is_concert():
            self.concert.transport(False)
        if getattr(self, "climb", None) is not None and self._is_climb():
            self.climb.set_auto(False)
        if getattr(self, "fatfish", None) is not None:
            self.fatfish.control(False)
        player, task = self.dt, self.dt_task
        if player:
            player.stop()
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self.dt is player:
            self.dt = None
        if self.dt_task is task:
            self.dt_task = None
        return {"ok": True}

    async def _resume_stardew(self) -> dict:
        async with self.dt_resume_lock:
            if self.dt and self.dt.running and await self._stardew_alive_async():
                return {"ok": True, "already": True}
            await self.stop_dt()
            alive = await self._stardew_alive_async()
            why = self._config_problem(alive)
            if why:
                return {"ok": False, "error": why}
            if not alive:
                if not self.cfg.get("stardew", {}).get("auto_launch", True):
                    return {"ok": False, "error": "星露谷没在运行，且自动启动是关的"}
                result = await self.game.launch_and_wait(self._stardew_alive)
                if not result.get("ok"):
                    return result
                self.push("log", {"level": "info", "msg": "星露谷已启动，等待 MCP 就绪"})
            return self.start_dt()

    async def _resume_sts2(self, new_run: bool = False) -> dict:
        async with self.dt_resume_lock:
            if self.dt and self.dt.running and await self._sts2_alive_async():
                return {"ok": True, "already": True}
            await self.stop_dt()
            alive = await self._sts2_alive_async()
            why = self._config_problem(sts2_alive=alive)
            if why:
                return {"ok": False, "error": why}
            if not alive:
                if not self.cfg.get("sts2", {}).get("auto_launch", True):
                    return {"ok": False, "error": "杀戮尖塔2 没在运行，且自动启动是关的"}
                result = await self.game.launch_and_wait(self._sts2_alive)
                if not result.get("ok"):
                    return result
                self.push("log", {"level": "info", "msg": "杀戮尖塔2已启动，等待 MCP 就绪"})
            return self.start_dt(new_run=new_run)

    async def resume_dt(self, new_run: bool = False) -> dict:
        if self._is_concert():
            return self.start_dt(new_run)
        asyncio.create_task(self._ensure_engine())
        if self._is_climb() or self._is_fatfish():
            return self.start_dt(new_run=new_run)
        if self._is_wage():
            async with self.dt_resume_lock:
                if self.dt and self.dt.running:
                    return {"ok": True, "already": True}
                await self.stop_dt()
                return self.start_dt()
        if self._is_sts2():
            return await self._resume_sts2(new_run)
        if self._is_stardew():
            return await self._resume_stardew()
        async with self.dt_resume_lock:
            if self.dt and self.dt.running and await asyncio.to_thread(self._bridge_alive):
                return {"ok": True, "already": True}
            await self.stop_dt()
            why = self._config_problem()
            if why:
                return {"ok": False, "error": why}
            if not await asyncio.to_thread(self._bridge_alive):
                result = await self.game.launch_and_wait(self._bridge_alive)
                if not result.get("ok"):
                    return result
            bridge = self._dt_bridge()
            try:
                screen = (await asyncio.to_thread(bridge.screen)).get("screen")
                if screen == "menu" and not new_run:
                    deadline = time.monotonic() + 12
                    while True:
                        result = await asyncio.to_thread(bridge.continue_run)
                        if result.get("ok") or "不在主菜单" not in str(result.get("error") or ""):
                            break
                        if time.monotonic() >= deadline:
                            break
                        await asyncio.sleep(0.5)
                    if not result.get("ok") and not result.get("no_save"):
                        # 账号验证这类卡住必须人看一眼，自动开局等于把弹窗绕过去了
                        return {"ok": False, "code": "resume_pending",
                                "error": result.get("error") or "继续游戏未完成，请查看游戏窗口提示"}
                    if result.get("ok"):
                        screen = (await asyncio.to_thread(bridge.screen)).get("screen")
                    else:
                        self.push("log", {"level": "info", "msg": "没有可继续的存档，自动开始新出征"})
                elif screen == "hall" and not new_run:
                    # 战斗中没有落盘点，重启后回到大厅是常态：直接开新局，别停在原地等人点
                    self.push("log", {"level": "info", "msg": "上次停在出征大厅，自动开始新出征"})
                return self.start_dt()
            except BridgeError as error:
                return {"ok": False, "error": str(error)}

    async def ensure_game_and_dt(self) -> dict:
        """定时开播前把游戏拉起来、代打开跑。

        游戏起不来是真开不了播（没画面可采）；代打起不来只警告，直播照常——
        模型没配好不该让观众看不到画面。
        """
        if self._is_concert():
            return {"ok": True, "launched": False}
        if self._is_fatfish():
            return await self.resume_dt()
        if self._is_climb():
            await self.resume_dt()
            return {"ok": True, "launched": False}
        if self._is_wage():
            r = await self.resume_dt()
            if not r.get("ok") and not r.get("already"):
                self.push("log", {"level": "warn", "msg": "上班摸鱼托管没有开起来，先照常开播：" + str(r.get("error"))})
            return {"ok": True, "launched": False}
        launched = False
        if not await asyncio.to_thread(self._game_alive):
            if not self._game_cfg().get("auto_launch", True):
                return {"ok": False, "error": "定时开播未执行：游戏没在跑，且自动启动是关的"}
            res = await self.game.launch_and_wait(self._game_alive)
            if not res.get("ok"):
                return {"ok": False, "error": "定时开播未执行：游戏启动失败（%s）" % (res.get("error") or "")}
            launched = True
        r = await self.resume_dt()
        if not r.get("ok") and not r.get("already"):
            self.push("log", {"level": "warn", "msg": "自动托管没有开起来，先照常开播：" + str(r.get("error"))})
        return {"ok": True, "launched": launched}

    def notify_live_started(self, playlist=""):
        """开播成功后触发一次（手动/定时/直播姬），由点歌模块决定是否自动放歌单。

        playlist 是播放计划那一段指定的歌单；为空时沿用点歌页记住的歌单。
        """
        if getattr(self, "concert", None) and self._is_concert():
            self.concert.transport(True)
            return
        songs = getattr(self, "songs", None)
        if songs is None:
            return
        try:
            songs.notify_live_started(playlist)
        except Exception:
            log.warning("开播自动播放歌单触发失败", exc_info=True)

    async def shutdown(self):
        try:
            self.wage.save()
        except Exception:
            log.warning("保存上班摸鱼存档失败", exc_info=True)
        await self.schedule.close()
        await self.wishlist.close()
        # 先让直播画面立刻隐藏，再收拾后台
        log.info("通知 %d 个显示页面退出", len(self.ws))
        for ws in list(self.ws):
            if not ws.closed:
                try:
                    await asyncio.wait_for(ws.send_str(json.dumps({"kind": "bye"})), 1)
                except (Exception, asyncio.CancelledError):
                    pass
        await asyncio.sleep(0.15)
        for ws in list(self.ws):
            try:
                await asyncio.wait_for(ws.close(), 1)
            except (Exception, asyncio.CancelledError):
                pass
        self.ws.clear()
        await self.broadcast.close()
        await self.stop_dt()
        for t in getattr(self, "tasks", []):
            t.cancel()
        for t in getattr(self, "tasks", []) + getattr(self.pipe, "tasks", []):
            try:
                await asyncio.wait_for(t, 0.5)
            except (Exception, asyncio.CancelledError):
                pass
        for coro in (self.bili.stop(), self.brain.close()):
            try:
                await asyncio.wait_for(coro, 3)
            except (Exception, asyncio.CancelledError):
                pass
        self.player.close()
        if self.game.running():
            self.game.stop()
            log.info("已关闭游戏进程")
        if self.cfg["tts"].get("stop_on_exit", True):
            self.engine.stop(keep_comfyui=bool(self.cfg["tts"].get("comfy_keep_on_exit", True)))


# ---------- HTTP ----------
def pick_path(kind, initial=""):
    import tkinter
    from tkinter import filedialog
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        if kind == "dir":
            return filedialog.askdirectory(initialdir=initial or None, title="选择文件夹")
        types = [("音频文件", "*.wav *.mp3 *.flac *.ogg *.m4a"), ("所有文件", "*.*")] if kind == "audio" \
            else [("程序", "*.exe"), ("所有文件", "*.*")]
        return filedialog.askopenfilename(initialdir=initial or None, filetypes=types, title="选择文件")
    finally:
        root.destroy()


def build_web(app: App):
    routes = web.RouteTableDef()
    speech_switch_task = None
    speech_switch_error = ""

    @web.middleware
    async def guard(request, handler):
        host = request.host.split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            return web.Response(status=403, text="forbidden")
        if request.method == "POST" and request.headers.get("X-BVB") != "1":
            return web.Response(status=403, text="missing header")
        return await handler(request)

    def ok(**kw):
        return web.json_response({"ok": True, **kw})

    def page(name):
        return web.FileResponse(os.path.join(config.WEB_DIR, name), headers={"Cache-Control": "no-cache"})

    if getattr(app, "climb", None) is not None:
        bind_climb(routes, app, page)
    if getattr(app, "fatfish", None) is not None:
        bind_fatfish(routes, app)
    if getattr(app, "concert", None) is not None:
        bind_concert(routes, app, page)

    @routes.get("/")
    async def index(_):
        return page("index.html")

    @routes.get("/overlay")
    async def overlay(_):
        return page("overlay.html")

    @routes.get("/rice")
    async def rice_page(_):
        return page("rice.html")

    @routes.get("/api/theme/preview.jpg")
    async def theme_preview(_):
        data = await asyncio.to_thread(theme_preview_jpeg, dict(app.cfg.get("stream_theme", {})),
                                       dict(app.cfg.get("marquee", {})))
        return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @routes.get("/api/wage/preview.jpg")
    async def wage_preview(_):
        data = await asyncio.to_thread(wage_preview_jpeg, app.cfg.get("room_id") or 0)
        return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @routes.post("/api/wage/sfx/test")
    async def wage_sfx_test(request):
        data = await request.json()
        if not isinstance(data, dict) or data.get('sound') not in WAGE_SOUNDS:
            return web.json_response({'ok': False, 'error': '请选择有效的鲨总音效'}, status=400)
        try:
            played = await app.wage_sfx.play(data['sound'], manual=True)
            if played is False:
                return web.json_response({'ok': False, 'error': '请先开启鲨总声音，并将音量设为大于 0'}, status=400)
            return ok()
        except Exception as error:
            return web.json_response({'ok': False, 'error': f'音效播放失败：{error}'}, status=500)

    @routes.get("/api/rice/state")
    async def rice_state(_):
        return web.json_response(app.rice_state())

    @routes.post("/api/rice/preview")
    async def rice_preview(_):
        app.rice.preview()
        state = app.rice_state()
        app.push("rice", state)
        return ok(**state)

    @routes.get("/source")
    async def source_page(_):
        return page("source.html")

    @routes.get("/live2d")
    async def live2d_page(_):
        return page("live2d.html")

    @routes.get("/concert-model/{path:.*}")
    @routes.get("/l2d/model/{path:.*}")
    async def l2d_file(request):
        l2d = app.concert.skin() if request.path.startswith("/concert-model/") else app.cfg["live2d"]
        rel = request.match_info["path"]
        if rel == "auto.model3.json":
            try:
                return web.json_response(live2d.build_model_json(l2d))
            except Exception as e:
                return web.json_response({"error": str(e)}, status=404)
        full = live2d.safe_path(l2d["model_dir"], rel)
        if not full:
            return web.Response(status=404)
        return web.FileResponse(full)

    @routes.get("/api/l2d/info")
    async def l2d_info(request):
        l2d = app.concert.skin() if request.query.get("concert") else app.cfg["live2d"]
        try:
            exprs, motions = live2d.list_assets(l2d["model_dir"])
            err = "" if os.path.exists(os.path.join(l2d["model_dir"], l2d["model_file"])) else "找不到模型文件"
        except Exception as e:
            exprs, motions, err = [], [], str(e)
        return web.json_response({"cfg": l2d, "expressions": exprs, "motions": motions, "error": err,
                                  "model_files": live2d.list_model_files(l2d["model_dir"])})

    @routes.get("/api/l2d/library")
    async def l2d_library(_):
        l2d = app.cfg["live2d"]
        cur = os.path.basename(os.path.normpath(l2d.get("model_dir") or ""))
        return web.json_response({"root": live2d.LIBRARY_DIR, "models": live2d.list_library(), "current": cur})

    @routes.post("/api/l2d/switch")
    async def l2d_switch(request):
        d = await request.json()
        key = str(d.get("key") or "")
        try:
            live2d.switch_model(app.cfg["live2d"], key)
        except FileNotFoundError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=404)
        except (OSError, ValueError, TypeError) as e:
            return web.json_response({"ok": False, "error": "模型无法加载：" + str(e)}, status=400)
        config.save(app.cfg)
        app.push("l2d_config", {})
        await app.broadcast.refresh_overlay()
        return ok(key=key)

    @routes.post("/api/l2d/test")
    async def l2d_test(request):
        d = await request.json()
        app.push("l2d_test", {"expressions": d.get("expressions", []), "motion": d.get("motion", ""),
                              "emotion": d.get("emotion", ""), "text": d.get("text", "")})
        return ok()

    @routes.get("/ws")
    async def ws_handler(request):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        app.ws.add(ws)
        await ws.send_str(json.dumps({"kind": "hello", "history": list(app.history), "status": app.status}, ensure_ascii=False))
        try:
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            app.ws.discard(ws)
        return ws

    @routes.get("/api/config")
    async def get_config(_):
        c = json.loads(json.dumps(app.cfg))
        c["_qoder_default"] = default_qoder_exe()
        c["_logged_in"] = bool(app.cfg.get("bili_cookie"))
        c.pop("bili_cookie", None)
        c["ai"]["_styles"] = styles.ui_styles()
        c["songs"]["_ne_logged_in"] = bool(c["songs"].pop("netease_cookie", ""))
        if isinstance(c.get("wishlist"), dict):
            c["wishlist"].pop("_completed", None)
        return web.json_response(c)

    @routes.post("/api/config")
    async def set_config(request):
        patch = await request.json()
        patch.pop("bili_cookie", None)
        if isinstance(patch.get("ai"), dict):
            ai_patch = patch["ai"]
            ai_patch.pop("_styles", None)
            if "style" in ai_patch and ai_patch["style"] not in styles.VALID:
                return web.json_response({"ok": False, "error": "未知的直播风格，请刷新页面后重试"}, status=400)
            if "persona" in ai_patch and "style" not in ai_patch:
                # 编辑人设文本就等于切换到自定义，避免保存后还被预设覆盖。
                ai_patch["style"] = styles.CUSTOM
        if isinstance(patch.get("tts"), dict) and "stream_buffer_seconds" in patch["tts"]:
            seconds = patch["tts"]["stream_buffer_seconds"]
            if type(seconds) not in (int, float) or not 0 <= seconds <= 3:
                return web.json_response({"ok": False, "error": "流式预缓冲需为 0 至 3 秒"}, status=400)
        if isinstance(patch.get("tts"), dict):
            speech_patch = patch["tts"]
            if "ttsd_chunk_size" in speech_patch and (type(speech_patch["ttsd_chunk_size"]) is not int
                                                      or not 1 <= speech_patch["ttsd_chunk_size"] <= 32):
                return web.json_response({"ok": False, "error": "流式块大小需为 1 至 32 的整数"}, status=400)
            if "qwen_model_size" in speech_patch:
                try:
                    speech_patch.update(tts_models.selection_patch(app.cfg["tts"], speech_patch["qwen_model_size"]))
                except ValueError as error:
                    return web.json_response({"ok": False, "error": str(error)}, status=400)
        if "overlay" in patch:
            overlay = patch["overlay"]
            if (not isinstance(overlay, dict) or set(overlay) - {"enabled", "seconds"}
                    or ("enabled" in overlay and type(overlay["enabled"]) is not bool)
                    or ("seconds" in overlay and (type(overlay["seconds"]) not in (int, float)
                        or not 0 <= overlay["seconds"] <= 600))):
                return web.json_response({"ok": False, "error": "字幕设置无效，保留时间需为 0 至 600 秒"}, status=400)
        if "stream_theme" in patch:
            try:
                validate_theme_settings(patch["stream_theme"])
            except ValueError as error:
                return web.json_response({"ok": False, "error": str(error)}, status=400)
        if "marquee" in patch:
            try:
                validate_marquee_settings(patch["marquee"])
            except ValueError as error:
                return web.json_response({"ok": False, "error": str(error)}, status=400)
        if isinstance(patch.get("broadcast"), dict) and "schedule" in patch["broadcast"]:
            return web.json_response({"ok": False, "error": "请通过定时直播计划的保存按钮确认修改"}, status=400)
        if isinstance(patch.get("broadcast"), dict) and "auto_stop_minutes" in patch["broadcast"]:
            minutes = patch["broadcast"]["auto_stop_minutes"]
            if type(minutes) is not int or not 0 <= minutes <= 10080:
                return web.json_response({"ok": False, "error": "自动停播时长需为 0 至 10080 分钟的整数"}, status=400)
        if isinstance(patch.get("songs"), dict):
            patch["songs"].pop("netease_cookie", None)
            patch["songs"].pop("_ne_logged_in", None)
        if "rice_counter" in patch:
            try:
                validate_rice_settings(patch["rice_counter"])
            except ValueError as error:
                return web.json_response({"ok": False, "error": str(error)}, status=400)
        if "wage" in patch:
            try:
                validate_wage_settings(patch["wage"])
            except ValueError as error:
                return web.json_response({"ok": False, "error": str(error)}, status=400)
        if "climb" in patch:
            try:
                if not isinstance(patch["climb"], dict):
                    raise ValueError("攀爬互动设置无效")
                validate_climb_settings({**app.cfg.get("climb", {}), **patch["climb"]})
            except ValueError as error:
                return web.json_response({"ok": False, "error": str(error)}, status=400)
        if "fatfish" in patch and (not isinstance(patch["fatfish"], dict) or set(patch["fatfish"]) != {"narrate"}
                                  or type(patch["fatfish"]["narrate"]) is not bool):
            return web.json_response({"ok": False, "error": "吞噬天地解说设置无效"}, status=400)
        if "game" in patch:
            game_patch = patch["game"]
            if (not isinstance(game_patch, dict) or set(game_patch) != {"active"}
                    or game_patch["active"] not in ("demontower", "stardew", "sts2", "wage", "climb", "fatfish", "concert")):
                return web.json_response({"ok": False, "error": "未知的播放类型"}, status=400)
            if game_patch["active"] != app._active_game():
                broadcast = app.broadcast
                if (broadcast.running or broadcast.phase in ("starting", "stopping") or broadcast.source_open):
                    return web.json_response({"ok": False, "error": "请先停止直播并关闭源画面，再切换播放类型"}, status=400)
        if "wishlist" in patch:
            try:
                if not isinstance(patch["wishlist"], dict):
                    raise ValueError("心愿单动作设置无效")
                patch["wishlist"].pop("_completed", None)
                validate_wishlist_settings({**config.DEFAULTS["wishlist"], **app.cfg.get("wishlist", {}), **patch["wishlist"]})
            except ValueError as error:
                return web.json_response({"ok": False, "error": str(error)}, status=400)
        old_room = app.cfg.get("room_id")
        old_persona = app.cfg.get("ai", {}).get("persona")
        old_style = app.cfg.get("ai", {}).get("style")
        old_emotional_value = app.cfg.get("interaction", {}).get("emotional_value", True)
        old_game = (app.cfg.get("game") or {}).get("active")
        if (patch.get("game", {}).get("active", old_game) != old_game
                and app.broadcast.capture.previewing):
            await app.broadcast.stop_preview()
        app.cfg = config.merge(app.cfg, patch)
        config.save(app.cfg)
        app.game.sync(app.cfg)
        if (patch.get('wage', {}).get('boss_sfx_enabled') is False
                and getattr(app, 'wage_sfx', None) is not None):
            await app.wage_sfx.stop()
        if getattr(app, "wage", None) is not None:
            app.wage.room_id = str(app.cfg.get("room_id") or "")
        if (app.cfg.get("game") or {}).get("active") != old_game:
            if old_game == "concert":
                app.concert.transport(False)
                app.concert.clear_queue()
            if old_game == "climb":
                app.climb.set_auto(False)
            await app.stop_dt()
            if app._is_climb():
                app.climb.set_auto(True)
            message = f"已切换为{app._game_name()}"
            if not app._is_climb() and not app._is_concert():
                message += "，请重新启动托管"
            app.push("log", {"level": "info", "msg": message})
        style_changed = app.cfg.get("ai", {}).get("style") != old_style
        if (app.cfg.get("ai", {}).get("persona") != old_persona or style_changed
                or app.cfg.get("interaction", {}).get("emotional_value", True) != old_emotional_value):
            # 聊天的 Qoder 会按系统提示自动换会话；游戏保持本局决策记忆，只更新口吻。
            if getattr(app, "brain", None) is not None:
                app.brain.openai.history.clear()
            if getattr(app, "dt", None) is not None:
                game_section = ("stardew" if app._is_stardew()
                                else ("sts2" if app._is_sts2()
                                      else ("wage" if app._is_wage() else "")))
                game_persona = app.cfg.get(game_section, {}).get("persona") if game_section else ""
                app.dt.cfg["persona"] = game_persona or styles.game_persona(app.cfg.get("ai", {}))
                app.dt.cfg["emotional_value"] = app.cfg.get("interaction", {}).get("emotional_value", True)
            if style_changed:
                name = next((s["name"] for s in styles.ui_styles()
                             if s["id"] == app.cfg.get("ai", {}).get("style")), "新风格")
                app.push("log", {"level": "info", "msg": f"AI 直播风格已切换为{name}，下一句生成生效"})
        if "overlay" in patch:
            app.push("overlay_config", app.cfg["overlay"])
        if isinstance(patch.get("broadcast"), dict) and "auto_stop_minutes" in patch["broadcast"]:
            app.schedule.refresh_auto_timer()
        if "live2d" in patch:
            app.push("l2d_config", {})
        if "live2d" in patch or "avatar_enabled" in patch.get("climb", {}):
            await app.broadcast.refresh_overlay()
        if "rice_counter" in patch:
            if not app.cfg["rice_counter"].get("enabled") and app.dt:
                app.dt._observe("pause")
            app.push("rice", app.rice_state())
        if "songs" in patch:
            app.songs._apply_volume()
        if "wishlist" in patch:
            app.wishlist.push()
        if str(app.cfg.get("room_id")) != str(old_room) and app.bili.client:
            asyncio.create_task(app.connect())
        if str(app.cfg.get("room_id")) != str(old_room):
            app.broadcast.theme.clear()
        return ok()

    @routes.post("/api/bili/connect")
    async def bili_connect(_):
        asyncio.create_task(app.connect())
        return ok()

    @routes.post("/api/bili/disconnect")
    async def bili_disconnect(_):
        await app.bili.stop()
        app.push("log", {"level": "info", "msg": "已断开直播间"})
        return ok()

    @routes.post("/api/bili/qr")
    async def bili_qr(_):
        import qrcode
        import qrcode.image.svg
        url, key = await app.qr.generate()
        img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=8)
        return ok(svg=img.to_string(encoding="unicode"), key=key)

    @routes.post("/api/bili/qrpoll")
    async def bili_qrpoll(request):
        if app.broadcast.running or app.broadcast.phase in ("starting", "stopping"):
            return web.json_response({"ok": False, "error": "请先停止直播，再切换主播账号"})
        key = (await request.json())["key"]
        code, msg, cookie = await app.qr.poll(key)
        if code == 0 and cookie:
            app.schedule.disable_for_account_change()
            app.cfg["bili_cookie"] = cookie
            config.save(app.cfg)
            asyncio.create_task(app.broadcast.login())
        return ok(code=code, msg=msg)

    @routes.post("/api/bili/sms/captcha")
    async def bili_sms_captcha(_):
        """拿极验参数给前端滑人机验证；滑完才能发短信。"""
        try:
            return ok(**await app.sms.captcha())
        except Exception as e:
            return web.json_response({"ok": False, "error": _sms_fail(e)}, status=400)

    @routes.post("/api/bili/sms/send")
    async def bili_sms_send(request):
        if app.broadcast.running or app.broadcast.phase in ("starting", "stopping"):
            return web.json_response({"ok": False, "error": "请先停止直播，再切换主播账号"})
        d = await request.json()
        phone = str(d.get("phone") or "").strip()
        if not (phone.isdigit() and 6 <= len(phone) <= 11):
            return web.json_response({"ok": False, "error": "手机号格式不对"}, status=400)
        try:
            gee = {"validate": d.get("validate"), "seccode": d.get("seccode")}
            key = await app.sms.send(phone, gee, str(d.get("token") or ""),
                                     str(d.get("challenge") or ""))
        except Exception as e:
            return web.json_response({"ok": False, "error": _sms_fail(e)}, status=400)
        return ok(captcha_key=key)

    @routes.post("/api/bili/sms/login")
    async def bili_sms_login(request):
        if app.broadcast.running or app.broadcast.phase in ("starting", "stopping"):
            return web.json_response({"ok": False, "error": "请先停止直播，再切换主播账号"})
        d = await request.json()
        phone, code = str(d.get("phone") or "").strip(), str(d.get("code") or "").strip()
        if not (phone.isdigit() and 6 <= len(phone) <= 11):
            return web.json_response({"ok": False, "error": "手机号格式不对"}, status=400)
        if not (code.isdigit() and 4 <= len(code) <= 8):
            return web.json_response({"ok": False, "error": "短信验证码是 4-8 位数字"}, status=400)
        try:
            cookie = await app.sms.login(phone, code, str(d.get("captcha_key") or ""))
        except Exception as e:
            return web.json_response({"ok": False, "error": _sms_fail(e)}, status=400)
        app.schedule.disable_for_account_change()
        app.cfg["bili_cookie"] = cookie
        config.save(app.cfg)
        asyncio.create_task(app.broadcast.login())
        return ok(msg="登录成功")

    @routes.post("/api/bili/cookie")
    async def bili_cookie(request):
        if app.broadcast.running or app.broadcast.phase in ("starting", "stopping"):
            return web.json_response({"ok": False, "error": "请先停止直播，再切换主播账号"})
        app.schedule.disable_for_account_change()
        app.cfg["bili_cookie"] = (await request.json()).get("cookie", "").strip()
        config.save(app.cfg)
        asyncio.create_task(app.broadcast.login())
        return ok()

    @routes.post("/api/bili/logout")
    async def bili_logout(_):
        if app.broadcast.running or app.broadcast.phase in ("starting", "stopping"):
            return web.json_response({"ok": False, "error": "请先停止直播，再退出主播账号"})
        app.schedule.disable_for_account_change()
        app.cfg["bili_cookie"] = ""
        config.save(app.cfg)
        await app.bili.stop()
        app.bili.login_uid, app.bili.login_name = None, ""
        return ok()

    @routes.get("/api/broadcast/account")
    async def broadcast_account(_):
        result = await app.broadcast.account()
        app.room_cover_urls = [u for u in (result.get("cover"), result.get("cover_fallback")) if u]
        return web.json_response(result)

    @routes.get("/api/broadcast/room/cover.jpg")
    async def broadcast_room_cover_image(_):
        # B站封面链会失效或防盗链，这里由服务端带 Referer 代取，并回退到 keyframe。
        headers = {"Referer": "https://live.bilibili.com/", "User-Agent": "Mozilla/5.0"}
        async with ClientSession() as session:
            for url in getattr(app, "room_cover_urls", []):
                try:
                    async with session.get(url, headers=headers, timeout=8) as r:
                        if r.status != 200:
                            continue
                        data = await r.read()
                        if not data:
                            continue
                        return web.Response(body=data, content_type=r.headers.get("Content-Type", "image/jpeg"),
                                            headers={"Cache-Control": "max-age=60"})
                except Exception:
                    continue
        return web.Response(status=404)

    @routes.get("/api/broadcast/sources")
    async def broadcast_sources(_):
        data = await app.broadcast.sources()
        if app._is_wage() or app._is_climb() or app._is_concert():
            data["program"] = True
            return web.json_response(data)
        try:
            if app._active_game() == "stardew":
                marks = ("stardew", "星露谷")
            elif app._active_game() == "sts2":
                marks = ("slay the spire", "杀戮尖塔", "spire")
            elif app._active_game() == "fatfish":
                marks = ("大肥鱼吞噬天地",)
            else:
                marks = ("demontower", "godot", "恶魔之塔")
            chosen = next((w for w in (data.get("windows") or [])
                           if not w.get("minimized")
                           and any(mark in str(w.get("title", "")).lower() for mark in marks)), None)
            if chosen:
                data["default_window"] = chosen["hwnd"]
        except Exception:
            pass
        return web.json_response(data)

    @routes.get("/api/broadcast/status")
    async def broadcast_status(_):
        return web.json_response({**app.broadcast.status(),
                                  "finishing": app.schedule.active_action == "farewell"})

    @routes.get("/api/broadcast/schedule")
    async def broadcast_schedule(_):
        return web.json_response(app.schedule.status())

    @routes.get("/api/broadcast/livehime/check")
    async def broadcast_livehime_check(request):
        settings = dict(app.cfg["broadcast"].get("livehime") or {})
        for key in ("path", "hotkey"):
            if key in request.query:
                settings[key] = request.query[key]
        return web.json_response(await asyncio.to_thread(app.livehime.check, settings))

    @routes.post("/api/broadcast/livehime/calibrate")
    async def broadcast_livehime_calibrate(request):
        data = await request.json()
        try:
            delay = float((data or {}).get("delay", 3))
        except (TypeError, ValueError):
            delay = 3.0
        result = await asyncio.to_thread(app.livehime.cursor_ratio, min(max(delay, 1.0), 10.0))
        if result.get("ok"):
            livehime = app.cfg["broadcast"].setdefault("livehime", {})
            livehime["click_x"] = result["x"]
            livehime["click_y"] = result["y"]
            config.save(app.cfg)
        return web.json_response(result)

    @routes.post("/api/broadcast/schedule")
    async def broadcast_schedule_save(request):
        try:
            return web.json_response(await app.schedule.save(await request.json()))
        except ValueError as error:
            return web.json_response({"ok": False, "error": str(error)}, status=400)

    @routes.post("/api/broadcast/plans")
    async def broadcast_plans_save(request):
        try:
            return web.json_response(await app.schedule.save_plans(await request.json()))
        except ValueError as error:
            return web.json_response({"ok": False, "error": str(error)}, status=400)

    @routes.post("/api/broadcast/plans/cover")
    async def broadcast_plan_cover_upload(request):
        try:
            posted = await request.post()
        except Exception:
            return web.json_response({"ok": False, "error": "封面上传格式不正确"}, status=400)
        field = posted.get("file")
        if field is None or isinstance(field, str):
            return web.json_response({"ok": False, "error": "请选择要上传的封面图片"}, status=400)
        ext = COVER_UPLOAD_TYPES.get(str(getattr(field, "content_type", "") or "").lower())
        if not ext:
            return web.json_response({"ok": False, "error": "封面仅支持 PNG、JPG、WebP 图片"}, status=400)
        data = field.file.read(MAX_COVER_BYTES + 1)
        if not data:
            return web.json_response({"ok": False, "error": "封面文件是空的"}, status=400)
        if len(data) > MAX_COVER_BYTES:
            return web.json_response({"ok": False, "error": "封面图片不能超过 5MB"}, status=400)
        problem = await asyncio.to_thread(_cover_problem, data)
        if problem:
            return web.json_response({"ok": False, "error": problem}, status=400)
        name = f"{int(time.time())}-{uuid.uuid4().hex[:10]}.{ext}"
        os.makedirs(COVER_DIR, exist_ok=True)
        with open(os.path.join(COVER_DIR, name), "wb") as handle:
            handle.write(data)
        return web.json_response({"ok": True, "cover": name,
                                  "url": f"/api/broadcast/plans/cover/{name}"})

    @routes.get("/api/broadcast/plans/cover/{name}")
    async def broadcast_plan_cover_file(request):
        path = _cover_path(request.match_info.get("name", ""))
        if path is None:
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    @routes.post("/api/broadcast/timer/start")
    async def broadcast_timer_start(request):
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError("请设置停播倒计时分钟数")
            return web.json_response(await app.schedule.arm_external_timer(data.get("minutes")))
        except ValueError as error:
            return web.json_response({"ok": False, "error": str(error)}, status=400)

    @routes.post("/api/broadcast/timer/cancel")
    async def broadcast_timer_cancel(_):
        app.cfg["broadcast"]["auto_stop_minutes"] = 0
        config.save(app.cfg)
        app.schedule.cancel_external_timer()
        app.schedule.refresh_auto_timer()
        return web.json_response(app.schedule.status())

    @routes.post("/api/broadcast/room/notice")
    async def broadcast_room_notice(request):
        body = await request.json()
        notice = body.get("notice") if isinstance(body, dict) else None
        if not isinstance(notice, str):
            return web.json_response({"ok": False, "error": "公告必须为文本"}, status=400)
        return web.json_response(await app.broadcast.update_notice(notice))

    @routes.get("/api/broadcast/stream.mjpg")
    async def broadcast_stream(request):
        if not app.broadcast.capture.previewing:
            return web.Response(status=204)
        response = web.StreamResponse(headers={
            "Content-Type": "multipart/x-mixed-replace; boundary=frame",
            "Cache-Control": "no-store"})
        await response.prepare(request)
        last_seq = 0
        try:
            while app.broadcast.capture.previewing:
                # 事件等待而不是轮询：30fps 生产 + 30fps 轮询会平均漏掉一半帧
                got = await asyncio.to_thread(app.broadcast.capture.wait_jpeg, last_seq, 0.5)
                if got is None:
                    continue
                last_seq, data = got
                header = ("--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                          % len(data)).encode()
                await response.write(header + data + b"\r\n")
        except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
            pass
        return response

    @routes.get("/api/broadcast/frame.jpg")
    async def broadcast_frame(_):
        image = app.broadcast.frame()
        if image is None:
            return web.Response(status=204)
        return web.Response(body=image, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @routes.post("/api/broadcast/preview")
    async def broadcast_preview(request):
        return web.json_response(await app.broadcast.preview(await request.json()))

    @routes.post("/api/broadcast/preview/stop")
    async def broadcast_preview_stop(_):
        return web.json_response(await app.broadcast.stop_preview())

    @routes.post("/api/broadcast/source")
    async def broadcast_source(request):
        return web.json_response(await app.broadcast.start_source(await request.json()))

    @routes.post("/api/broadcast/source/stop")
    async def broadcast_source_stop(_):
        return web.json_response(await app.broadcast.stop_source())

    @routes.post("/api/broadcast/start")
    async def broadcast_start(request):
        asyncio.create_task(app.start_engine_for_live())
        result = await app.broadcast.start(await request.json())
        if result.get("ok"):
            app.cfg["room_id"] = result["room_id"]
            config.save(app.cfg)
            asyncio.create_task(app.connect())
            app.schedule.arm_local_timer()
            notify = getattr(app, "notify_live_started", None)
            if callable(notify):
                notify()
        return web.json_response(result)

    @routes.post("/api/broadcast/stop")
    async def broadcast_stop(_):
        task = getattr(app, "auto_stop_task", None)
        if task and not task.done():
            task.cancel()
        return web.json_response(await app.schedule.stop_now())

    @routes.post("/api/broadcast/finish")
    async def broadcast_finish(_):
        task = getattr(app, "auto_stop_task", None)
        if task and not task.done():
            task.cancel()
        return web.json_response(await app.schedule.stop_now(
            farewell="今天播了很久了，下播吃饭饭了。"))

    @routes.post("/api/test_event")
    async def test_event(request):
        ev = await request.json()
        ev.update({"test": True, "ts": time.time(), "uid": 0})
        for k, d in (("num", 1), ("value", 0.0), ("price", 30)):
            if k in ev:
                ev[k] = type(d)(ev[k] or d)
        if ev["type"] == "gift":
            ev["paid"] = ev.get("value", 0) > 0
        if ev["type"] == "superchat":
            ev["value"] = float(ev.get("price", 30))
        app.on_event(ev)
        return ok()

    @routes.post("/api/say")
    async def say(request):
        d = await request.json()
        text = (d.get("text") or "").strip()
        if not text:
            return ok()
        if d.get("ai"):
            try:
                text, emotion = await app.brain.ai(app.cfg, text, question=text)
            except Exception as e:
                return web.json_response({"ok": False, "error": str(e)})
        else:
            emotion = ""
        if app.engine_idle:
            # 手动播报/试听：没开播时引擎是卸的，先把这次要用的引擎拉起来
            asyncio.create_task(app.start_engine_for_live())
        app.pipe.say(text, emotion)
        return ok(text=text)

    @routes.post("/api/ai/test")
    async def ai_test(request):
        prompt = (await request.json()).get("prompt", "")
        t0 = time.time()
        try:
            text, emotion = await app.brain.ai(app.cfg, prompt, question=prompt)
            return ok(text=text, emotion=emotion, seconds=round(time.time() - t0, 1))
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)})

    @routes.post("/api/ai/reset")
    async def ai_reset(_):
        await app.brain.close()
        app.brain.openai.history.clear()
        return ok()

    @routes.get("/api/ai/models")
    async def ai_models(_):
        ai = app.cfg["ai"]
        try:
            if ai.get("backend") == "openai":
                models = await app.brain.openai.list_models(ai)
            else:
                models = await list_qoder_models(ai)
            return ok(models=models)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e) or type(e).__name__})

    # ---------- 心愿单达成动作 ----------
    @routes.get("/api/wishlist/state")
    async def wishlist_state(_):
        return web.json_response(app.wishlist.state())

    @routes.post("/api/wishlist/test")
    async def wishlist_test(_):
        return web.json_response(await app.wishlist.test())

    # ---------- 点歌 ----------
    song_login = {"generation": 0, "key": None}

    def reset_song_login():
        song_login["generation"] += 1
        song_login["key"] = None
        app.songs.ne.cancel_qr()
        return song_login["generation"]

    @routes.get("/songs")
    async def songs_page(_):
        return page("songs.html")

    @routes.get("/api/songs/state")
    async def songs_state(_):
        return web.json_response(app.songs.state())

    @routes.post("/api/songs/control")
    async def songs_control(request):
        try:
            d = await request.json()
            app.songs.control(d.get("action"), d.get("qid"))
            return ok()
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)})

    @routes.post("/api/songs/search")
    async def songs_search(request):
        q = ((await request.json()).get("q") or "").strip()
        try:
            return ok(songs=await app.songs.ne.search_with_status(q) if q else [])
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)})

    @routes.post("/api/songs/add")
    async def songs_add(request):
        try:
            d = await request.json()
            if not app.songs.cfg.get("enabled"):
                raise ValueError("请先开启“启用点歌”，再播放或加入队列")
            ids = d.get("ids")
            if ids is None:
                ids = [(d.get("song") or {}).get("id")]
            if (not isinstance(ids, list) or not 1 <= len(ids) <= 100
                    or any(isinstance(i, bool) or not re.fullmatch(r"[1-9]\d{0,19}", str(i)) for i in ids)):
                raise ValueError("请选择 1 至 100 首有效歌曲")
            mode = d.get("mode", "queue")
            if mode not in ("queue", "play"):
                raise ValueError("无效的播放方式")
            source = d.get("source", "request")
            if source not in ("request", "autoplay"):
                raise ValueError("无效的歌曲来源")
            ids = list(dict.fromkeys(int(i) for i in ids))
            songs = {s["id"]: s for s in await app.songs.ne.details(ids)}
            urls = await app.songs.ne.urls(ids)
            selected = [songs[i] for i in ids if i in songs and urls.get(i)]
            app.songs.enqueue_selected(selected, d.get("by") or "主播", play_now=mode == "play", source=source)
            return ok(added=len(selected), skipped=len(ids) - len(selected), paused=app.songs.paused)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e) or "加入歌曲失败，请重试"})

    @routes.get("/api/songs/playlists")
    async def songs_playlists(request):
        try:
            offset = max(0, int(request.query.get("offset", 0)))
            return ok(**await app.songs.ne.playlists(offset))
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e) or "读取歌单失败，请重试"})

    @routes.post("/api/songs/playlist")
    async def songs_playlist(request):
        try:
            d = await request.json()
            return ok(**await app.songs.ne.playlist(d.get("id"), max(0, int(d.get("offset", 0)))))
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e) or "读取歌单失败，请重试"})

    @routes.post("/api/songs/playlist/play")
    async def songs_playlist_play(request):
        try:
            d = await request.json()
            return ok(playlist=await app.songs.play_playlist(d.get("id")))
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e) or "播放歌单失败，请重试"})

    @routes.post("/api/songs/give")
    async def songs_give(request):
        d = await request.json()
        app.songs.give(d.get("key"), int(d.get("song", 0)), int(d.get("pin", 0)))
        return ok()

    @routes.post("/api/songs/qr")
    async def songs_qr(_):
        import qrcode
        import qrcode.image.svg
        generation = reset_song_login()
        try:
            key, url = await app.songs.ne.qr_key()
            if generation != song_login["generation"]:
                raise RuntimeError("二维码已更新，请使用最新二维码")
            song_login["key"] = key
            img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=8)
            return ok(svg=img.to_string(encoding="unicode"), key=key, captcha_id=CAPTCHA_ID, device_app_id=DEVICE_APP_ID)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e) or "生成网易云二维码失败，请重试"})

    @routes.post("/api/songs/qrpoll")
    async def songs_qrpoll(request):
        try:
            data = await request.json()
            key = data.get("key")
            generation = song_login["generation"]
            if not key or key != song_login["key"]:
                raise RuntimeError("二维码已更新或已结束，请重新扫码")
            proof = {field: data[field] for field in ("secure_captcha", "yd_device_token") if field in data}
            code, msg, cookie = await app.songs.ne.qr_poll(key, **proof)
            if generation != song_login["generation"] or key != song_login["key"]:
                raise RuntimeError("二维码已更新或已结束，请重新扫码")
            if code == 803:
                if not cookie:
                    raise RuntimeError("网易云未返回登录凭证，请重新扫码")
                song_login["key"] = None
                app.cfg["songs"]["netease_cookie"] = cookie
                config.save(app.cfg)
                await app.songs.refresh_account()
                if not app.songs.account:
                    msg = "登录信息已保存；" + (app.songs.account_error or "暂未获取到账号信息，请稍后重试")
            elif code == 800:
                song_login["key"] = None
            return ok(code=code, msg=msg, account=app.songs.account if code == 803 else None)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e) or "查询网易云扫码状态失败，请重试"})

    @routes.post("/api/songs/cookie")
    async def songs_cookie(request):
        reset_song_login()
        app.cfg["songs"]["netease_cookie"] = ((await request.json()).get("cookie") or "").strip()
        config.save(app.cfg)
        await app.songs.refresh_account()
        return ok(account=app.songs.account)

    @routes.post("/api/tts/start")
    async def tts_start(_):
        nonlocal speech_switch_error
        speech_switch_error = ""
        app.engine_idle = False
        app.engine_ready.clear()
        asyncio.create_task(app.start_engine_for_live())
        return ok()

    @routes.get("/api/tts/models")
    async def tts_models_status(_):
        from dtgame import ttsd
        settings = app.cfg["tts"]
        state = await ttsd.health(settings)
        if not state.get("model"):
            state["model"] = ttsd.owned_model()
        py, script = ttsd.runtime_paths(settings)
        actual = str(state.get("model", "")).replace("\\", "/").rstrip("/").split("/")[-1]
        desired = str(settings.get("ttsd_model", "")).replace("\\", "/").rstrip("/").split("/")[-1]
        mismatch = (f"当前引擎仍是 {actual}，尚未完成模型切换" if actual else "外部引擎未提供模型信息，无法确认模型大小") if state.get("ok") and actual != desired else ""
        return ok(selected=tts_models.selected_size(settings), choices=tts_models.choices(settings),
                  voice=tts_voices.current_id(settings), voice_name=tts_voices.current_name(settings),
                  loading=bool(speech_switch_task and not speech_switch_task.done()) or state.get("phase") in ("loading", "downloading"),
                  phase=state.get("phase", ""),
                  ready=bool(state.get("ok")) and bool(actual) and actual == desired, actual=state.get("model", ""),
                  error=speech_switch_error or state.get("error", "") or mismatch,
                  memory_mib=state.get("vram_reserved_mib"),
                  private_commit_mib=ttsd.private_commit_mib(settings),
                  runtime_ready=os.path.isfile(py) and os.path.isfile(script),
                  reference_ready=os.path.isfile(ttsd._resolve_ref(settings)))

    @routes.get("/api/tts/voices")
    async def tts_voice_status(_):
        from dtgame import ttsd
        settings = app.cfg["tts"]
        return ok(current=tts_voices.current_id(settings), current_name=tts_voices.current_name(settings),
                  current_path=ttsd._resolve_ref(settings), choices=tts_voices.choices(settings))

    @routes.post("/api/tts/model")
    async def tts_model_switch(request):
        nonlocal speech_switch_task, speech_switch_error
        data = await request.json()
        preset = None
        try:
            if not isinstance(data, dict):
                raise ValueError("请选择语音模型或音色")
            size = data.get("size") or tts_models.selected_size(app.cfg["tts"])
            voice = data.get("voice")
            if voice not in (None, "", "custom"):
                preset = tts_voices.select(voice)
            patch = tts_models.selection_patch(app.cfg["tts"], size)
            if preset:
                patch["qwen_ref_audio"] = preset["file"]
        except (ValueError, TypeError) as error:
            return web.json_response({"ok": False, "error": str(error)}, status=400)
        if speech_switch_task and not speech_switch_task.done():
            return web.json_response({"ok": False, "error": "模型或音色正在切换，请等待加载完成"}, status=409)
        if getattr(getattr(app, "pipe", None), "current", None):
            return web.json_response({"ok": False, "error": "请等当前语音播完再切换模型或音色"}, status=409)
        app.cfg["tts"].update(patch)
        config.save(app.cfg)
        speech_switch_error = ""
        app.engine_idle = False
        if not (app.cfg["tts"].get("enabled", True) and app.cfg["tts"].get("qwen_enabled", True)
                and app.cfg["tts"].get("stream_enabled", True)):
            return ok(selected=size, voice=tts_voices.current_id(app.cfg["tts"]), loading=False, ready=False,
                      message="模型或音色选择已保存，启用 Qwen3-TTS 流式后生效")
        from dtgame import ttsd
        py, script = ttsd.runtime_paths(app.cfg["tts"])
        if not os.path.isfile(py) or not os.path.isfile(script) or not os.path.isfile(ttsd._resolve_ref(app.cfg["tts"])):
            speech_switch_error = f"音色文件不存在：{ttsd._resolve_ref(app.cfg['tts'])}" if preset else \
                "模型或音色选择已保存；请配置有效的流式语音环境和克隆参考音频，再启动引擎"
            return ok(selected=size, voice=tts_voices.current_id(app.cfg["tts"]), loading=False, ready=False,
                      message=speech_switch_error)

        async def switch():
            nonlocal speech_switch_error
            try:
                messages = []
                def status(message):
                    messages.append(message)
                    app.push("log", {"level": "info", "msg": message})
                if not await ttsd.ensure(dict(app.cfg["tts"]), status):
                    speech_switch_error = messages[-1] if messages else "语音模型或音色切换失败"
                else:
                    app.push("log", {"level": "info", "msg":
                        f"流式语音已切换为 {size} · {tts_voices.current_name(app.cfg['tts'])}"})
            except Exception as error:
                speech_switch_error = str(error)
            finally:
                app.engine_ready.set()
                if speech_gate is not None:
                    speech_gate.set()
        speech_gate = getattr(getattr(app, "pipe", None), "tts_ready", None)
        if speech_gate is not None:
            speech_gate.clear()
        speech_switch_task = asyncio.create_task(switch())
        if hasattr(app, "tasks"):
            app.tasks.append(speech_switch_task)
        return ok(selected=size, voice=tts_voices.current_id(app.cfg["tts"]), loading=True, ready=False)

    @routes.post("/api/tts/stop")
    async def tts_stop(_):
        nonlocal speech_switch_task
        from dtgame import ttsd
        if speech_switch_task and not speech_switch_task.done():
            speech_switch_task.cancel()
            try:
                await speech_switch_task
            except asyncio.CancelledError:
                pass
        if ttsd.owned() or app.engine.proc or getattr(app.engine, "comfy_proc", None):
            await asyncio.to_thread(app.engine.stop)
            app.engine_idle = True
            app.engine_ready.clear()
            app.push("log", {"level": "info", "msg": "已关闭本软件启动的语音引擎并释放其显存"})
            return ok()
        return web.json_response({"ok": False, "error": "引擎不是本软件启动的，请在它自己的窗口关闭"})

    @routes.get("/api/tts/weights")
    async def tts_weights(_):
        gpt, sovits = app.engine.list_weights(app.cfg["tts"]["gsv_dir"])
        return web.json_response({"gpt": gpt, "sovits": sovits})

    @routes.get("/api/tts/log")
    async def tts_log(_):
        return web.Response(text=app.engine.tail_log(80))

    @routes.get("/api/audio/devices")
    async def devices(_):
        return web.json_response(Player.devices())

    @routes.post("/api/control")
    async def control(request):
        action = (await request.json()).get("action")
        if action == "pause":
            app.pipe.paused = True
        elif action == "resume":
            app.pipe.paused = False
        elif action == "skip":
            app.player.skip()
        elif action == "clear":
            app.pipe.clear()
        app.push("log", {"level": "info", "msg": {"pause": "已暂停自动回复", "resume": "已恢复自动回复",
                                                  "skip": "已跳过当前语音", "clear": "已清空待回复队列"}.get(action, action)})
        return ok()

    @routes.post("/api/pick")
    async def pick(request):
        d = await request.json()
        path = await asyncio.get_running_loop().run_in_executor(None, pick_path, d.get("kind", "file"), d.get("initial", ""))
        return ok(path=(path or "").replace("/", "\\"))

    @routes.post("/api/quit")
    async def quit_(_):
        app.schedule.closing = app.schedule.abort_start = app.schedule.stop_requested = True
        asyncio.get_running_loop().call_later(0.3, app.stop_event.set)
        return ok()

    # ---------- 游戏自动托管 ----------
    @routes.get("/api/desktop/status")
    async def desktop_status(_):
        from dtgame import ttsd
        tts_cfg = app.cfg["tts"]
        if tts_cfg.get("stream_enabled") and tts_cfg.get("qwen_enabled"):
            engine_ready = await ttsd.alive(tts_cfg)
        else:
            engine_ready = app.engine_ready.is_set()
        kind = app._active_game()
        connected = await asyncio.to_thread(app._game_alive)
        if kind == "concert":
            return web.json_response(dict(app="WhaleTalk", running=app.concert.playing, starting=False,
                                     engine_ready=True, game_running=True, connected=True, game_kind=kind))
        fatfish = app.fatfish if kind == "fatfish" else None
        return web.json_response({
            "app": "WhaleTalk", "running": fatfish.playing if fatfish else bool(app.dt and app.dt.running),
            "starting": bool(app.dt and not app.engine_ready.is_set()),
            "engine_ready": engine_ready,
            "game_running": connected if fatfish else await asyncio.to_thread(app.game.running),
            "connected": connected,
            "game_kind": kind,
        })

    @routes.post("/api/dtgame/resume")
    async def dt_resume(request):
        data = await request.json()
        if not isinstance(data, dict) or not isinstance(data.get("new_run", False), bool):
            return web.json_response({"ok": False, "error": "new_run 必须为布尔值"}, status=400)
        return web.json_response(await app.resume_dt(data.get("new_run", False)))

    @routes.post("/api/dtgame/start")
    async def dt_start(_):
        return web.json_response(app.start_dt())

    @routes.post("/api/dtgame/stop")
    async def dt_stop(_):
        return web.json_response(await app.stop_dt())

    @routes.get("/api/dtgame/status")
    async def dt_status(_):
        running = bool(app.dt and app.dt.running)
        kind = app._active_game()
        c = app._game_cfg()
        info = {
            "running": running,
            "turns": app.dt.turns_taken if app.dt else 0,
            "game_kind": kind,
            "game_name": app._game_name(),
            "auto_launch": bool(c.get("auto_launch", True)),
        }
        if kind == "concert":
            room = app.concert
            info.update(running=room.playing, game_running=True, ready=True, why="",
                        game_text=room.tracks[room.current]["title"], program=room.program)
            return web.json_response(info)
        if kind == "climb":
            state = app.climb.snapshot()
            info.update(running=state["auto"], turns=state["turns"], game_running=True, ready=True, why="",
                        game_text=f"第 {state['round']} 局 · {state['zone']} · 最高 {state['best']} m")
            return web.json_response(info)
        if kind == "fatfish":
            game = app.fatfish
            info.update(running=game.playing, turns=game.state.get("eaten", 0), game_running=game.connected,
                        ready=game.available, why="" if game.available else "找不到大肥鱼吞噬天地的 dist 目录",
                        game_text="吞噬中" if game.playing else "游戏窗口已连接" if game.connected else "")
            info["ai_status"] = getattr(app, "fatfish_ai_status", "")
            return web.json_response(info)
        if kind == "wage":
            info["game_text"] = app.dt.status_text() if app.dt and hasattr(app.dt, "status_text") else ""
            info["game"] = app.dt.status_summary() if app.dt and hasattr(app.dt, "status_summary") else app.wage.snapshot()
            info["wage"] = app.wage.snapshot()
            info["game_running"] = True
            info["ready"] = True
            info["why"] = ""
            return web.json_response(info)
        if kind == "stardew":
            info["game_text"] = app.dt.status_text() if app.dt and hasattr(app.dt, "status_text") else ""
            info["game"] = app.dt.status_summary() if app.dt and hasattr(app.dt, "status_summary") else {}
            alive = await app._stardew_alive_async()
            info["game_running"] = alive
            why = app._config_problem(alive)
            info["ready"] = not why and alive
            info["why"] = why or ("" if alive else "星露谷 MCP 未连接，请先启动游戏")
            info["mcp_port"] = int(c.get("mcp_port", 8770))
            return web.json_response(info)
        if kind == "sts2":
            info["game_text"] = app.dt.status_text() if app.dt and hasattr(app.dt, "status_text") else ""
            info["game"] = app.dt.status_summary() if app.dt and hasattr(app.dt, "status_summary") else {}
            alive = await app._sts2_alive_async()
            info["game_running"] = alive
            why = app._config_problem(sts2_alive=alive)
            info["ready"] = not why and alive
            info["why"] = why or ("" if alive else "杀戮尖塔2 API 未连接，请先启动游戏")
            info["api_port"] = await asyncio.to_thread(lambda: app.game.sts2.api_port)
            return web.json_response(info)
        info["game_running"] = await asyncio.to_thread(app.game.running)
        why = app._config_problem()
        info.update({
            "godot": find_godot(str(c.get("godot_exe", ""))),
            "project_dir": c.get("project_dir", ""),
        })
        try:
            info["game"] = await asyncio.to_thread(app._dt_bridge().screen)
            info["ready"] = not why
            info["why"] = why
        except BridgeError as error:
            info["game"] = {}
            info["ready"] = False
            info["why"] = why or str(error)
        return web.json_response(info)

    @routes.post("/api/dtgame/launch")
    async def dt_launch(_):
        if app._is_fatfish():
            result = await app.resume_dt()
            if result.get("ok"):
                for _ in range(30):
                    if app.fatfish.connected:
                        break
                    await asyncio.sleep(.2)
            return web.json_response(result)
        if await asyncio.to_thread(app._game_alive):
            return web.json_response({"ok": True, "already": True})
        res = await app.game.launch_and_wait(app._game_alive)
        if res.get("ok"):
            app.push("log", {"level": "info", "msg": "游戏已启动"})
        return web.json_response(res)

    @routes.post("/api/dtgame/stopgame")
    async def dt_stopgame(_):
        if app._is_wage() or app._is_climb() or app._is_concert() or app._is_fatfish():
            return web.json_response({"ok": True, "program": True})
        ok = app.game.stop()
        return web.json_response({"ok": ok})

    wapp = web.Application(middlewares=[guard], client_max_size=MAX_BODY_BYTES)
    async def cleanup_speech_switch(_):
        if speech_switch_task and not speech_switch_task.done():
            speech_switch_task.cancel()
            try:
                await speech_switch_task
            except asyncio.CancelledError:
                pass
    wapp.on_cleanup.append(cleanup_speech_switch)
    if getattr(app, "climb", None) is not None:
        async def climb_context(_):
            task = asyncio.create_task(run_climb(app))
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        wapp.cleanup_ctx.append(climb_context)
    if getattr(app, "fatfish", None) is not None:
        async def fatfish_context(_):
            task = asyncio.create_task(run_fatfish(app))
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        async def close_fatfish_socket(_):
            socket = app.fatfish.socket
            if socket is not None:
                await socket.close()
        wapp.cleanup_ctx.append(fatfish_context)
        wapp.on_shutdown.append(close_fatfish_socket)
    wapp.add_routes(routes)
    wapp.router.add_static("/static", config.WEB_DIR)
    return wapp


def find_edge():
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if base:
            p = os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
            if os.path.exists(p):
                return p
    return None


def open_ui(url):
    edge = find_edge()
    if edge:
        subprocess.Popen([edge, f"--app={url}", "--window-size=1320,900"])
    else:
        webbrowser.open(url)


def port_in_use(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


async def amain(app: App):
    app.loop = asyncio.get_running_loop()
    app.stop_event = asyncio.Event()
    port = int(app.cfg.get("web_port", 8787))
    runner = web.AppRunner(build_web(app), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port, reuse_address=False).start()
    url = f"http://127.0.0.1:{port}/"
    log.info("界面地址：%s    OBS 字幕：%soverlay", url, url)
    await app.startup()
    if app.cfg.get("open_ui", True) and "--no-ui" not in sys.argv:
        open_ui(url)
    try:
        await app.stop_event.wait()
    finally:
        log.info("正在退出…")
        try:
            await asyncio.wait_for(asyncio.shield(asyncio.ensure_future(app.shutdown())), 120)
        except (Exception, asyncio.CancelledError) as e:
            log.warning("退出清理未完全完成：%r", e)
        try:
            await asyncio.wait_for(runner.cleanup(), 1)
        except (Exception, asyncio.CancelledError):
            pass
        log.info("已退出")


def main():
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetConsoleTitleW("千音ai直播工具 - 关闭此窗口即退出")
    cfg = config.load()
    port = int(cfg.get("web_port", 8787))
    if port_in_use(port):
        print("程序已经在运行，直接打开界面。")
        open_ui(f"http://127.0.0.1:{port}/")
        return
    print("=" * 60)
    print(" 千音ai直播工具  ·  B站直播 AI 语音助手   关闭此窗口即退出程序")
    print("=" * 60)
    app = App()
    try:
        asyncio.run(amain(app))
    except KeyboardInterrupt:
        pass
    logging.shutdown()
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()

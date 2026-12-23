import asyncio
import logging
import math
import os
import subprocess
import sys
import time
from types import SimpleNamespace

from live_capture import (CaptureError, OUT_H, OUT_W, WindowStreamCapture,
                          close_window, fit_borderless_client, hide_window, show_window,
                          sources, window_pixel_scale)
from live_overlay import Live2DOverlay, OverlayCompositor, OverlayError, find_edge
from live_rice import RiceCompositor
from live_subtitles import SourceSubtitles
from live_theme import StreamTheme, DEFAULTS as THEME_DEFAULTS
from live_marquee import MarqueeBanner
from live_platform import (BiliBroadcastPlatform, FaceAuthRequiredError,
                           PlatformError)

# 逻辑视口保持 720；半身取景在 WebGL 中放大，实际像素按上镜尺寸增加。
# 避免先裁成 360px 再放大，也不必传输高分辨率全身画布。
OVERLAY_BOX = 720
OVERLAY_STALL_S = 5.0
# 源画面窗口：给直播姬「窗口采集」用的那个窗口，标题要独特、好认
SOURCE_TITLE = "千音源画面"
SOURCE_W, SOURCE_H = OUT_W, OUT_H
SOURCE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "tools", "source_window.py")
_SOURCE_FIT_S = 6.0      # 等源画面窗口出现的最长时间

log = logging.getLogger(__name__)


def source_python() -> str:
    """使用项目解释器；原生模式只需标准库，旧网页模式还需 pywebview。"""
    venv = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        ".venv", "Scripts", "python.exe")
    return venv if os.path.isfile(venv) else sys.executable


def song_snapshot(app):
    """点歌状态快照，供直播画面底部的深海电台条显示。"""
    songs = getattr(app, "songs", None)
    if songs is None:
        return None
    song = getattr(songs, "current", None)
    data = None
    if song:
        try:
            pos, dur = app.player.music_progress()
        except Exception:
            pos, dur = 0.0, 0.0
        try:
            levels = app.player.music_levels()
        except Exception:
            levels = None
        data = {"qid": song.get("qid"), "name": song.get("name", ""), "artist": song.get("artist", ""),
                "by": song.get("by", ""), "source": song.get("source", "request"),
                "loading": bool(song.get("loading")), "paused": bool(getattr(songs, "paused", False)),
                "pos": pos, "dur": dur or float(song.get("dur") or 0), "levels": levels}
    return {"enabled": bool(songs.cfg.get("enabled", True)), "song": data}


class Broadcast:
    def __init__(self, app):
        self.app = app
        self.capture = WindowStreamCapture()
        self.source_subtitles = SourceSubtitles(lambda: app.cfg.get("overlay", {}))
        self.capture.source_subtitles = self.source_subtitles
        self.theme = StreamTheme(lambda: app.cfg.get("stream_theme", {}), lambda: song_snapshot(app))
        self.capture.theme_compositor = self.theme
        self.capture.marquee_compositor = MarqueeBanner(lambda: {"enabled": False} if self._is_concert() else app.cfg.get("marquee", {}))
        if getattr(app, "rice", None) is not None:
            self.capture.rice_compositor = RiceCompositor(app.rice, lambda: app.cfg.get("rice_counter", {}))
        self.capture.banner_compositor = getattr(app, "gift_banner", None)
        from live_wage import WageForeground
        self.capture.foreground_compositor = WageForeground(app)
        self.platform = None
        self.lock = asyncio.Lock()
        self.phase = "idle"
        self.error = ""
        self.started_at = 0.0
        self.watch_task = None
        self.overlay: Live2DOverlay | None = None
        self.overlay_error = ""
        self._overlay_model = None
        self._last_avatar = (None, None)
        self._avatar_frames = SimpleNamespace(frame=self.avatar_frame)
        self._closing = False
        self.source_proc = None
        self.source_hwnd = 0
        self.source_owns_preview = False
        self.source_hidden = False
        self._program_kind = None
        self.concert_renderer = None

    @property
    def source_open(self) -> bool:
        if self.source_proc is None:
            return False
        if self.source_proc.poll() is None:
            return not self.source_hidden
        self.capture.stop_source_frames()
        return False

    @property
    def running(self):
        return bool(self.capture.output_running or (self.platform and self.platform.started_room_id))

    def _is_climb(self):
        return bool(getattr(self.app, "_is_climb", lambda: False)())

    def _climb_viewing(self):
        climb = getattr(self.app, "climb", None)
        return self._is_climb() and climb is not None and climb.watchers > 0

    def _is_concert(self):
        return getattr(self.app, "_is_concert", lambda: False)()

    def _avatar_enabled(self):
        if self._is_concert():
            return False
        l2d = self.app.cfg.get("live2d", {})
        return (l2d.get("enabled") and l2d.get("overlay_in_broadcast", True)
                and (not self._is_climb() or self.app.cfg.get("climb", {}).get("avatar_enabled", True)))

    def _model_key(self):
        l2d = self.app.cfg.get("live2d", {})
        return l2d.get("model_dir"), l2d.get("model_file")

    def avatar_frame(self):
        model = self._model_key()
        overlay = self.overlay
        if overlay is not None and self._overlay_model == model:
            frame = overlay.frame()
            if frame is not None and self.overlay is overlay:
                self._last_avatar = model, frame
                return frame
        cached_model, frame = self._last_avatar
        return frame if cached_model == model else None

    def climb_compositor(self):
        return OverlayCompositor(self._avatar_frames,
                                 lambda: self.overlay_settings() if self._is_climb() else None)

    def _overlay_healthy(self):
        overlay = self.overlay
        return (overlay is not None and overlay.alive and self._overlay_model == self._model_key()
                and overlay.frame(max_age=OVERLAY_STALL_S) is not None)

    def overlay_settings(self) -> tuple[str, float, float, float | None, float | None] | None:
        """每帧调用：开关关掉时返回 None，合成器据此跳过叠加。"""
        l2d = self.app.cfg.get("live2d", {})
        if not self._avatar_enabled():
            return None

        if self._is_climb():
            section = self.app.cfg.get("climb", {})

            def position(key, default, low, high):
                value = float(section.get(key, default))
                if not math.isfinite(value) or not low <= value <= high:
                    raise ValueError("攀爬皮套位置或大小超出范围")
                return value

            return ("br", position("avatar_size", 0.42, 0.2, 1.4), 0.0,
                    position("avatar_x", 0.16, 0, 1), position("avatar_y", 0.88, 0, 1))
        if getattr(self.app, "_is_wage", lambda: False)():
            from wage import avatar_layout
            wage = self.app.cfg.get("wage", {})
            return avatar_layout(wage, self.app.wage.snapshot())
        if self.theme.active:
            theme = self.app.cfg.get("stream_theme", {})
            return ("bl", theme.get("avatar_size", THEME_DEFAULTS["avatar_size"]), 0,
                    theme.get("avatar_x", THEME_DEFAULTS["avatar_x"]),
                    theme.get("avatar_y", THEME_DEFAULTS["avatar_y"]))

        def number(key, default, low, high):
            value = float(l2d.get(key, default))
            if not math.isfinite(value) or not low <= value <= high:
                raise ValueError("Live2D 位置或大小超出范围，请重新调整")
            return value

        return (str(l2d.get("overlay_corner", "br")), number("overlay_size", 0.5, 0.2, 1.4),
                number("overlay_margin", 0.02, 0, 0.15),
                number("overlay_x", 0.5, 0, 1) if l2d.get("overlay_x") is not None else None,
                number("overlay_y", 0.5, 0, 1) if l2d.get("overlay_y") is not None else None)

    def overlay_problem(self) -> str:
        """空串表示要叠加皮套；"off" 表示不需要；其余为不可用原因。"""
        if not self._avatar_enabled():
            return "off"
        if not self._model_key()[1]:
            return "皮套叠加已开启，但还没有选择模型文件"
        if not find_edge():
            return "找不到 Microsoft Edge，直播画面不会有皮套"
        return ""

    def overlay_render_settings(self) -> dict:
        """渲染最终取景，保证放大皮套时有足够像素；每帧读取以支持实时调整。"""
        settings = self.overlay_settings()
        height = round(OUT_H * settings[1]) if settings else OVERLAY_BOX
        # 按 128px 分档，拖动大小时避免每帧重建 WebGL 缓冲区。
        size = max(OVERLAY_BOX, math.ceil(height / 128) * 128)
        wage = bool(getattr(self.app, "_is_wage", lambda: False)())
        if self._is_climb():
            zoom = float(self.app.cfg.get("climb", {}).get("avatar_zoom", 2.0))
        elif wage:
            zoom = self.app.cfg.get("wage", {}).get("avatar_zoom", 1.8)
        elif self.theme.active:
            zoom = self.app.cfg.get("stream_theme", {}).get("avatar_zoom", THEME_DEFAULTS["avatar_zoom"])
        else:
            zoom = 1
        view = {"size": size, "zoom": zoom}
        if wage:
            state = self.app.wage.snapshot()
            view["office"] = {"status": state.get("status", "working"),
                              "paused": bool(state.get("paused")),
                              "typing": bool(state.get("typing_enabled", True)),
                              "work_time": float(state.get("focus_s") or 0),
                              "slack_kind": (state.get('slack_event') or {}).get('id', ''),
                              "speed": float(state.get("speed") or 1)}
        return view

    async def prepare_overlay(self) -> None:
        """预览/配置变化时准备渲染器，保留失败原因供界面展示和开播校验。"""
        problem = self.overlay_problem()
        if problem == "off":
            await asyncio.to_thread(self.stop_overlay)
            self.overlay_error = ""
            return
        if problem:
            await asyncio.to_thread(self.stop_overlay)
            self.overlay_error = problem
            self.app.push("log", {"level": "warn", "msg": problem})
            return
        try:
            self.overlay_settings()
        except (TypeError, ValueError) as error:
            self.overlay_error = str(error)
            return
        if not self._overlay_healthy():
            if self.overlay is not None:
                await asyncio.to_thread(self.stop_overlay, True)
            port = int(self.app.cfg.get("web_port", 8787))
            url = f"http://127.0.0.1:{port}/live2d?overlay=1"
            overlay = Live2DOverlay(self.overlay_render_settings)
            self._overlay_model = self._model_key()
            self.overlay = overlay
            try:
                await asyncio.to_thread(overlay.start, url, OVERLAY_BOX)
            except (OverlayError, OSError) as error:
                self.overlay_error = str(error)
                self.app.push("log", {"level": "warn", "msg": f"皮套渲染暂不可用：{error}"})
                await asyncio.to_thread(self.stop_overlay, True)
                return
        self.overlay_error = ""
        self.capture.compositor_error = ""
        if self.capture.previewing and self.capture.compositor is None:
            self.capture.compositor = OverlayCompositor(self._avatar_frames, self.overlay_settings)
            self.app.push("log", {"level": "info", "msg": "皮套已叠加到直播画面"})

    async def refresh_overlay(self) -> None:
        async with self.lock:
            if not self._closing and (self.capture.previewing or self._climb_viewing()):
                await self.prepare_overlay()

    async def overlay_watchdog(self, interval: float = 3.0) -> None:
        """重挂停帧渲染器或脱落的合成器，按节目和浏览器源的使用情况回收。"""
        failures = 0
        next_try = 0.0
        while True:
            await asyncio.sleep(interval)
            async with self.lock:
                if self._closing:
                    return
                requested = self.capture.previewing or self._climb_viewing()
                problem = self.overlay_problem() if requested else "off"
                if problem:
                    if self.overlay is not None or self._last_avatar[1] is not None:
                        await asyncio.to_thread(self.stop_overlay)
                    self.overlay_error = "" if problem == "off" else problem
                    failures, next_try = 0, 0.0
                    continue
                needs_compositor = self.capture.previewing and self.capture.compositor is None
                healthy = self._overlay_healthy()
                if healthy and not needs_compositor:
                    failures, next_try = 0, 0.0
                    continue
                now = time.monotonic()
                if now < next_try:
                    continue
                if self.overlay is not None and not healthy:
                    self.overlay_error = self.overlay.error or "Live2D 停止出帧，正在恢复"
                try:
                    await self.prepare_overlay()
                except Exception:
                    log.exception("皮套重挂失败")
                if self._overlay_healthy() and (not self.capture.previewing or self.capture.compositor is not None):
                    failures, next_try = 0, 0.0
                else:
                    failures += 1
                    next_try = time.monotonic() + min(3.0 * failures, 30.0)

    def stop_overlay(self, keep_last: bool = False) -> None:
        overlay, self.overlay = self.overlay, None
        self._overlay_model = None
        if not keep_last:
            self.capture.compositor = None
            self.capture.compositor_error = ""
            self._last_avatar = (None, None)
        if overlay is not None:
            overlay.stop()

    async def account(self):
        try:
            result = await BiliBroadcastPlatform(self.app.cfg.get("bili_cookie", "")).account()
        except PlatformError as error:
            result = {"ok": False, "logged_in": False, "room_id": 0, "error": str(error)}
        self.app.bili.login_uid = result.get("uid") if result.get("logged_in") else None
        self.app.bili.login_name = result.get("name", "") if result.get("logged_in") else ""
        return result

    async def update_title(self, title):
        try:
            return await BiliBroadcastPlatform(self.app.cfg.get("bili_cookie", "")).update_title(title)
        except PlatformError as error:
            return {"ok": False, "error": str(error)}

    async def update_cover(self, image_path):
        try:
            return await BiliBroadcastPlatform(self.app.cfg.get("bili_cookie", "")).update_cover(image_path)
        except PlatformError as error:
            return {"ok": False, "error": str(error)}

    async def login(self):
        result = await self.account()
        if result.get("logged_in"):
            self.app.bili.login_uid = result["uid"]
            self.app.bili.login_name = result["name"]
            if result.get("room_id"):
                import config
                self.app.cfg["room_id"] = result["room_id"]
                config.save(self.app.cfg)
                await self.app.connect()
        else:
            self.app.bili.login_uid, self.app.bili.login_name = None, ""
            self.app.push("log", {"level": "warn", "msg": result.get("error") or "请先登录主播账号"})
        return result

    async def update_notice(self, notice: str):
        try:
            result = await BiliBroadcastPlatform(self.app.cfg.get("bili_cookie", "")).update_notice(notice)
            self.app.push("log", {"level": "info", "msg": "直播间公告已更新"})
            return result
        except PlatformError as error:
            return {"ok": False, "error": str(error)}

    async def sources(self):
        try:
            return {"ok": True, **await asyncio.to_thread(sources)}
        except (CaptureError, OSError) as error:
            return {"ok": False, "error": str(error), "windows": [], "audio": []}

    @staticmethod
    def selection(data):
        if not isinstance(data, dict):
            raise ValueError("请选择游戏窗口和声音设备")
        hwnd, audio = data.get("hwnd"), data.get("audio_device")
        if type(hwnd) is not int or hwnd <= 0 or type(audio) is not int or audio < 0:
            raise ValueError("请选择有效的游戏窗口和声音输出设备")
        return hwnd, audio

    @staticmethod
    def program_audio(data):
        audio = data.get("audio_device") if isinstance(data, dict) else None
        if type(audio) is not int or audio < 0:
            raise ValueError("请选择声音输出设备")
        return audio

    async def preview(self, data):
        async with self.lock:
            if self.running:
                return {"ok": False, "error": "直播期间不能切换采集源，请先停止直播"}
            try:
                program = self._program_source()
                if program is not None:
                    kind = "concert" if self._is_concert() else ("climb" if self._is_climb() else "wage")
                    audio = self.program_audio(data)
                    if (self.capture.previewing and self.capture.program is not None
                            and self._program_kind == kind
                            and (kind != "concert" or self.concert_renderer and self.concert_renderer.alive
                                 and not self.capture.error)
                            and self.capture.audio_device == audio):
                        await self.prepare_overlay()
                        self.phase, self.error = "preview", ""
                        return {"ok": True, "already": True, "program": True}
                    self.error = ""
                    if self.capture.previewing:
                        await asyncio.to_thread(self.capture.stop_preview)
                    await self._close_concert()
                    if kind == "concert":
                        devices = await self.sources()
                        if audio != devices.get("default_audio"):
                            raise ValueError("歌房通过浏览器播放，请选择系统默认声音输出设备")
                        self.concert_renderer = Live2DOverlay(concert=True)
                        self.app.concert.program = True
                        port = int(self.app.cfg.get("web_port", 8787))
                        try:
                            await asyncio.to_thread(self.concert_renderer.start,
                                                    f"http://127.0.0.1:{port}/concert?program=1", 1080)
                        except OverlayError as exc:
                            raise CaptureError("唱歌舞台加载失败：" + str(exc)) from exc
                    await asyncio.to_thread(self.capture.start_program, program, audio)
                    if kind == "concert":
                        songs = self.app.songs
                        if not songs.paused and (songs.current or songs.queue or songs.loop_playlist):
                            songs.control("pause")
                        self.app.concert.transport(True)
                    self._program_kind = kind
                    await self.prepare_overlay()
                    self.phase = "preview"
                    return {"ok": True, "program": True}
                hwnd, audio = self.selection(data)
                if hwnd == self.source_hwnd:
                    # 源画面窗口里放的就是这条采集链的输出，采它等于让自己喂自己，
                    # WGC 在这种回环里会连崩带停整个服务。
                    raise ValueError("「%s」窗口就是千音输出的画面，不能采集它自己" % SOURCE_TITLE)
                if (self.capture.previewing and self.capture.hwnd == hwnd
                        and self.capture.audio_device == audio):
                    # 同一个窗口+设备重复点预览很常见（换皮套设置、界面重进都会点）。
                    # 停掉正在用的 WGC 会话再重开，实测会把整个服务崩掉，没必要冒这个险。
                    await self.prepare_overlay()
                    self.phase, self.error = "preview", ""
                    return {"ok": True, "already": True}
                self.error = ""
                if self.capture.previewing:
                    await asyncio.to_thread(self.capture.stop_preview)
                await self._close_concert()
                await asyncio.to_thread(self.capture.start_preview, hwnd, audio)
                await self.prepare_overlay()
                self.phase = "preview"
                return {"ok": True}
            except (CaptureError, ValueError, OSError) as error:
                if not self.capture.previewing:
                    await self._close_concert()
                self.error = str(error)
                self.phase = "error"
                return {"ok": False, "error": self.error}

    async def _close_concert(self):
        if self.concert_renderer is not None:
            renderer, self.concert_renderer = self.concert_renderer, None
            self.app.concert.transport(False)
            self.app.concert.program = False
            await asyncio.to_thread(renderer.stop)

    def _program_source(self):
        if self._is_concert():
            return lambda: self.concert_renderer.frame(max_age=2.5)
        if getattr(self.app, "_is_climb", lambda: False)():
            return self.app.climb_scene.frame
        if getattr(self.app, "_is_wage", lambda: False)():
            return lambda: self.app.wage.frame()
        return None

    async def stop_preview(self):
        async with self.lock:
            if self.running:
                return {"ok": False, "error": "请先停止直播，再关闭预览"}
            keep_source = (self.source_proc is not None and self.source_proc.poll() is None
                           and bool(self.source_hwnd))
            await asyncio.to_thread(self.capture.stop_preview, keep_source)
            await self._close_concert()
            if not self._climb_viewing():
                await asyncio.to_thread(self.stop_overlay)
                self.overlay_error = ""
            self.phase = "idle"
            self.error = ""
            return {"ok": True}

    async def start_source(self, data) -> dict:
        """开一个「源画面」窗口：里面就是千音要播的完整画面（游戏+皮套+字幕）。

        存在的理由：B站对网页/API 开播通道要人脸认证（60024），而直播姬那条通道不用。
        所以这里不去伪造客户端绕认证，而是把画面做成一个普通窗口，让直播姬自己采集、
        自己开播；千音只负责画面合成、配音和弹幕互动，完全不碰平台开播接口。
        """
        if self.running:
            return {"ok": False, "error": "千音正在直播，不需要源画面窗口"}
        was_previewing = bool(self.capture.previewing)
        res = await self.preview(data)
        if not res.get("ok"):
            return res
        if self.overlay_error:
            error = self.overlay_error
            if not was_previewing:
                await self.stop_preview()
            return {"ok": False, "error": error}
        if self.source_open:
            return {"ok": True, "already": True, "title": SOURCE_TITLE}
        scale = await asyncio.to_thread(self.capture.pixel_scale) or 1.0
        if (self.source_proc is not None and self.source_proc.poll() is None
                and self.source_hwnd):
            # 直播姬按窗口句柄记采集目标：关闭时只隐藏，下次沿用同一个窗口，
            # 否则每次开窗口句柄都变，直播间里就得重新选一次采集窗口。
            self.capture.start_source_frames()
            self.source_hidden = False
            shown = await asyncio.to_thread(show_window, self.source_hwnd)
            client = await self.fit_source_window(scale, set()) if shown else (0, 0)
            if shown and client != (0, 0):
                self.source_owns_preview = not was_previewing
                self.app.push("log", {"level": "info", "msg":
                    f"源画面窗口已重新显示，沿用同一个窗口；直播姬里不用重新选「{SOURCE_TITLE}」"})
                return {"ok": True, "already": True, "reused": True, "title": SOURCE_TITLE,
                        "width": SOURCE_W, "height": SOURCE_H, "client": list(client)}
            await self.stop_source(destroy=True)
        port = int(self.app.cfg.get("web_port", 8787))
        url = f"http://127.0.0.1:{port}/source?w={SOURCE_W}&h={SOURCE_H}"
        # 窗口尺寸先按显示器缩放折算成逻辑像素，零头交给 fit_borderless_client 闭环补齐
        cmd = [source_python(), SOURCE_SCRIPT, url, SOURCE_TITLE,
               str(round(SOURCE_W / scale)), str(round(SOURCE_H / scale)), "60", "60"]
        # 上一轮残留的同名窗口先记下：按 pid 认不出我们自己的窗口（子进程会 re-exec，
        # 窗口归属在孙进程上），只能认「新出现的窗口」。
        stale = {w["hwnd"] for w in (await asyncio.to_thread(sources)).get("windows", [])
                 if w.get("title") == SOURCE_TITLE}
        try:
            name = self.capture.start_source_frames()
            cmd.extend(["--shared-memory", name])
            self.source_proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as error:
            self.capture.stop_source_frames()
            if not was_previewing:
                await self.stop_preview()
            return {"ok": False, "error": f"源画面窗口启动失败：{error}"}
        self.source_owns_preview = not was_previewing
        client = await self.fit_source_window(scale, stale)
        if self.source_proc.poll() is not None or client == (0, 0):
            err = "源画面原生窗口启动失败，请查看本机窗口或共享内存是否可用"
            await self.stop_source(destroy=True)
            self.app.push("log", {"level": "warn", "msg": err})
            return {"ok": False, "error": err}
        self.app.push("log", {"level": "info",
                              "msg": f"源画面窗口已开启：在直播姬里添加「窗口采集」选择「{SOURCE_TITLE}」，"
                                     f"音频选系统声音（游戏声和千音配音都从这里走）；选一次后关掉再开会沿用同一窗口"})
        if client != (SOURCE_W, SOURCE_H):
            self.app.push("log", {"level": "warn",
                                  "msg": f"源画面窗口客户区是 {client[0]}x{client[1]}，"
                                         f"和输出 {SOURCE_W}x{SOURCE_H} 不一致，画面会被再缩放一次；"
                                         f"直播姬里请把采集尺寸设为不缩放"})
        return {"ok": True, "title": SOURCE_TITLE, "width": SOURCE_W, "height": SOURCE_H,
                "client": list(client or [0, 0])}

    async def fit_source_window(self, scale: float = 1.0, stale=()) -> tuple[int, int]:
        """等源画面窗口出现，把客户区精确调到输出尺寸，让直播姬采到的每个像素都是原生像素。

        窗口只能按逻辑像素设，所以设的是 SOURCE_W/scale，回报给界面时再乘回缩放。
        `stale` 是开窗口前就在屏幕上的同名窗口（上一轮服务崩掉留下的），那些不归我们管。
        """
        got = (0, 0)
        deadline = time.monotonic() + _SOURCE_FIT_S
        while True:
            for w in (await asyncio.to_thread(sources)).get("windows", []):
                if w.get("title") != SOURCE_TITLE or w["hwnd"] in stale:
                    continue
                # The native source is DPI-aware. Read its exact monitor DPI;
                # estimating from the game's borders can shrink 1920 by a few
                # pixels and introduce another scale operation in live capture.
                scale = await asyncio.to_thread(window_pixel_scale, w["hwnd"], scale)
                target = (max(2, round(SOURCE_W / scale)), max(2, round(SOURCE_H / scale)))
                got = await asyncio.to_thread(fit_borderless_client, w["hwnd"], *target)
                self.source_hwnd = w["hwnd"]
                return (round(got[0] * scale), round(got[1] * scale))
            if time.monotonic() >= deadline:
                return got
            await asyncio.sleep(0.25)

    async def stop_source(self, destroy: bool = False) -> dict:
        # 直播姬按窗口句柄记采集目标。普通关闭只隐藏窗口、保留进程和共享内存，
        # 下次开启复用同一个句柄；退出软件或窗口失效时才真正销毁。
        if (not destroy and self.source_proc is not None and self.source_proc.poll() is None
                and self.source_hwnd):
            await asyncio.to_thread(hide_window, self.source_hwnd)
            self.source_hidden = True
            owns, self.source_owns_preview = self.source_owns_preview, False
            self.app.push("log", {"level": "info", "msg":
                "源画面已隐藏（窗口句柄保留）；下次开启沿用同一个窗口，直播姬里不用重新选"})
            if not owns:
                return {"ok": True, "hidden": True}
            result = await self.stop_preview()
            if isinstance(result, dict):
                result.setdefault("hidden", True)
            return result
        self.source_hidden = False
        self.capture.stop_source_frames()
        proc, self.source_proc = self.source_proc, None
        hwnd, self.source_hwnd = self.source_hwnd, 0
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                await asyncio.to_thread(proc.wait, 5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if hwnd:
            # 那个进程会 re-exec，terminate 只杀得到外壳，窗口得自己关一次
            await asyncio.to_thread(close_window, hwnd)
        owns, self.source_owns_preview = self.source_owns_preview, False
        return await self.stop_preview() if owns else {"ok": True}

    async def start(self, data):
        async with self.lock:
            if self.running:
                return {"ok": False, "error": "千音已经在直播，请勿重复开播"}
            if self.source_open:
                return {"ok": False, "error": "源画面窗口还开着（直播姬在用），请先点「关闭源画面」再用千音开播"}
            try:
                program = self._program_source()
                if program is not None:
                    hwnd, audio = 0, self.program_audio(data)
                else:
                    hwnd, audio = self.selection(data)
                if self._is_concert() and (not self.concert_renderer or not self.concert_renderer.alive):
                    raise ValueError("请先预览唱歌舞台")
                if data.get("confirm") is not True:
                    raise ValueError("开播前需要确认公开直播")
                if program is not None:
                    if (not self.capture.previewing or self.capture.program is None
                            or self.capture.audio_device != audio):
                        raise ValueError("请先预览节目画面和声音，再开始直播")
                elif (not self.capture.previewing or self.capture.hwnd != hwnd
                      or self.capture.audio_device != audio):
                    raise ValueError("请先预览当前窗口和声音，再开始直播")
                if self.capture.error:
                    raise CaptureError(self.capture.error)
                devices = await asyncio.to_thread(sources)
                if not devices["ffmpeg_ready"]:
                    raise CaptureError("找不到直播编码器，暂不能开播")
                await self.prepare_overlay()
                if self.overlay_error:
                    raise OverlayError(self.overlay_error)
                self.phase, self.error = "starting", ""
                self.platform = BiliBroadcastPlatform(self.app.cfg.get("bili_cookie", ""))
                result = await self.platform.begin()
                await asyncio.to_thread(self.capture.start_output, result["url"])
                self.started_at = time.monotonic()
                self.phase = "live"
                self.watch_task = asyncio.create_task(self._watch())
                self.app.push("log", {"level": "info", "msg": f"B站直播已开始，直播间 {result['room_id']}"})
                return {"ok": True, "room_id": result["room_id"]}
            except (PlatformError, CaptureError, OverlayError, ValueError, OSError) as error:
                self.error = str(error)
                # 开播失败只弹在界面上，事后查不到；写进日志才能看清 B站到底回了什么
                self.app.push("log", {"level": "warn", "msg": f"开播失败：{self.error}"})
                await asyncio.to_thread(self.capture.stop_output)
                if self.platform and self.platform.started_room_id:
                    try:
                        await self.platform.end()
                    except PlatformError as stop_error:
                        self.error += "；" + str(stop_error)
                self.phase = "error"
                return {"ok": False, "error": self.error}

    async def _watch(self):
        try:
            while self.phase == "live":
                await asyncio.sleep(1)
                if not self.capture.output_running or self.capture.error:
                    reason = self.capture.error or "视频编码进程已退出"
                    await self.stop()
                    self.phase, self.error = "error", reason
                    return
        except asyncio.CancelledError:
            pass

    async def stop(self):
        async with self.lock:
            self.phase = "stopping"
            if self.concert_renderer is not None:
                self.app.concert.transport(False)
            if self.watch_task and self.watch_task is not asyncio.current_task():
                self.watch_task.cancel()
                try:
                    await self.watch_task
                except asyncio.CancelledError:
                    pass
            self.watch_task = None
            await asyncio.to_thread(self.capture.stop_output)
            try:
                if self.platform:
                    await self.platform.end()
            except PlatformError as error:
                self.phase, self.error = "error", "本地推流已停止，但 B站停播未完成：" + str(error)
                return {"ok": False, "error": self.error}
            self.phase = "preview" if self.capture.previewing else "idle"
            if not self.capture.previewing and not self._climb_viewing():
                await asyncio.to_thread(self.stop_overlay)
            self.error = ""
            return {"ok": True}

    async def stop_external(self, room_id):
        """只在明确选择直播姬停播时使用，不改变普通关闭/退出的清理范围。"""
        async with self.lock:
            try:
                return await BiliBroadcastPlatform(self.app.cfg.get("bili_cookie", "")).end_external(room_id)
            except PlatformError as error:
                return {"ok": False, "error": str(error)}

    async def close(self):
        self._closing = True
        result = await self.stop()
        await self.stop_source(destroy=True)
        await asyncio.to_thread(self.capture.stop_preview)
        await self._close_concert()
        await asyncio.to_thread(self.stop_overlay)
        return result

    def status(self):
        state = self.capture.snapshot()
        if self.concert_renderer:
            state["concert_fps"] = self.concert_renderer.snapshot()["avatar_fps"]
        if state.get("error") and not self.running:
            self.phase = "error"
        overlay = self.overlay
        enabled = self._avatar_enabled()
        overlay_error = (self.overlay_error or (overlay.error if overlay else "") or
                         getattr(self.capture, "compositor_error", "")) if enabled else ""
        consumer_ready = self.capture.compositor if self.capture.previewing else self._climb_viewing()
        ready = bool(enabled and not overlay_error and consumer_ready and overlay
                     and overlay.frame() is not None)
        timing = overlay.snapshot() if overlay is not None and callable(getattr(overlay, "snapshot", None)) else {}
        if not isinstance(timing, dict):
            timing = {}
        return {**state, **timing, "phase": self.phase,
                "error": (self.error or state.get("error", "") or state.get("theme_error", "")
                          or state.get("foreground_error", "")),
                "running": self.running, "overlay": ready, "source": self.source_open,
                "source_title": SOURCE_TITLE if self.source_open else "",
                "overlay_error": overlay_error,
                "seconds": time.monotonic() - self.started_at if self.running and self.started_at else 0}

    def frame(self):
        return self.capture.frame_jpeg()

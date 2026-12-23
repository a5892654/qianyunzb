"""把 Live2D 皮套渲染成带透明通道的 RGBA 帧，供直播画面叠加使用。

用无头 Edge 打开 /live2d 页面，通过 CDP 读取 WebGL 画布的透明 PNG。
直接读取画布可保留 alpha，不依赖浏览器截屏是否输出透明通道。
"""
from __future__ import annotations

import asyncio
import base64
import collections
import json
import logging
import os
import shutil
import subprocess
import struct
import tempfile
import threading
import time
import uuid
from pathlib import Path

import cv2
import numpy as np

from procutil import bind_to_app, kill_tree, start_unelevated

log = logging.getLogger(__name__)

_EDGE_CANDIDATES = ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")
_MAX_EDGE_MS = 40000
_BLANK_GRACE_S = 8.0
_FRAME_INTERVAL_S = 1 / 30
# 管理员服务继承的令牌起不了 Edge 的 DevTools，优先降权到桌面用户再试，
# 最后才退回沙箱/无沙箱的老路径。
_LAUNCH_MODES = ("detour", "direct", "no-sandbox")


def _devtools_endpoint(profile: Path) -> tuple[int, str] | None:
    try:
        port, browser = (profile / "DevToolsActivePort").read_text(encoding="ascii").splitlines()[:2]
        port = int(port)
    except (OSError, ValueError):
        return None
    if 1 <= port <= 65535 and browser.startswith("/devtools/browser/"):
        return port, f"ws://127.0.0.1:{port}{browser}"
    return None


class OverlayError(RuntimeError):
    """面向用户的错误信息。"""


def find_edge() -> str | None:
    for var in _EDGE_CANDIDATES:
        base = os.environ.get(var)
        if not base:
            continue
        path = os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
        if os.path.isfile(path):
            return path
    for base in (r"C:\Program Files (x86)", r"C:\Program Files"):
        path = os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
        if os.path.isfile(path):
            return path
    return None


def _decode_png(raw: bytes) -> np.ndarray | None:
    image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
    if image is None or image.ndim != 3 or image.shape[2] != 4:
        return None
    return image


def _decode_raw(raw: bytes) -> np.ndarray:
    if len(raw) < 16:
        raise OverlayError("Live2D 原始帧数据不完整")
    magic, width, height, premultiplied = struct.unpack_from("<4I", raw)
    if (magic != 0x31525951 or not 1 <= width <= 2160 or not 1 <= height <= 2160
            or premultiplied not in (0, 1) or len(raw) != 16 + width * height * 4):
        raise OverlayError("Live2D 原始帧尺寸无效")
    rgba = np.frombuffer(raw, np.uint8, offset=16).reshape(height, width, 4)[::-1]
    image = cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA)
    return cv2.cvtColor(image, cv2.COLOR_mRGBA2RGBA) if premultiplied else image


class Live2DOverlay:
    """后台线程把 Live2D 渲染成 RGBA 帧；调用方只取最新一帧。"""

    def __init__(self, render_settings=None, *, concert=False) -> None:
        self.concert = concert
        self._render_settings = render_settings
        self._lock = threading.Lock()
        self._frame: np.ndarray | None = None
        self._frame_at = 0.0
        self._error = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._ready = threading.Event()
        self._viewport = 720
        self.width = 0
        self.height = 0
        self._transport = "png"
        self._frame_times = collections.deque(maxlen=180)
        self._read_times = collections.deque(maxlen=90)

    def snapshot(self):
        now = time.monotonic()
        with self._lock:
            recent = [at for at in self._frame_times if now - at < 3]
            return {"avatar_transport": self._transport,
                    "avatar_fps": round((len(recent) - 1) / max(now - recent[0], 0.001), 1) if len(recent) > 1 else 0.0,
                    "avatar_read_ms": round(sum(self._read_times) / len(self._read_times), 1) if self._read_times else 0.0}

    @property
    def error(self) -> str:
        with self._lock:
            return self._error

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._error)

    def start(self, url: str, box: int, timeout: float = 45.0) -> None:
        if self.alive:
            return
        if self._thread:
            self.stop()
        edge = find_edge()
        if not edge:
            raise OverlayError("找不到 Microsoft Edge，无法渲染 Live2D 皮套")
        self._url = url
        self._viewport = int(box)
        self._stop.clear()
        self._ready.clear()
        with self._lock:
            self._frame, self._error, self._frame_at = None, "", 0.0
            self._frame_times.clear()
            self._read_times.clear()
        self._thread = threading.Thread(target=self._run, args=(edge,), name="l2d-overlay", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            err = self.error
            self.stop()
            raise OverlayError(err or "Live2D 皮套渲染超时")
        err = self.error
        if err:
            self.stop()
            raise OverlayError(err)

    def frame(self, max_age: float = 1.0) -> np.ndarray | None:
        with self._lock:
            frame, at = self._frame, self._frame_at
        if frame is None or time.monotonic() - at > max_age:
            return None
        return frame


    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                kill_tree(proc.pid)
                proc.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5)
        self._thread = None
        self._proc = None
        with self._lock:
            self._frame = None

    # ---------------- 内部线程 ----------------

    def _run(self, edge: str) -> None:
        # 失败直接退出；重挂由 Broadcast 的看门狗新建实例完成，避免同线程反复
        # asyncio.run 时 proactor 事件循环关闭竞态（实测会卡死在 TCPSite）。
        try:
            asyncio.run(self._serve(edge))
        except OverlayError as exc:
            self._fail(str(exc))
        except Exception as exc:  # noqa: BLE001 - 线程里必须兜住，否则错误丢失
            self._fail(f"Live2D 叠加层异常：{exc}")
        finally:
            if not self._stop.is_set():
                log.warning("Live2D 皮套渲染停止：%s", self.error or "无输出")

    def _fail(self, msg: str) -> None:
        with self._lock:
            if not self._error:
                self._error = msg
        self._ready.set()

    async def _serve(self, edge: str) -> None:
        import aiohttp
        from aiohttp import web
        bridge = web.Application()
        path = "/frames/" + uuid.uuid4().hex
        bridge.router.add_get(path, self._receive_frames)
        runner = web.AppRunner(bridge)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self._bridge_url = f"ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}{path}"
        try:
            async with aiohttp.ClientSession() as session:
                for mode in _LAUNCH_MODES:
                    if self._stop.is_set():
                        return
                    profile = Path(tempfile.mkdtemp(prefix=f"qianyin-l2d-{os.getpid()}-"))
                    proc = None
                    try:
                        try:
                            proc = self._launch(edge, mode, profile)
                        except OSError as exc:
                            log.warning("Live2D 无头 Edge 启动失败（%s）：%s", mode, exc)
                            continue
                        ws_url = await self._wait_target(session, profile, proc,
                                                         10.0 if mode == "no-sandbox" else 15.0)
                        if not ws_url:
                            continue
                        if mode != _LAUNCH_MODES[0]:
                            log.info("Live2D 无头 Edge 已用 %s 方式启动", mode)
                        await self._capture_frames(ws_url)
                        return
                    finally:
                        await self._close_browser(session, profile)
                        if proc is not None and proc.poll() is None:
                            try:
                                proc.wait(timeout=1)
                            except subprocess.TimeoutExpired:
                                try:
                                    kill_tree(proc.pid)
                                except OSError:
                                    proc.kill()
                        # Windows 可能在 DevTools 断开后短暂保留配置文件句柄。
                        for _ in range(10):
                            shutil.rmtree(profile, ignore_errors=True)
                            if not profile.exists():
                                break
                            await asyncio.sleep(0.1)
            raise OverlayError("Live2D 渲染窗口没有响应")
        finally:
            await runner.cleanup()

    def _launch(self, edge: str, mode: str, profile: Path):
        args = [edge, "--headless=new", "--remote-debugging-port=0",
                f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                "--use-angle=default", "--enable-gpu", "--disable-gpu-vsync",
                "--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--disable-features=CalculateNativeWinOcclusion,Translate",
                "--autoplay-policy=no-user-gesture-required" if self.concert else "--mute-audio"]
        if mode == "no-sandbox":
            args.append("--no-sandbox")
        args.append("about:blank")
        if mode == "detour":
            proc, how = start_unelevated(args)
            log.info("Live2D 无头 Edge 启动方式：%s", how)
            if "降权失败" in how:
                log.warning("Live2D 无头 Edge 降权启动失败，改用普通启动：%s", how)
        else:
            proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self._proc = proc
        try:
            bind_to_app(proc.pid)
        except Exception:
            pass
        return proc

    def _accept_frame(self, image, started):
        if not np.any(image[..., 3] > 8):
            return False
        with self._lock:
            recovered = bool(self._error)
            self._error = ""
            self._frame, self._frame_at = image, time.monotonic()
            self._frame_times.append(self._frame_at)
            self._read_times.append((self._frame_at - started) * 1000)
            self.height, self.width = image.shape[:2]
        if recovered:
            log.info("Live2D 皮套渲染已恢复")
        self._ready.set()
        return True

    async def _receive_frames(self, request):
        from aiohttp import web, WSMsgType
        ws = web.WebSocketResponse(max_msg_size=32 * 1024 * 1024, heartbeat=10, compress=False)
        await ws.prepare(request)
        deadline = time.monotonic() + _MAX_EDGE_MS / 1000
        blank_since = None
        next_frame = time.monotonic()
        try:
            while not self._stop.is_set():
                started = time.monotonic()
                if not self.concert:
                    await ws.send_json(self._render_settings() if self._render_settings else {})
                msg = await ws.receive(timeout=5)
                if msg.type == WSMsgType.BINARY:
                    if self.concert:
                        self._transport = "jpeg"
                        bgr = cv2.imdecode(np.frombuffer(msg.data, np.uint8), cv2.IMREAD_COLOR)
                        if bgr is None or bgr.shape != (1080, 1920, 3):
                            raise OverlayError("歌房画面尺寸无效")
                        image = cv2.cvtColor(bgr, cv2.COLOR_BGR2BGRA)
                    else:
                        self._transport = "raw"
                        image = _decode_raw(msg.data)
                    if self._accept_frame(image, started):
                        blank_since = None
                    else:
                        blank_since = blank_since or started
                        if started - blank_since > _BLANK_GRACE_S:
                            raise OverlayError("Live2D 画面为空白，请在皮套页调整取景或检查模型")
                elif msg.type == WSMsgType.TEXT:
                    state = json.loads(msg.data)
                    if state.get("error"):
                        raise OverlayError(str(state["error"]))
                    if time.monotonic() > deadline:
                        raise OverlayError("Live2D 模型加载超时，请检查模型文件和渲染库")
                else:
                    if not self._stop.is_set():
                        raise OverlayError("Live2D 原始帧通道已断开")
                    break
                if self.concert:
                    await ws.send_str("ok")
                    continue
                next_frame += _FRAME_INTERVAL_S
                now = time.monotonic()
                if next_frame < now - _FRAME_INTERVAL_S:
                    next_frame = now
                await asyncio.sleep(max(0.001, next_frame - now))
        except Exception as error:
            if not self._stop.is_set():
                self._fail(str(error) or "Live2D 原始帧读取超时，请检查显卡负载")
        finally:
            await ws.close()
        return ws

    async def _wait_target(self, session, profile: Path, proc, timeout: float) -> str | None:
        import aiohttp

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._stop.is_set():
            endpoint = _devtools_endpoint(profile)
            if endpoint is not None:
                port, _ = endpoint
                try:
                    async with session.get(f"http://127.0.0.1:{port}/json/list", timeout=2) as resp:
                        for target in await resp.json():
                            if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                                return target["webSocketDebuggerUrl"]
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    pass
            elif proc.poll() not in (None, 0):
                return None
            # Edge 可能在 DevTools 就绪前把启动交给另一个进程，并以状态 0 退出。
            await asyncio.sleep(0.1)
        return None

    async def _close_browser(self, session, profile: Path) -> None:
        import aiohttp

        endpoint = _devtools_endpoint(profile)
        if endpoint is None:
            return
        _, url = endpoint
        # 启动器可能已经退出，直接关闭写入此配置目录的实际浏览器。
        try:
            async with asyncio.timeout(2):
                async with session.ws_connect(url) as ws:
                    await ws.send_json({"id": 1, "method": "Browser.close"})
                    async for _ in ws:
                        pass
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass

    async def _capture_frames(self, ws_url: str) -> None:
        import aiohttp

        width, height = (1920, 1080) if self.concert else (self._viewport, self._viewport)
        msg_id = 0

        async def command(ws, method: str, params: dict | None = None):
            nonlocal msg_id
            msg_id += 1
            await ws.send_str(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
            async with asyncio.timeout(5):
                while not self._stop.is_set():
                    msg = await ws.receive()
                    if msg.type is not aiohttp.WSMsgType.TEXT:
                        raise OverlayError("Live2D 渲染进程已断开")
                    data = json.loads(msg.data)
                    if data.get("id") != msg_id:
                        continue
                    if "error" in data:
                        raise OverlayError("Live2D 渲染命令失败：" + data["error"].get("message", method))
                    return data.get("result", {})
            return {}

        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(ws_url, max_msg_size=32 * 1024 * 1024,
                                          heartbeat=10) as ws:
                await command(ws, "Page.enable")
                await command(ws, "Emulation.setDeviceMetricsOverride",
                           {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
                await command(ws, "Emulation.setDefaultBackgroundColorOverride",
                           {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})
                await command(ws, "Page.navigate", {"url": self._url})
                deadline = time.monotonic() + _MAX_EDGE_MS / 1000
                blank_since = None
                next_frame = time.monotonic()
                try_raw = True
                while not self._stop.is_set():
                    started = time.monotonic()
                    if try_raw:
                        connected = await command(ws, "Runtime.evaluate", {
                            "expression": "window.connectLive2DFrameStream ? window.connectLive2DFrameStream("
                                          + json.dumps(self._bridge_url) + ") : null",
                            "returnByValue": True, "awaitPromise": True})
                        opened = connected.get("result", {}).get("value")
                        if opened is True:
                            while not self._stop.is_set() and not self.error:
                                await asyncio.sleep(0.1)
                            return
                        try_raw = opened is None and not connected.get("exceptionDetails")
                    view = self._render_settings() if self._render_settings else {}
                    result = await command(ws, "Runtime.evaluate", {
                        "expression": "window.captureLive2DFrame ? window.captureLive2DFrame("
                                      + json.dumps(view) + ") : (window.live2dOverlayState || {})",
                        "returnByValue": True,
                    })
                    if result.get("exceptionDetails"):
                        raise OverlayError("Live2D 画布读取失败，请检查模型与渲染库")
                    value = result.get("result", {}).get("value") or {}
                    if value.get("error"):
                        raise OverlayError(str(value["error"]))
                    png = value.get("png")
                    if png:
                        image = _decode_png(base64.b64decode(png))
                        if image is None:
                            raise OverlayError("Live2D 画布没有输出透明 PNG")
                        if self._accept_frame(image, started):
                            blank_since = None
                        else:
                            blank_since = blank_since or started
                            if started - blank_since > _BLANK_GRACE_S:
                                raise OverlayError("Live2D 画面为空白，请在皮套页调整取景或检查模型")
                    elif time.monotonic() > deadline:
                        raise OverlayError("Live2D 模型加载超时，请检查模型文件和渲染库")
                    next_frame += _FRAME_INTERVAL_S
                    now = time.monotonic()
                    if next_frame < now - _FRAME_INTERVAL_S:
                        next_frame = now
                    await asyncio.sleep(max(0.001, next_frame - now))


class OverlayCompositor:
    """把皮套帧按位置/大小叠到游戏画面上。"""

    def __init__(self, overlay: Live2DOverlay, settings) -> None:
        self.overlay = overlay
        self.settings = settings
        self._box = (0, 0, 0, 0)
        self._last_layer = None
        self._target_h = 0
        self._scaled = None

    def _resize(self, layer: np.ndarray, target_h: int) -> np.ndarray:
        if layer is self._last_layer and target_h == self._target_h:
            return self._scaled
        scale = target_h / layer.shape[0]
        target_w = max(1, int(round(layer.shape[1] * scale)))
        interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
        scaled = (layer if layer.shape[:2] == (target_h, target_w) else
                  cv2.resize(layer, (target_w, target_h), interpolation=interp))
        alpha = scaled[..., 3]
        x, y, w, h = cv2.boundingRect(alpha)
        self._box = (x, y, x + w, y + h)
        visible = scaled[y:y + h, x:x + w]
        a = visible[..., 3].astype(np.float32) * (1.0 / 255.0)
        self._visible = visible
        self._alpha = a
        self._inverse_alpha = 1.0 - a
        self._saved_alpha = np.empty_like(visible[..., 3])
        self._last_layer, self._target_h, self._scaled = layer, target_h, scaled
        return scaled

    def apply(self, frame: np.ndarray) -> None:
        settings = self.settings()
        if not settings:
            return
        layer = self.overlay.frame()
        if layer is None:
            return
        position, size, margin, *coords = settings
        height, width = frame.shape[:2]
        target_h = max(48, min(height * 2, int(round(height * float(size)))))
        layer = self._resize(layer, target_h)
        lh, lw = layer.shape[:2]
        pad = int(round(height * float(margin)))
        x0 = pad if "l" in position else width - lw - pad
        y0 = pad if "t" in position else height - lh - pad
        if coords and coords[0] is not None:
            x0 = int(round(width * coords[0] - lw / 2))
        if len(coords) > 1 and coords[1] is not None:
            y0 = int(round(height * coords[1] - lh / 2))
        bx0, by0, bx1, by1 = self._box
        cx0, cy0 = max(0, x0 + bx0), max(0, y0 + by0)
        cx1, cy1 = min(width, x0 + bx1), min(height, y0 + by1)
        if cx1 <= cx0 or cy1 <= cy0:
            return
        sy, sx = cy0 - y0 - by0, cx0 - x0 - bx0
        sh, sw = cy1 - cy0, cx1 - cx0
        region = np.s_[sy:sy + sh, sx:sx + sw]
        dst = frame[cy0:cy1, cx0:cx1]
        saved_alpha = self._saved_alpha[region]
        # OpenCV blends the interleaved BGRA pixels in place using SIMD. The
        # strided BGR NumPy expression needs large float buffers and runs much
        # slower. Keep output alpha unchanged, just like the original blend.
        np.copyto(saved_alpha, dst[..., 3])
        cv2.blendLinear(dst, self._visible[region], self._inverse_alpha[region],
                        self._alpha[region], dst=dst)
        np.copyto(dst[..., 3], saved_alpha)

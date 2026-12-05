# -*- coding: utf-8 -*-
"""千音单窗口每日定时开/停播 · 离线验证：可控 clock + AsyncMock Broadcast + config.save 记录器。
不 new 真实 App、不读真实 config.json、不联网、绝不真实公开开播。运行：".venv\\Scripts\\python.exe" tools\\verify_live_schedule.py"""
import asyncio, json, sys, tempfile, time, traceback, types
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

PROJECT = Path(__file__).resolve().parent.parent
LOG_PATH = Path(r"C:/gamedata/outputs/whaletalk_desktop_build/schedule_tests.log")
sys.path.insert(0, str(PROJECT))
import config

SAVED = []
config.save = lambda cfg: SAVED.append(json.loads(json.dumps(cfg)))
config.load = lambda: {}
from live_schedule import DailyBroadcastSchedule  # noqa: E402

TMP_EXE = Path(tempfile.mkdtemp(prefix="wt_livehime_")) / "livehime.exe"
TMP_EXE.write_bytes(b"")

_lines, _results = [], []
def emit(x=""):
    _lines.append(x); print(x, file=sys.stderr, flush=True)
def record(n, st, d=""):
    _results.append((n, st, d)); emit("[%s] %s" % (st, n) + (" :: " + d if d else ""))
def req(c, m):
    if not c:
        raise AssertionError(m)
def dt(iso):
    return datetime.fromisoformat(iso)

def src(h=1111, a=2222, dup=False, miss=False, ok=True, err=""):
    ws = [] if miss else [{"hwnd": h, "title": "DemoTower"}] + (
        [{"hwnd": h + 1, "title": "DemoTower"}] if dup else [])
    return {"ok": ok, "error": err, "windows": ws, "audio": [{"id": a, "name": "loop-x"}]}

def account_seq(*states):
    calls = {"i": 0}
    async def answer():
        index = min(calls["i"], len(states) - 1)
        calls["i"] += 1
        state = states[index]
        if isinstance(state, Exception):
            raise state
        return {"ok": True, "logged_in": True, "room_id": 42, "live_status": state}
    return answer

def account_flaky(*entries):
    """逐次返回完整 account 结果（dict，或 Exception=抛错）；用完保持最后一个。"""
    calls = {"i": 0}
    async def answer():
        index = min(calls["i"], len(entries) - 1)
        calls["i"] += 1
        entry = entries[index]
        if isinstance(entry, Exception):
            raise entry
        return dict(entry)
    return answer

def make(iso="2026-10-01 07:00", **st):
    SAVED.clear()
    sch = {"enabled": False, "start_time": "08:00", "stop_time": "18:00", "window_title": "DemoTower",
           "audio_name": "loop-x", "last_start": "", "last_stop": ""}
    sch.update(st)
    br = Mock(running=False)
    br.capture = types.SimpleNamespace(previewing=True, hwnd=1111, audio_device=2222, error="")
    br.selection = Mock(return_value=(1111, 2222))
    br.sources, br.preview = AsyncMock(return_value=src()), AsyncMock(return_value={"ok": True})
    br.stop_preview = AsyncMock(return_value={"ok": True})
    br.start, br.stop = AsyncMock(return_value={"ok": True, "room_id": 42}), AsyncMock(return_value={"ok": True})
    br.update_title = AsyncMock(return_value={"ok": True})
    br.start_source = AsyncMock(return_value={"ok": True})
    br.stop_source = AsyncMock(return_value={"ok": True})
    br.stop_external = AsyncMock(return_value={"ok": True, "stopped": True, "room_id": 42})
    br.account = AsyncMock(return_value={"ok": True, "logged_in": True, "room_id": 42, "live_status": 0})
    lh = Mock(ensure_running=AsyncMock(return_value={"ok": True, "launched": True,
                                                     "window": {"hwnd": 1, "title": "哔哩哔哩直播姬"}}),
              trigger=Mock(return_value={"ok": True, "method": "hotkey", "message": "已向直播姬发送开播快捷键"}),
              check=Mock(return_value={"ok": True, "path": str(TMP_EXE)}),
              cursor_ratio=Mock(return_value={"ok": True, "x": 0.5, "y": 0.9}))
    app = types.SimpleNamespace(broadcast=br, livehime=lh, pipe=Mock(say_job_id=Mock(return_value=1),
                                                      spoken_done=Mock(return_value=True)),
                                pushes=[], connect=AsyncMock(),
                                ensure_game_and_dt=AsyncMock(return_value={"ok": True}),
                                dt=Mock(running=True), stop_dt=AsyncMock(),
                                game=types.SimpleNamespace(sync=Mock()),
                                cfg={"bili_cookie": "FAKE-SESSDATA", "room_id": 0, "audio": {},
                                     "broadcast": {"title": "千音", "area_id": 591, "schedule": sch,
                                                   "livehime": {"path": "", "hotkey": "", "click_x": 0.0, "click_y": 0.0}}})
    app.push = lambda k, d: app.pushes.append((k, dict(d)))
    now = [dt(iso)]
    schedule = DailyBroadcastSchedule(app, clock=lambda: now[0])
    schedule.FAREWELL_TAIL = 0
    schedule.LIVE_STATUS_INTERVAL = 0.01
    schedule.LIVEHIME_STOP_INTERVAL = 0.01
    schedule.ACCOUNT_RETRY_SECONDS = 0  # 离线用例不真等重试间隔，只验证尝试次数与取消
    return schedule, app, now

async def drain(s):
    while s.jobs:
        await asyncio.gather(*list(s.jobs), return_exceptions=True); await asyncio.sleep(0)

async def fire(s, now, iso):
    now[0] = dt(iso); s.tick(); await drain(s)

async def s01_disabled():
    s, a, now = make()
    await fire(s, now, "2026-10-01 08:00")
    req(a.broadcast.start.await_count == 0 and not SAVED, "禁用状态 tick 竟产生动作/写入")
    st = s.status(); req(st["ok"] and not st["enabled"] and "next_start" not in st, "禁用 status 不应含 next_start")

async def s02_day_start_stop():
    s, a, now = make(enabled=True)
    await fire(s, now, "2026-10-01 08:00")
    b, arg = a.broadcast, a.broadcast.start.await_args.args[0]
    req(b.preview.await_args.args[0] == {"hwnd": 1111, "audio_device": 2222}, "未按保存源预览")
    req(arg["confirm"] is True and "title" not in arg and "area_id" not in arg, "start 参数: " + str(arg))
    req(a.cfg["room_id"] == 42 and s.settings["last_start"] == "2026-10-01" and s.last_result["ok"], "开播未落账")
    await asyncio.sleep(0.02); b.running = True
    await fire(s, now, "2026-10-01 18:00")
    req(b.stop.await_count == 1 and s.settings["last_stop"] == "2026-10-01" and s.active_action == "", "停播未落账")

async def s03_cross_midnight():
    s, a, now = make(enabled=True, start_time="23:00", stop_time="02:00")
    await fire(s, now, "2026-10-01 23:00"); a.broadcast.running = True
    await fire(s, now, "2026-10-02 02:00"); a.broadcast.running = False
    await fire(s, now, "2026-10-02 23:00")
    req(a.broadcast.start.await_count == 2 and a.broadcast.stop.await_count == 1
        and s.settings["last_start"] == "2026-10-02" and s.settings["last_stop"] == "2026-10-02",
        "23:00→02:00 跨午夜/次日重复: " + str(s.settings))

async def s04_minute_and_rollback():
    s, a, now = make(enabled=True)
    for iso in ("2026-10-01 08:00", "2026-10-01 08:00", "2026-10-01 07:30", "2026-10-01 08:00"):
        await fire(s, now, iso)
    req(a.broadcast.start.await_count == 1 and a.broadcast.preview.await_count == 1, "同 minute/回拨应 ledger 去重")

async def s05_restart_ledger():
    s, a, now = make(enabled=True, last_start="2026-10-01", last_stop="2026-10-01")
    await fire(s, now, "2026-10-01 08:00"); await fire(s, now, "2026-10-01 18:00")
    req(a.broadcast.start.await_count == 0 and a.broadcast.stop.await_count == 0 and not SAVED,
        "重启后 ledger 应阻止当日重复触发且零写盘")

async def s06_init_save_minute_and_missed():
    s, a, now = make("2026-10-01 08:00", enabled=True)
    s.tick(); await drain(s)
    req(a.broadcast.start.await_count == 0, "初始化落在当前 minute 竟立即开播")
    await fire(s, now, "2026-10-01 09:00")
    req(a.broadcast.start.await_count == 0, "错过的开播分钟竟被补触发")
    now[0] = dt("2026-10-01 18:00")
    await s.save({"enabled": False, "start_time": "08:00", "stop_time": "18:00"})
    s.settings["enabled"] = True  # 仅验证 save 重置 last_minute：同 minute 不得立即触发
    await fire(s, now, "2026-10-01 18:00")
    req(a.broadcast.stop.await_count == 0, "保存落在停播 minute 竟立即停播")

async def s07_skip_and_stop_noop():
    s, a, now = make(enabled=True)
    a.broadcast.running = True
    await fire(s, now, "2026-10-01 08:00")
    req(a.broadcast.preview.await_count == 0 and a.broadcast.start.await_count == 0
        and s.last_result["ok"] and "已在直播" in s.last_result["message"], "自有直播在播应跳过重复开播零平台写")
    s2, a2, now2 = make(enabled=True)
    await fire(s2, now2, "2026-10-01 18:00")
    req(a2.broadcast.stop.await_count == 0 and s2.last_result["ok"]
        and s2.settings["last_stop"] == "2026-10-01", "无直播到停播点不发平台停止请求")

async def s08_sources_bad():
    for name, kw in (("缺失", {"miss": True}), ("重名", {"dup": True})):
        s, a, now = make(enabled=True)
        a.broadcast.sources.return_value = src(**kw)
        await fire(s, now, "2026-10-01 08:00")
        req(a.broadcast.preview.await_count == 0 and a.broadcast.start.await_count == 0
            and s.last_result["ok"] is False, "源" + name + " 竟触达 preview/start")

async def s09_resolve_new_ids():
    s, a, now = make(enabled=True)
    a.broadcast.sources.return_value = src(h=3333, a=4444)
    await fire(s, now, "2026-10-01 08:00")
    arg = a.broadcast.start.await_args.args[0]
    req(a.broadcast.preview.await_args.args[0] == {"hwnd": 3333, "audio_device": 4444}
        and arg["hwnd"] == 3333 and arg["audio_device"] == 4444 and arg["confirm"] is True, "未按保存名称解析新源")

async def s10_fail_once():
    s, a, now = make(enabled=True)
    a.broadcast.preview.return_value = {"ok": False, "error": "灰屏无有效画面"}
    await fire(s, now, "2026-10-01 08:00")
    req(a.broadcast.preview.await_count == 1 and a.broadcast.start.await_count == 0
        and s.last_result["ok"] is False and "灰屏" in s.last_result["message"], "preview 失败应仅一次不重试")
    s2, a2, now2 = make(enabled=True)
    a2.broadcast.start.return_value = {"ok": False, "error": "登录过期"}
    await fire(s2, now2, "2026-10-01 08:00")
    req(a2.broadcast.start.await_count == 1 and s2.last_result["ok"] is False
        and a2.cfg["room_id"] == 0, "start 失败应仅一次且不写 room_id")
    s3, a3, now3 = make(enabled=True)
    a3.broadcast.sources.side_effect = RuntimeError("boom")
    await fire(s3, now3, "2026-10-01 08:00")
    req(s3.last_result["ok"] is False and a3.pushes[-1][1]["level"] == "warn", "执行异常应记 last_result 并 warn")

def payload(**kw):
    d = {"enabled": True, "authorized": True,
         "start_time": "08:00", "stop_time": "18:00"}
    d.update(kw)
    return d

async def s11_save_rejects():
    P, no_src = payload, lambda a: setattr(a.broadcast, "sources", AsyncMock(return_value=src(ok=False, err="读不到")))
    cases = [(P(start_time="24:00"), None, "HH:MM"), (P(stop_time="20:60"), None, "HH:MM"),
             (P(start_time="09:00", stop_time="09:00"), None, "不能相同"),
             ({"enabled": "yes", "start_time": "08:00", "stop_time": "18:00"}, None, "启用"),
             (P(authorized=False), None, "确认"), (P(), lambda a: a.cfg.update(bili_cookie=""), "登录"),
             (P(), lambda a: setattr(a.broadcast.capture, "previewing", False), "预览"),
             (P(), lambda a: setattr(a.broadcast.capture, "hwnd", 999), "预览"),
             (P(), lambda a: setattr(a.broadcast.capture, "error", "黑屏"), "预览"),
             (P(), no_src, "读不到"),
             (P(), lambda a: setattr(a.broadcast, "sources", AsyncMock(return_value=src(h=5555))), "已变化"),
             (P(), lambda a: setattr(a.broadcast, "sources", AsyncMock(return_value=src(dup=True))), "重名")]
    for data, prep, want in cases:
        s, a, _ = make(enabled=True)
        if prep:
            prep(a)
        n0, err = len(SAVED), None
        try:
            await s.save(data)
        except ValueError as e:
            err = str(e)
        req(err is not None and want in err and len(SAVED) == n0, "save 应拒绝[%s] got=%r" % (want, err))

async def s12_save_enabled_ok():
    s, a, now = make(enabled=True, last_start="2026-09-30")
    a.cfg["broadcast"]["title"] = "直播姬里设的标题"
    st = await s.save(payload())
    saved = SAVED[-1]["broadcast"]["schedule"]
    req(st["ok"] and saved["window_title"] == "DemoTower" and saved["audio_name"] == "loop-x"
        and "hwnd" not in saved and "audio_device" not in saved, "只应存名称不存句柄: " + str(saved))
    req(saved["last_start"] == "2026-09-30" and a.cfg["broadcast"]["title"] == "直播姬里设的标题",
        "ledger 保留/不得修改直播间标题")
    req("next_start" in st and st["local_time"] == "2026-10-01 07:00", "status: " + str(st))

async def s13_disable_keeps_live():
    s, a, now = make(enabled=True)
    a.broadcast.running = True
    await s.save({"enabled": False, "start_time": "08:00", "stop_time": "18:00"})
    req(a.broadcast.stop.await_count == 0 and a.broadcast.running and s.abort_start,
        "关闭定时不得立即停现有直播，只拦后续开播")

async def s14_stop_now_during_slow_preview():
    s, a, now = make(enabled=True)
    ev = asyncio.Event()
    async def slow(_sel):
        await ev.wait()
        return {"ok": True}
    a.broadcast.preview.side_effect = slow
    now[0] = dt("2026-10-01 08:00"); s.tick()
    for _ in range(6):
        await asyncio.sleep(0)
    req(s.active_action == "start" and s.execution_lock.locked(), "execute 应已持有 execution_lock")
    stopper = asyncio.create_task(s.stop_now())
    await asyncio.sleep(0); ev.set()
    await asyncio.gather(*list(s.jobs), stopper)
    req(a.broadcast.start.await_count == 0 and a.broadcast.stop_preview.await_count == 1
        and a.broadcast.stop.await_count == 1 and not s.execution_lock.locked(),
        "慢 preview 期间 stop_now：应取消 start 并串行执行停播")

async def s15_abort_after_start_ok():
    s, a, now = make(enabled=True)
    ev = asyncio.Event()
    async def racing(_data):
        await ev.wait()
        return {"ok": True, "room_id": 42}
    a.broadcast.start.side_effect = racing
    now[0] = dt("2026-10-01 08:00"); s.tick()
    for _ in range(6):
        await asyncio.sleep(0)
    stopper = asyncio.create_task(s.stop_now())
    await asyncio.sleep(0); ev.set()
    await asyncio.gather(*list(s.jobs), stopper); s.tick()
    req(a.broadcast.stop.await_count == 1 and not s.execution_lock.locked()  # stop 恰一次：由 stop_now 串行执行
        and a.cfg["room_id"] == 0 and a.broadcast.start.await_count == 1   # start 成功瞬间停播：不记 room、不再开播
        and "等待停止完成" in s.last_result["message"], "慢 start 期间 stop_now：成功即取消且不漏停播/不双重停")
    req(s.settings["last_start"] == "2026-10-01" and a.broadcast.start.await_count == 1,
        "开播 minute 手动停播后不得同 minute 再开播")

async def s16_close_cancels_pending():
    s, a, now = make(enabled=True)
    ev = asyncio.Event()
    async def slow(_sel):
        await ev.wait()
        return {"ok": True}
    a.broadcast.preview.side_effect = slow
    now[0] = dt("2026-10-01 08:00"); s.tick()
    for _ in range(6):
        await asyncio.sleep(0)
    closer = asyncio.create_task(s.close())
    await asyncio.sleep(0); ev.set(); await closer
    req(s.closing and s.abort_start and s.stop_requested and not s.jobs
        and a.broadcast.start.await_count == 0, "close 应等待 pending job 并取消后续公开动作")

async def s17_sleep_past_stop_cancels_start():
    s, a, now = make(enabled=True)
    ready, release = asyncio.Event(), asyncio.Event()
    async def slow(_selection):
        ready.set(); await release.wait(); return {"ok": True}
    a.broadcast.preview.side_effect = slow
    now[0] = dt("2026-10-01 08:00"); s.tick(); await ready.wait()
    now[0] = dt("2026-10-01 19:00"); release.set(); await drain(s)
    req(a.broadcast.start.await_count == 0 and a.broadcast.stop_preview.await_count == 1,
        "睡眠后已过停播时间，不得补开直播")

async def s18_begin_overrun_stops_once():
    s, a, now = make(enabled=True)
    ready, release = asyncio.Event(), asyncio.Event()
    async def slow(_data):
        ready.set(); await release.wait(); return {"ok": True, "room_id": 42}
    a.broadcast.start.side_effect = slow
    now[0] = dt("2026-10-01 08:00"); s.tick(); await ready.wait()
    now[0] = dt("2026-10-01 19:00"); release.set(); await drain(s)
    req(a.broadcast.stop.await_count == 1 and a.cfg["room_id"] == 0
        and s.settings["last_stop"] == "2026-10-01", "开播完成时已过停播点，必须停止且不宣称开播完成")
    await fire(s, now, "2026-10-01 18:00")
    req(a.broadcast.stop.await_count == 1, "取消开播已执行停播，不得回拨后重复停播")

async def s19_account_change_disables_plan():
    s, a, now = make(enabled=True)
    s.disable_for_account_change()
    await fire(s, now, "2026-10-01 08:00")
    req(not s.settings["enabled"] and a.broadcast.start.await_count == 0
        and "账号" in s.last_result["message"], "账号切换必须关闭计划，避免自动开播到另一账号")

async def phase_api():
    emit("== API. main.py schedule 路由 / /api/config 绕过拒绝（fake config，绝不真实开播）")
    config.LOG_DIR = tempfile.mkdtemp(prefix="wt_sched_logs_")
    try:
        import main as main_mod
    except Exception as exc:
        record("API.import main", "SKIP", repr(exc)); return
    from aiohttp.test_utils import TestClient, TestServer
    s, a, now = make(enabled=True)
    a.schedule = s  # 真实 App.__init__ 同款接线：路由经 app.schedule 访问
    client = TestClient(TestServer(main_mod.build_web(a)))
    hdr = {"X-BVB": "1"}
    await client.start_server()
    try:
        n0 = len(SAVED)
        r = await client.post("/api/config", json={"broadcast": {"schedule": {"start_time": "00:00"}}}, headers=hdr)
        req(r.status == 400 and not (await r.json())["ok"]
            and a.cfg["broadcast"]["schedule"]["start_time"] == "08:00" and len(SAVED) == n0,
            "旧 /api/config 携带 broadcast.schedule 必须 400 且不写入")
        req((await (await client.post("/api/config", json={"audio": {"v": 1}}, headers=hdr)).json())["ok"]
            and a.cfg["audio"]["v"] == 1, "普通 config patch 应仍可用")
        n0 = len(SAVED)
        r = await client.post("/api/broadcast/schedule", json=payload(start_time="08:00"), headers={})
        req(r.status == 403 and len(SAVED) == n0, "POST /broadcast/schedule 缺 X-BVB 应 403 零写入")
        g = await (await client.get("/api/broadcast/schedule")).json()
        req(g["ok"] and g["enabled"] and g["start_time"] == "08:00" and g["next_start"], "GET schedule 契约: " + str(g))
        lh = await (await client.get("/api/broadcast/livehime/check")).json()
        req(lh["ok"] and lh["path"] == str(TMP_EXE), "GET livehime/check: " + str(lh))
        a.livehime.cursor_ratio.return_value = {"ok": True, "x": 0.42, "y": 0.88}
        cal = await (await client.post("/api/broadcast/livehime/calibrate", json={"delay": 1}, headers=hdr)).json()
        req(cal["ok"] and a.cfg["broadcast"]["livehime"]["click_x"] == 0.42
            and a.cfg["broadcast"]["livehime"]["click_y"] == 0.88, "POST livehime/calibrate: " + str(cal))
        p = await (await client.post("/api/broadcast/schedule", json=payload(start_time="25:00"), headers=hdr)).json()
        req(not p["ok"] and "HH:MM" in p["error"], "POST schedule 非法时间应拒绝")
        st = await (await client.post("/api/broadcast/stop", headers=hdr)).json()
        req(st["ok"] and a.broadcast.stop.await_count == 1 and s.abort_start and s.stop_requested
            and s.settings["enabled"], "/broadcast/stop 必须走 schedule.stop_now")
    finally:
        await client.close()

async def s20_auto_start_game_and_dt():
    # 到点必须先把游戏/代打拉起来，再找采集源、预览、开播（顺序要看得见）
    s, a, now = make(enabled=True)
    seq = []
    async def note_game(): seq.append("game"); return {"ok": True}
    async def note_preview(_sel): seq.append("preview"); return {"ok": True}
    async def note_start(_data): seq.append("start"); return {"ok": True, "room_id": 42}
    a.ensure_game_and_dt.side_effect, a.broadcast.preview.side_effect = note_game, note_preview
    a.broadcast.start.side_effect = note_start
    await fire(s, now, "2026-10-01 08:00")
    req(seq == ["game", "preview", "start"] and s.last_result["ok"], "定时开播未按 游戏→预览→开播 走: " + str(seq))

    # 游戏起不来 → 一律不碰平台
    s2, a2, now2 = make(enabled=True)
    a2.ensure_game_and_dt.return_value = {"ok": False, "error": "定时开播未执行：游戏启动失败（找不到 Godot）"}
    await fire(s2, now2, "2026-10-01 08:00")
    req(a2.broadcast.preview.await_count == 0 and a2.broadcast.start.await_count == 0
        and s2.last_result["ok"] is False and "游戏启动失败" in s2.last_result["message"],
        "游戏起不来时仍尝试了预览/开播")

    # 刚启动的游戏窗口晚一点才出现：重试到出现为止，并且真的开了播
    s3, a3, now3 = make(enabled=True)
    s3.WINDOW_TRIES = 4
    a3.ensure_game_and_dt.return_value = {"ok": True, "launched": True}
    a3.broadcast.sources.side_effect = [src(miss=True), src(miss=True), src(), src()]
    await fire(s3, now3, "2026-10-01 08:00")
    req(a3.broadcast.sources.await_count == 3 and a3.broadcast.start.await_count == 1
        and s3.last_result["ok"], "刚启动的窗口没有重试等待: " + str(a3.broadcast.sources.await_count))

    # 重试到底仍找不到窗口 → 明确失败，不开播
    s4, a4, now4 = make(enabled=True)
    s4.WINDOW_TRIES = 2
    a4.ensure_game_and_dt.return_value = {"ok": True, "launched": True}
    a4.broadcast.sources.side_effect = lambda: src(miss=True)
    await fire(s4, now4, "2026-10-01 08:00")
    req(a4.broadcast.sources.await_count == 2 and a4.broadcast.start.await_count == 0
        and s4.last_result["ok"] is False and "窗口" in s4.last_result["message"], "窗口始终缺失应失败且不重试到开播")

    # 重试期间被取消：立刻收手，不继续等也不开播
    s5, a5, now5 = make(enabled=True)
    s5.WINDOW_TRIES = 8
    a5.ensure_game_and_dt.return_value = {"ok": True, "launched": True}
    a5.broadcast.sources.side_effect = lambda: src(miss=True)
    async def abort_soon():
        await asyncio.sleep(0.3); s5.abort_start = True
    t = asyncio.create_task(abort_soon())
    await fire(s5, now5, "2026-10-01 08:00"); await t
    req(a5.broadcast.start.await_count == 0 and a5.broadcast.sources.await_count <= 2
        and s5.last_result["ok"] and "取消" in s5.last_result["message"], "取消后仍在等窗口/开播")

    # 本来就在跑（没启动）→ 不该白等十秒
    s6, a6, now6 = make(enabled=True)
    a6.broadcast.sources.side_effect = lambda: src(miss=True)
    await fire(s6, now6, "2026-10-01 08:00")
    req(a6.broadcast.sources.await_count == 1, "游戏没启动却重试等了窗口")


async def s21_scheduled_start_arms_duration_and_farewell():
    s, a, now = make("2026-10-01 08:00", enabled=True)
    a.cfg["broadcast"]["auto_stop_minutes"] = 1
    s.TIMER_SECONDS_PER_MINUTE = 0.04
    result = await s.start_broadcast()
    req(result["ok"] and a.auto_stop_task is not None, "定时开播没有启用时长倒计时")
    a.broadcast.running = True
    await asyncio.wait_for(a.auto_stop_task, 1)
    req(a.broadcast.stop.await_count == 1 and a.pipe.say_job_id.call_count == 1
        and a.stop_dt.await_count == 1,
        "定时开播的时长倒计时必须先告别再停播，并同步暂停代打")


async def s22_livehime_start():
    s, a, now = make(enabled=True, mode="livehime")
    a.broadcast.account = AsyncMock(side_effect=account_seq(0, 1))
    await fire(s, now, "2026-10-01 08:00")
    await asyncio.sleep(0.02)
    req(a.broadcast.start_source.await_count == 1 and a.broadcast.preview.await_count == 0,
        "直播姬模式应先开源画面，且不重复 preview")
    req(a.livehime.ensure_running.await_count == 1 and a.livehime.trigger.call_count == 1
        and a.livehime.trigger.call_args.args[0] == "start", "没拉起或触发直播姬")
    req(a.broadcast.start.await_count == 0, "直播姬模式不应调用千音推流开播")
    req(a.cfg["room_id"] == 42 and s.last_result["ok"] and "直播姬已开播" in s.last_result["message"],
        "直播姬开播未落账: " + str(s.last_result))
    req(a.connect.await_count == 1, "开播后未连接弹幕")


async def s23_livehime_already_live():
    s, a, now = make(enabled=True, mode="livehime")
    a.broadcast.account = AsyncMock(side_effect=account_seq(1))
    await fire(s, now, "2026-10-01 08:00")
    await asyncio.sleep(0.02)
    # 已在播分支同样必须保证源画面（start_source 幂等，窗口开着就是复用）
    req(a.broadcast.start_source.await_count == 1, "已在播却没启动/复用源画面")
    req(a.livehime.ensure_running.await_count == 0 and a.livehime.trigger.call_count == 0,
        "已在播仍拉起/触发直播姬")
    req(a.cfg["room_id"] == 42 and s.last_result["ok"] and "跳过" in s.last_result["message"],
        "已在直播未跳过: " + str(s.last_result))


async def s24_livehime_trigger_fails():
    s, a, now = make(enabled=True, mode="livehime")
    a.broadcast.account = AsyncMock(side_effect=account_seq(0))
    a.livehime.trigger = Mock(return_value={"ok": False, "error": "直播姬快捷键未绑定"})
    await fire(s, now, "2026-10-01 08:00")
    req(a.broadcast.start_source.await_count == 1 and a.broadcast.start.await_count == 0
        and s.last_result["ok"] is False and "快捷键" in s.last_result["message"],
        "快捷键失败未按失败处理: " + str(s.last_result))


async def s25_livehime_not_confirmed():
    s, a, now = make(enabled=True, mode="livehime")
    s.LIVE_STATUS_TRIES = 2
    a.broadcast.account = AsyncMock(side_effect=account_seq(0))
    await fire(s, now, "2026-10-01 08:00")
    req(a.broadcast.start_source.await_count == 1 and a.livehime.trigger.call_count == 1
        and s.last_result["ok"] is False and "没有变成直播中" in s.last_result["message"]
        and a.cfg["room_id"] == 0, "未确认开播却落账: " + str(s.last_result))


async def s26_livehime_stop_uses_hotkey_and_api():
    s, a, now = make(enabled=True, mode="livehime")
    a.broadcast.account = AsyncMock(side_effect=account_seq(1, 0))
    result = await s.stop_now()
    req(a.livehime.trigger.call_count == 1 and a.livehime.trigger.call_args.args[0] == "stop",
        "停播未发送直播姬停止键")
    req(a.broadcast.stop_external.await_count == 1 and a.broadcast.stop_external.await_args.args[0] == 42,
        "停播未用 API 兜底结束直播间: " + str(a.broadcast.stop_external.await_args))
    req(result.get("ok") and a.broadcast.stop.await_count == 0, "直播姬停播不应走本工具停推流")


async def s27_livehime_save_sets_global_settings():
    s, a, now = make(enabled=True)
    a.cfg["broadcast"]["livehime"].update(click_x=0.42, click_y=0.88)
    st = await s.save(payload(mode="livehime", livehime={"path": str(TMP_EXE), "hotkey": "ctrl+alt+f9"}))
    livehime = a.cfg["broadcast"]["livehime"]
    req(livehime["path"] == str(TMP_EXE) and livehime["hotkey"] == "Ctrl+Alt+F9",
        "未保存直播姬设置: " + str(livehime))
    req(livehime["click_x"] == 0.42 and livehime["click_y"] == 0.88,
        "保存计划丢失了已校准的点击坐标: " + str(livehime))
    req(a.cfg["broadcast"]["schedule"]["mode"] == "livehime"
        and a.cfg["broadcast"]["schedule"]["external_room_id"] == 42
        and a.cfg["broadcast"]["schedule"]["window_title"] == "DemoTower",
        "直播姬计划未落账: " + str(a.cfg["broadcast"]["schedule"]))
    req(st["ok"] and st["livehime"]["hotkey"] == "Ctrl+Alt+F9", "status 未回显直播姬设置")


async def s28_livehime_save_rejects():
    cases = [
        ({"path": str(TMP_EXE), "hotkey": ""}, "快捷键"),
        ({"path": "C:/nope/livehime.exe", "hotkey": "F9"}, "不存在"),
        ({"path": str(TMP_EXE), "hotkey": "Ctrl+Alt"}, "快捷键"),
    ]
    for livehime, want in cases:
        s, a, _ = make(enabled=True)
        n0 = len(SAVED)
        error = None
        try:
            await s.save(payload(mode="livehime", livehime=livehime))
        except ValueError as exc:
            error = str(exc)
        req(error is not None and want in error and len(SAVED) == n0,
            "livehime save 应拒绝[%s] got=%r" % (want, error))


async def s29_livehime_cancel_during_ready():
    s, a, now = make(enabled=True, mode="livehime")
    a.broadcast.account = AsyncMock(side_effect=account_seq(0))
    ready, release = asyncio.Event(), asyncio.Event()
    async def slow_ready(_timeout):
        ready.set()
        await release.wait()
        return {"ok": True, "launched": True}
    a.livehime.ensure_running.side_effect = slow_ready
    now[0] = dt("2026-10-01 08:00"); s.tick(); await ready.wait()
    s.abort_start = True; release.set(); await drain(s)
    req(a.livehime.trigger.call_count == 0 and a.broadcast.start.await_count == 0,
        "取消后仍触发了直播姬开播")
    req(s.last_result["ok"] and "取消" in s.last_result["message"], "取消未记结果: " + str(s.last_result))


async def s30_livehime_daily_stop():
    s, a, now = make(enabled=True, mode="livehime")
    a.broadcast.account = AsyncMock(side_effect=account_seq(1, 0))
    await fire(s, now, "2026-10-01 18:00")
    req(a.livehime.trigger.call_count == 1 and a.livehime.trigger.call_args.args[0] == "stop"
        and a.broadcast.stop_external.await_count == 1 and s.settings["last_stop"] == "2026-10-01",
        "每日停播未按直播姬+API 执行: " + str(s.last_result))


async def s31_auto_stop_also_stops_autoplay():
    # 自动停播必须连代打一起收，否则下播后 AI 还在替观众打游戏
    s, a, now = make(enabled=True)
    a.broadcast.running = True
    await fire(s, now, "2026-10-01 18:00")
    req(a.stop_dt.await_count == 1 and a.broadcast.stop.await_count == 1,
        "本工具每日停播没有同步暂停代打")
    # 直播姬每日停播（本地没有推流，靠 B站状态判断在直播）
    s2, a2, now2 = make(enabled=True, mode="livehime")
    a2.broadcast.account = AsyncMock(side_effect=account_seq(1, 0))
    await fire(s2, now2, "2026-10-01 18:00")
    req(a2.stop_dt.await_count == 1 and a2.broadcast.stop_external.await_count == 1,
        "直播姬每日停播没有同步暂停代打")
    # 直播间本来就没开播：停播无事发生，不该动代打
    s3, a3, now3 = make(enabled=True, mode="stop_only", external_room_id=42)
    await fire(s3, now3, "2026-10-01 18:00")
    req(a3.stop_dt.await_count == 0, "没在直播却暂停了代打")


async def s32_stop_catch_up_after_missed_minute():
    s, a, now = make(enabled=True, mode="stop_only", external_room_id=42)
    a.broadcast.account = AsyncMock(return_value={"ok": True, "logged_in": True, "room_id": 42, "live_status": 1})
    await fire(s, now, "2026-10-01 18:10")
    req(a.broadcast.stop_external.await_count == 1 and s.settings["last_stop"] == "2026-10-01",
        "错过 18:00 整分钟后 10 分钟应补停")
    req(any("补停" in str(m) for _, m in a.pushes), "补停应写日志: " + str(a.pushes[-3:]))
    await fire(s, now, "2026-10-01 18:11")
    req(a.broadcast.stop_external.await_count == 1, "同一天补停不得重复")
    s2, a2, now2 = make(enabled=True, mode="stop_only", external_room_id=42)
    a2.broadcast.account = AsyncMock(return_value={"ok": True, "logged_in": True, "room_id": 42, "live_status": 1})
    await fire(s2, now2, "2026-10-01 18:40")
    req(a2.broadcast.stop_external.await_count == 0, "超过 30 分钟不再补停，避免大半夜误触发")


async def s33_livehime_account_transient_recovers():
    # B 站瞬断：源画面已起，account 只重试读取，恢复后照常开播且快捷键仅发一次
    s, a, now = make(enabled=True, mode="livehime")
    s.ACCOUNT_TRIES = 5
    err = {"ok": False, "logged_in": False, "room_id": 0, "error": "B站请求失败，请稍后重试"}
    a.broadcast.account = AsyncMock(side_effect=account_flaky(
        err, err,
        {"ok": True, "logged_in": True, "room_id": 42, "live_status": 0},
        {"ok": True, "logged_in": True, "room_id": 42, "live_status": 1}))
    await fire(s, now, "2026-10-01 08:00")
    req(a.broadcast.start_source.await_count == 1, "重试前未先保证源画面")
    req(a.broadcast.account.await_count == 4, "瞬断恢复应读 2 次失败+1 次成功+1 次确认开播: "
        + str(a.broadcast.account.await_count))
    req(a.livehime.trigger.call_count == 1, "开播快捷键必须只发一次: " + str(a.livehime.trigger.call_count))
    req(s.last_result["ok"] and "直播姬已开播" in s.last_result["message"], "瞬断恢复后未开播: " + str(s.last_result))
    req(sum(1 for k, d in a.pushes if k == "log" and "不会重发开播快捷键" in d.get("msg", "")) == 2,
        "每次失败重试应写日志（含次数与不重发说明）: " + str(a.pushes))


async def s34_livehime_account_persistent_failure():
    # 持续失败：恰好尝试 ACCOUNT_TRIES 次后明确失败，不发快捷键，日志写明次数
    s, a, now = make(enabled=True, mode="livehime")
    s.ACCOUNT_TRIES = 3
    a.broadcast.account = AsyncMock(return_value={"ok": False, "logged_in": False, "room_id": 0,
                                                  "error": "B站请求失败，请稍后重试"})
    await fire(s, now, "2026-10-01 08:00")
    req(a.broadcast.account.await_count == 3, "持续失败应重试恰好 ACCOUNT_TRIES 次: "
        + str(a.broadcast.account.await_count))
    req(a.broadcast.start_source.await_count == 1, "account 失败前源画面必须已启动")
    req(a.livehime.trigger.call_count == 0 and a.livehime.ensure_running.await_count == 0,
        "主播状态没读到却拉起/触发了直播姬")
    req(s.last_result["ok"] is False and "3 次" in s.last_result["message"]
        and "B站请求失败" in s.last_result["message"], "最终失败应写明重试次数: " + str(s.last_result))


async def s35_livehime_logged_out_no_retry():
    # ok=True 但 logged_in=False：重试无意义，马上报重新登录
    s, a, now = make(enabled=True, mode="livehime")
    s.ACCOUNT_TRIES = 5
    a.broadcast.account = AsyncMock(return_value={"ok": True, "logged_in": False, "room_id": 0})
    await fire(s, now, "2026-10-01 08:00")
    req(a.broadcast.account.await_count == 1, "登录失效不该重试读取: " + str(a.broadcast.account.await_count))
    req(a.broadcast.start_source.await_count == 1, "登录失效前源画面仍必须先启动")
    req(a.livehime.trigger.call_count == 0 and a.livehime.ensure_running.await_count == 0,
        "登录失效仍触发了开播")
    req(s.last_result["ok"] is False and "登录" in s.last_result["message"], "登录失效未明确报错: " + str(s.last_result))


async def s36_livehime_retry_respects_cancel():
    cases = [("stop_requested", lambda s, now: setattr(s, "stop_requested", True)),
             ("disabled", lambda s, now: s.settings.update(enabled=False)),
             ("past_stop", lambda s, now: now.__setitem__(0, dt("2026-10-01 18:30")))]
    for name, cancel in cases:
        s, a, now = make(enabled=True, mode="livehime")
        s.ACCOUNT_TRIES = 5
        s.ACCOUNT_RETRY_SECONDS = 30
        s.ACCOUNT_RETRY_POLL_SECONDS = 0.01
        a.broadcast.account = AsyncMock(return_value={"ok": False, "logged_in": False, "room_id": 0,
                                                      "error": "B站请求失败，请稍后重试"})
        now[0] = dt("2026-10-01 08:00"); s.tick()
        for _ in range(8):
            await asyncio.sleep(0)
        req(a.broadcast.account.await_count >= 1, name + "：重试读取应已开始")
        req(a.broadcast.start_source.await_count == 1, name + "：源画面应先于 account 启动")
        cancel(s, now)
        await asyncio.wait_for(drain(s), 5)
        req(a.livehime.trigger.call_count == 0, name + "：取消后仍发送开播快捷键")
        req(a.broadcast.account.await_count <= 2, name + "：取消后仍继续重试读取: " + str(a.broadcast.account))
        req(s.last_result["ok"] and "取消" in s.last_result["message"], name + "：取消未记结果: " + str(s.last_result))

    for live_status in (0, 1):
        s, a, now = make(enabled=True, mode="livehime")
        async def cancel_while_reading():
            s.stop_requested = True
            return {"ok": True, "logged_in": True, "room_id": 42, "live_status": live_status}
        a.broadcast.account.side_effect = cancel_while_reading
        await fire(s, now, "2026-10-01 08:00")
        req(s.last_result["ok"] and "取消" in s.last_result["message"], "读取成功时仍需检查取消")
        req(a.livehime.ensure_running.await_count == 0 and a.livehime.trigger.call_count == 0,
            "账号请求期间取消后仍启动了直播姬")
        req(a.cfg["room_id"] == 0, "账号请求期间取消后仍接管直播间")


async def s37_livehime_source_failure_zero_platform_calls():
    # 源画面起不来 → 立即失败，一个 B站请求都不发，更不碰直播姬
    s, a, now = make(enabled=True, mode="livehime")
    a.broadcast.start_source.return_value = {"ok": False, "error": "源画面窗口启动失败：进程退出"}
    await fire(s, now, "2026-10-01 08:00")
    req(a.broadcast.account.await_count == 0, "源画面失败后仍请求了 B站账号")
    req(a.livehime.trigger.call_count == 0 and a.livehime.ensure_running.await_count == 0,
        "源画面失败仍触发了直播姬")
    req(s.last_result["ok"] is False and "源画面" in s.last_result["message"], "源画面失败未如实报错: " + str(s.last_result))


async def s38_failed_start_pauses_only_autoplay_launched_this_run():
    # 本次执行拉起的托管：开播失败必须暂停，免得整晚空说
    s, a, now = make(enabled=True, mode="livehime")
    a.dt = None
    async def launch_dt():
        a.dt = Mock(running=True)
        return {"ok": True}
    a.ensure_game_and_dt.side_effect = launch_dt
    s.ACCOUNT_TRIES = 2
    a.broadcast.account = AsyncMock(return_value={"ok": False, "logged_in": False, "room_id": 0,
                                                  "error": "B站请求失败，请稍后重试"})
    await fire(s, now, "2026-10-01 08:00")
    req(s.last_result["ok"] is False and a.stop_dt.await_count == 1, "本次拉起的托管失败后未暂停")
    req(a.broadcast.start_source.await_count == 1 and a.broadcast.stop_source.await_count == 0,
        "失败收尾不得销毁已启动的源画面")
    req(a.broadcast.stop.await_count == 0 and a.broadcast.stop_external.await_count == 0,
        "开播失败收尾不得顺带停直播")
    req(any("暂停" in str(m) for k, m in a.pushes), "暂停托管应写日志: " + str(a.pushes[-3:]))

    # 执行前已有的手动托管：保留，不受这次失败影响
    s2, a2, now2 = make(enabled=True, mode="livehime")
    a2.broadcast.account = AsyncMock(return_value={"ok": False, "logged_in": False, "room_id": 0,
                                                   "error": "B站请求失败，请稍后重试"})
    await fire(s2, now2, "2026-10-01 08:00")
    req(s2.last_result["ok"] is False and a2.stop_dt.await_count == 0, "执行前的手动托管被失败收尾暂停了")

    # 开播成功：绝不动托管
    s3, a3, now3 = make(enabled=True, mode="livehime")
    a3.dt = None
    async def launch_dt3():
        a3.dt = Mock(running=True)
        return {"ok": True}
    a3.ensure_game_and_dt.side_effect = launch_dt3
    a3.broadcast.account = AsyncMock(side_effect=account_seq(0, 1))
    await fire(s3, now3, "2026-10-01 08:00")
    req(s3.last_result["ok"] and a3.stop_dt.await_count == 0, "开播成功却暂停了托管")

    # 执行异常（游戏启动抛错但托管已拉起）同样要收尾
    s4, a4, now4 = make(enabled=True, mode="livehime")
    a4.dt = None
    async def boom():
        a4.dt = Mock(running=True)
        raise RuntimeError("boom")
    a4.ensure_game_and_dt.side_effect = boom
    await fire(s4, now4, "2026-10-01 08:00")
    req(s4.last_result["ok"] is False and a4.stop_dt.await_count == 1, "执行异常未收尾托管")


SUITES = [s01_disabled, s02_day_start_stop, s03_cross_midnight, s04_minute_and_rollback, s05_restart_ledger,
          s06_init_save_minute_and_missed, s07_skip_and_stop_noop, s08_sources_bad, s09_resolve_new_ids,
          s10_fail_once, s11_save_rejects, s12_save_enabled_ok, s13_disable_keeps_live,
          s14_stop_now_during_slow_preview, s15_abort_after_start_ok, s16_close_cancels_pending,
          s17_sleep_past_stop_cancels_start, s18_begin_overrun_stops_once, s19_account_change_disables_plan,
          s20_auto_start_game_and_dt, s21_scheduled_start_arms_duration_and_farewell,
          s22_livehime_start, s23_livehime_already_live, s24_livehime_trigger_fails,
          s25_livehime_not_confirmed, s26_livehime_stop_uses_hotkey_and_api,
          s27_livehime_save_sets_global_settings, s28_livehime_save_rejects,
          s29_livehime_cancel_during_ready, s30_livehime_daily_stop, s31_auto_stop_also_stops_autoplay,
          s32_stop_catch_up_after_missed_minute, s33_livehime_account_transient_recovers,
          s34_livehime_account_persistent_failure, s35_livehime_logged_out_no_retry,
          s36_livehime_retry_respects_cancel, s37_livehime_source_failure_zero_platform_calls,
          s38_failed_start_pauses_only_autoplay_launched_this_run]

async def amain():
    t0 = time.time()
    emit("== S. live_schedule.DailyBroadcastSchedule 行为（可控 clock + AsyncMock Broadcast）")
    for fn in SUITES:
        try:
            await asyncio.wait_for(fn(), timeout=15); record(fn.__name__, "PASS")
        except Exception as exc:
            record(fn.__name__, "FAIL", "%s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc(limit=3)))
    try:
        await asyncio.wait_for(phase_api(), timeout=30)
        record("API.路由 6 项（config绕过400/patch可用/缺标头403/GET/非法400/stop_now）", "PASS")
    except Exception as exc:
        record("API.路由", "FAIL" if isinstance(exc, AssertionError) else "SKIP",
               "%s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc(limit=3)))
    p = sum(1 for _, st, _ in _results if st == "PASS")
    f = [n for n, st, _ in _results if st == "FAIL"]
    k = [n for n, st, _ in _results if st == "SKIP"]
    emit(); emit("合计 %d 项：通过 %d，失败 %d，SKIP %d，用时 %.1fs" % (len(_results), p, len(f), len(k), time.time() - t0))
    for n in f:
        emit("  FAIL -> " + n)
    for n in k:
        emit("  SKIP -> " + n)
    return 1 if f or k else 0

def run():
    code = asyncio.run(amain())
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.with_name("schedule_unit_live_schedule.log").write_text("\n".join(_lines) + "\n", encoding="utf-8")
    print("unit log written", file=sys.stderr)
    return code

if __name__ == "__main__":
    sys.exit(run())

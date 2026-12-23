import asyncio
import collections
import itertools
import logging
import random
import re
import time

import numpy as np

import config
from concert import GIFT_SONGS, LARGE_GIFT
from brain import fill
from live_context import rice_question
from interaction import AudienceInteraction
from supporters import GiftSupporters
from tts import ENV_FPS, envelope
from tts import decode_audio_file

log = logging.getLogger("pipe")

TYPE_NAMES = {"enter": "进房", "follow": "关注", "danmaku": "弹幕", "gift": "礼物", "guard": "上舰",
              "superchat": "醒目留言", "like": "点赞", "manual": "手动", "farewell": "下播告别",
              "narration": "游戏解说", "reaction": "游戏反应", "interaction": "主动互动"}
PRIORITY = {"farewell": -1, "manual": 0, "superchat": 0, "guard": 0, "gift": 1, "danmaku": 2, "follow": 2,
            "enter": 3, "reaction": 3, "like": 4, "interaction": 4, "narration": 5}
MERGE_BY_TYPE = ("enter", "follow", "like")
# 游戏解说描述的只是生成那一刻的画面；排队等欢迎超过这个时间就换说当前局势。
NARRATION_FRESH_AFTER = 5.0
# 游戏解说和临场反应会随画面过时；观众消息与手动播报来了就给它们让路。
GAME_TYPES = ("narration", "reaction")
CHAT_TYPES = ("manual", "farewell", "superchat", "guard", "gift", "danmaku", "follow", "enter", "like")
# 正常中文语速约 5 字/秒；TTS 偶发复读时按文本长度给约 2 倍余量的上限，超了就掐断。
SPEECH_SECONDS_PER_CHAR = 0.35
SPEECH_CAP_EXTRA = 4.0
# 流式引擎每说一句约泄漏 3~6MB 私有提交（实测 18 小时 4355 句把 63GB 的提交限额顶穿，
# 连带 dwm 和直播姬一起崩）。固定每 8 小时重启一次；泄漏比预期快时由内存上限兜底。
ENGINE_MAX_AGE_SECONDS = 8 * 3600
ENGINE_COMMIT_LIMIT_MIB = 14 * 1024
ENGINE_WATCH_SECONDS = 60
ENGINE_NOTICE_TIMEOUT_S = 15
_seq = itertools.count(1)


def speech_cap(text):
    return max(8.0, len(text or "") * SPEECH_SECONDS_PER_CHAR + SPEECH_CAP_EXTRA)


def _split(s):
    return [x.strip() for x in re.split(r"[\n,，;；]", s or "") if x.strip()]


def badge(ev):
    """直播间消息卡片上的身份信息：粉丝牌、舰队、房管。"""
    medal = None
    if ev.get("medal_name"):
        medal = {"name": str(ev["medal_name"])[:12], "level": int(ev.get("medal_level") or 0),
                 "color": int(ev.get("medal_color") or 0)}
    guard = int(ev.get("guard_level") or 0)
    if ev.get("type") == "guard":
        guard = int(ev.get("level") or guard)
    return {"medal": medal, "guard": guard, "admin": bool(ev.get("admin")),
            "price": ev.get("price") if ev.get("type") == "superchat" else None,
            "sender": ev.get("name")}


def describe(ev):
    t = ev["type"]
    n = ev.get("name", "")
    if t == "danmaku":
        return f"{n}：{ev.get('text', '')}"
    if t in ("manual", "farewell", "narration", "reaction", "interaction"):
        return ev.get("text", "")
    if t == "gift":
        v = f"（{ev['value']}元）" if ev.get("value") else "（免费）"
        return f"{n} 送出 {ev.get('gift')} ×{ev.get('num')}{v}"
    if t == "guard":
        return f"{n} 开通 {ev.get('guard')} ×{ev.get('num')}个月"
    if t == "superchat":
        return f"{n} 醒目留言 ¥{ev.get('price')}：{ev.get('text', '')}"
    return f"{n} {TYPE_NAMES.get(t, t)}"


class Pipeline:
    def __init__(self, app, *, supporters=None):
        self.app = app
        self.supporters = supporters if supporters is not None else GiftSupporters()
        self.jobs = []
        self.has_job = asyncio.Event()
        self.synth_q = asyncio.Queue(maxsize=1)
        self.play_q = asyncio.Queue(maxsize=1)
        self.tts_ready = asyncio.Event()
        self.tts_ready.set()
        self.paused = False
        self.last_seen = {}
        self.merging = {}
        self._enter_times = collections.deque()
        self.current = None
        self._generating = None
        self._recovering = False
        self._spoken_ids = set()
        self.pending_replies = set()
        self._interaction_task = None
        self._next_concert_reply = 0
        self.interaction = AudienceInteraction(self)
        self.tasks = []

    @property
    def cfg(self):
        return self.app.cfg

    def start(self):
        self.tasks = [asyncio.create_task(c()) for c in (self._ticker, self._gen_worker, self._synth_worker,
                                                         self._play_worker, self._watch_stream_engine)]

    # ---------- 事件入口 ----------
    def _concert(self):
        room = getattr(self.app, "concert", None)
        return room if room and self.app._is_concert() else None

    def _display_name(self, name):
        f = self.cfg["filter"]
        name = (name or "").strip()
        if f.get("rename_default", True) and (not name or "*" in name or re.fullmatch(r"bili_\d+", name)):
            name = "新朋友"
        return name[: int(f.get("name_max_len", 12))]

    def _crowd_now(self):
        """短时间内进房人数达到阈值：这段热闹期只报“新朋友”，不再挨个念名字。"""
        ec = self.cfg["events"].get("enter", {})
        count = int(ec.get("crowd_count", 0) or 0)
        window = float(ec.get("crowd_window", 0) or 0)
        if count <= 0 or window <= 0:
            return False
        now = time.monotonic()
        while self._enter_times and now - self._enter_times[0] > window:
            self._enter_times.popleft()
        return len(self._enter_times) >= count

    def _reject(self, ev):
        """返回拒绝原因，None 表示通过。"""
        t = ev["type"]
        ec = self.cfg["events"].get(t)
        fixed = ev.get("fixed_rule") is not None
        if not ec or not (ec.get("enabled") or fixed):
            return "该类型未启用"
        f = self.cfg["filter"]
        ignore = _split(f.get("ignore_users"))
        if ev.get("raw_name") in ignore or str(ev.get("uid")) in ignore:
            return "忽略名单"
        if f.get("ignore_owner") and ev.get("uid") and ev.get("uid") == self.app.bili.owner_uid and not ev.get("test"):
            return "主播本人"
        text = ev.get("text", "")
        if any(w in text or w in ev.get("raw_name", "") for w in _split(f.get("blocklist"))):
            return "屏蔽词"
        if t == "danmaku" and not fixed:
            if ec.get("ignore_emoticon") and ev.get("emoticon"):
                return "表情弹幕"
            trig = _split(ec.get("trigger_words"))
            if trig and not any(w in text for w in trig):
                return "未含触发词"
            if not ev.get("test") and random.random() * 100 >= float(ec.get("probability", 100)):
                return "按概率跳过"
        if t == "gift":
            if not ev.get("paid") and not ec.get("thank_free", True):
                return "免费礼物"
        cd = float(ec.get("cooldown_user", 0) or 0)
        if t == "guard":
            cd = 30
        if cd > 0 and not ev.get("test") and not ev.get("_birthday"):
            key = (t, ev.get("uid") or ev.get("raw_name"), ev.get("level"))
            now = time.time()
            if now - self.last_seen.get(key, 0) < cd:
                return "冷却中"
            self.last_seen[key] = now
        return None

    def match_fixed(self, text):
        text = (text or "").strip()
        for rule in self.cfg.get("fixed_replies", []):
            if not rule.get("enabled", True) or not rule.get("keywords", "").strip() or not rule.get("reply", "").strip():
                continue
            mode = rule.get("match", "contains")
            if mode == "regex":
                try:
                    hit = re.search(rule["keywords"], text) is not None
                except re.error:
                    hit = False
            elif mode == "exact":
                hit = text in _split(rule["keywords"])
            else:
                hit = any(k in text for k in _split(rule["keywords"]))
            if hit:
                return rule
        return None

    def detect_emotion(self, text):
        l2d = self.cfg.get("live2d", {})
        if not l2d.get("enabled"):
            return ""
        for emo in l2d.get("emotions", []):
            if any(k in text for k in _split(emo.get("keywords"))):
                return emo.get("name", "")
        return ""

    def on_event(self, ev):
        if ev["type"] == "wishlist":
            self.app.wishlist.on_event(ev)
            return
        ev["raw_name"] = ev.get("name", "")
        ev["name"] = self._display_name(ev.get("name"))
        room = ev.get("room_id") or getattr(self.app.bili, "room_id", None) or self.cfg.get("room_id")
        concert = self._concert()
        if ev["type"] == "gift":
            # 记录送礼事实与是否开口感谢无关，暂停或关闭感谢时也能记住。
            self.supporters.record(room, ev)
            if not concert:
                self.app.songs.on_gift(ev)
        if ev["type"] == "enter":
            ev["_gift_supporter"] = bool(
                not ev.get("test") and self.cfg["events"]["enter"].get("supporter_welcome", True)
                and self.supporters.contains(room, ev.get("uid")))
        if not concert and ev["type"] == "danmaku" and self.app.songs.on_danmaku(ev):
            log.info("弹幕 %s：%s -> 点歌指令", ev.get("name"), ev.get("text", ""))
            self.app.push("event", {"type": "danmaku", "tname": "点歌", "desc": describe(ev), "skip": None,
                                    "test": bool(ev.get("test")), **badge(ev)})
            return
        if ev["type"] == "danmaku":
            rule = self.match_fixed(ev.get("text"))
            if rule:
                ev["fixed_rule"] = dict(rule)
        reason = "已暂停" if self.paused else self._reject(ev)
        if not reason and concert and concert.playing and not concert.interacting and ev["type"] == "danmaku":
            now = time.monotonic()
            if now < self._next_concert_reply and not ev.get("test"):
                reason = "歌房回复间隔"
            else:
                self._next_concert_reply = now + 15
                ev["expires_at"] = now + 30
        if ev["type"] == "danmaku":
            log.info("弹幕 %s：%s -> %s", ev.get("name"), ev.get("text", ""), reason or "进入回复队列")
        self.app.push("event", {"type": ev["type"], "tname": TYPE_NAMES.get(ev["type"], ev["type"]),
                                "desc": describe(ev) + ("（命中固定回复）" if ev.get("fixed_rule") else ""),
                                "skip": reason, "test": bool(ev.get("test")), **badge(ev)})
        if reason:
            return
        self.interaction.on_event(ev)
        t = ev["type"]
        ec = self.cfg["events"][t]
        win = float(ec.get("merge_window", 0) or 0)
        now = time.time()
        if concert and t == "gift":
            # Small combos can cross the threshold together. Never delay a large gift.
            key = ("gift", ev.get("uid") or ev["raw_name"], ev.get("gift"))
            pending = self.merging.get(key)
            if ev.get("value",0) + (pending["ev"].get("value",0) if pending else 0) >= LARGE_GIFT:
                if pending:
                    merged = self.merging.pop(key)["ev"]
                    ev["num"] = ev.get("num",1) + merged.get("num",1)
                    ev["value"] = round(ev.get("value",0) + merged.get("value",0),2)
                win = 0
        if t == "enter":
            if not ev.get("test"):
                self._enter_times.append(time.monotonic())
            ev["_crowd"] = self._crowd_now()
        if t in MERGE_BY_TYPE and win > 0:
            # 送礼观众按 UID 单独合并，避免把同批普通观众也说成送过礼物。
            key = (t, ev["uid"]) if t == "enter" and ev.get("_gift_supporter") else t
            m = self.merging.get(key)
            if m:
                if ev.get("_gift_supporter"):
                    m["names"] = [ev["name"]]
                elif ev["name"] not in m["names"]:
                    m["names"].append(ev["name"])
                if t == "enter" and not ev.get("_gift_supporter"):
                    # 进房高峰会持续几秒：新朋友加入时把合并截止时间往后推，
                    # 最多比第一位晚一个窗口，避免一波人拆成好几次欢迎。
                    m["deadline"] = min(now + win, m["first"] + win * 2)
            else:
                self.merging[key] = {"ev": dict(ev), "names": [ev["name"]], "deadline": now + win, "first": now}
            return
        if t == "gift" and win > 0:
            key = ("gift", ev.get("uid") or ev["raw_name"], ev.get("gift"))
            m = self.merging.get(key)
            if m:
                m["ev"]["num"] += ev.get("num", 0)
                m["ev"]["value"] = round(m["ev"].get("value", 0) + ev.get("value", 0), 2)
                m["deadline"] = min(now + win, m["first"] + win * 3)
            else:
                self.merging[key] = {"ev": dict(ev), "deadline": now + win, "first": now}
            return
        self._enqueue(ev)

    def _flush_merge(self, key, m):
        ev = m["ev"]
        if "names" in m:
            names = m["names"]
            k = int(self.cfg["events"][ev["type"]].get("max_names", 3))
            shown = names[:k]
            ev["name"] = "、".join(shown[:-1]) + ("和" if len(shown) > 1 else "") + shown[-1]
            if len(names) > k:
                ev["name"] += f"等{len(names)}位朋友"
            if ev["type"] == "enter":
                crowd_count = int(self.cfg["events"]["enter"].get("crowd_count", 0) or 0)
                ev["_crowd"] = (not ev.get("_gift_supporter") and (
                    bool(ev.get("_crowd")) or self._crowd_now()
                    or (crowd_count > 0 and len(names) >= crowd_count)))
        if ev["type"] == "gift":
            minv = float(self.cfg["events"]["gift"].get("min_value", 0) or 0)
            if ev.get("paid") and ev.get("value", 0) < minv:
                self.app.push("log", {"level": "info", "msg": f"礼物价值 {ev['value']} 元低于设定的 {minv} 元，不感谢"})
                return
        self._enqueue(ev)

    async def _ticker(self):
        while True:
            await asyncio.sleep(0.2)
            now = time.time()
            for key, m in list(self.merging.items()):
                if now >= m["deadline"]:
                    del self.merging[key]
                    self._flush_merge(key, m)
            self.interaction.tick()

    def _drop_pending(self, types):
        """取消还没开始播的指定任务；正在播的那句不动，让它自然说完。"""
        for job in [j for j in self.jobs if j["type"] in types]:
            self.jobs.remove(job)
            self._mark_done(job["id"])
        if self._generating is not None and self._generating["type"] in types:
            # 模型还在生成的这句也别播了；生成完发现 id 已作废会自己丢掉。
            self._mark_done(self._generating["id"])
        for queue in (self.synth_q, self.play_q):
            kept = []
            while True:
                try:
                    item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if item.get("type") in types:
                    self._mark_done(item["id"])
                else:
                    kept.append(item)
            for item in kept:
                queue.put_nowait(item)
        if not self.jobs:
            self.has_job.clear()

    def _enqueue(self, ev, text=None):
        concert = self._concert()
        if concert and ev["type"] in ("gift", "guard"):
            name = ev.get("name") or "新朋友"
            if ev["type"] == "guard":
                text = f"欢迎{name}上船！谢谢你开通{ev.get('guard') or '舰长'}，接下来的歌唱给你听！"
            elif ev.get("value",0) >= LARGE_GIFT:
                text = f"谢谢{name}送来的{ev.get('num',1)}个{ev.get('gift') or '礼物'}！收到你的心意啦！"
            elif concert.playing and not concert.interacting:
                return None
            if text:
                ev.update(_priority=0, emotion="感谢")
        if concert and concert.interacting and (ev["type"] == "danmaku" or
                (ev["type"] == "gift" and ev.get("value",0) < LARGE_GIFT)):
            # Don't let a backlog of casual replies interrupt the next song.
            ev["intermission_only"] = True
        if ev["type"] == "gift":
            banner = getattr(self.app, "gift_banner", None)
            if banner is not None:
                banner.trigger(ev)
        if ev["type"] == "narration":
            # 解说跟着画面走：新的一句已经在排队时，旧的绝不能再从合成/播放队列里补播。
            self._drop_pending(("narration",))
        elif ev["type"] in CHAT_TYPES:
            # 观众消息、点歌播报和手动通知优先：还没开口的游戏解说/反应直接作废，
            # 否则回复会排在几句过时的游戏台词后面。
            self._drop_pending(GAME_TYPES)
        job = {"id": next(_seq), "type": ev["type"], "ev": ev, "text": text, "ts": time.time(),
               "prio": ev.get("_priority", PRIORITY.get(ev["type"], 3))}
        self.jobs.append(job)
        if ev["type"] not in ("narration", "reaction", "interaction"):
            self.pending_replies.add(job["id"])
            if (self._interaction_task is not None and not self._interaction_task.done()
                    and not self._interaction_task.cancelling()):
                self._interaction_task.cancel()
        limit = max(1, int(self.cfg["filter"].get("max_queue", 6)))
        while len(self.jobs) > limit:
            victim = max(self.jobs, key=lambda j: (j["prio"], -j["ts"]))
            self.jobs.remove(victim)
            self._mark_done(victim["id"])
            self.app.push("log", {"level": "warn", "msg": f"队列已满，丢弃：{describe(victim['ev'])}"})
        self.has_job.set()
        self._push_queue()
        return job["id"] if job in self.jobs else None

    def say(self, text, emotion="", *, kind="manual"):
        before = set(j["id"] for j in self.jobs)
        self._enqueue({"type": kind, "name": "", "text": text, "emotion": emotion}, text=text)
        for j in self.jobs:
            if j["id"] not in before:
                return j["id"]
        return None

    def narrate(self, text, emotion="", *, expires_in=None):
        """普通游戏解说排在观众互动后面，保留手动播报的原有优先级。"""
        event = {"type": "narration", "name": "", "text": text, "emotion": emotion}
        if expires_in is not None:
            event["expires_at"] = time.monotonic() + expires_in
        return self._enqueue(event, text=text)

    def narrate_fresh(self, text, emotion="", *, expires_in=12):
        """游戏解说最新优先：丢掉排队中的旧游戏解说/反应，当前这句说完再接最新一句。"""
        self._drop_pending(GAME_TYPES)
        return self.react(text, emotion, expires_in=expires_in)

    def react(self, text, emotion="", *, expires_in=12):
        """真实变化的短反应优先于闲聊，排队太久就作废，不播过时的惊呼。"""
        return self._enqueue({"type": "reaction", "name": "", "text": text, "emotion": emotion,
                              "expires_at": time.monotonic() + expires_in}, text=text)

    def play_audio(self, filename, text="心愿单奖励", emotion="开心"):
        """本地 AI 翻唱与普通播报共用队列、音频设备和口型时钟。"""
        before = set(j["id"] for j in self.jobs)
        self._enqueue({"type": "manual", "name": "", "text": text, "emotion": emotion,
                       "audio_file": filename}, text=text)
        return next((j["id"] for j in self.jobs if j["id"] not in before), None)

    def say_job_id(self, text, emotion="", *, farewell=False):
        """把一句话送进合成+播放队列，返回它的 job id（用于等待播完）。"""
        return self.say(text, emotion, kind="farewell" if farewell else "manual")

    def spoken_done(self, job_id) -> bool:
        """这句话是否已播完或被取消；合成/排队中仍然要等。"""
        if job_id is None:
            return True
        return job_id in self._spoken_ids

    def _mark_done(self, job_id):
        if job_id in self.pending_replies:
            self.interaction.replied()
        self.pending_replies.discard(job_id)
        self._spoken_ids.add(job_id)
        if len(self._spoken_ids) > 256:
            self._spoken_ids = set(sorted(self._spoken_ids)[-128:])

    def clear(self):
        for job in self.jobs:
            self._mark_done(job["id"])
        self.jobs.clear()
        self.merging.clear()
        self._push_queue()

    def _push_queue(self):
        self.app.push("queue", {"items": [f"[{TYPE_NAMES.get(j['type'], j['type'])}] {describe(j['ev']) if j['type'] != 'manual' else j['text']}"
                                          for j in sorted(self.jobs, key=lambda j: (j["prio"], j["ts"]))]})

    # ---------- 工作线 ----------
    def _speech_blocked(self, item):
        concert = self._concert()
        if item.get("ev", item).get("intermission_only") and not (concert and concert.interacting):
            return True
        if (concert and concert.playing and not concert.interacting
                and item["type"] not in ("manual", "farewell", "danmaku", "guard", "superchat", "gift")):
            return True
        return (getattr(getattr(self.app, "schedule", None), "active_action", "") == "farewell"
                and item["type"] != "farewell")

    @staticmethod
    def _expired(item):
        return time.monotonic() >= item.get("expires_at", float("inf"))

    def _refresh_narration(self, job):
        """排队太久的解说改说当前画面，避免欢迎结束后播出进房前的旧局势。

        只改游戏解说：手动播报、点歌/关注提醒和游戏反应都有各自的时效，
        不能被局势句顶掉。
        """
        if job["type"] != "narration":
            return
        waited = time.time() - job["ts"]
        if waited < NARRATION_FRESH_AFTER or job["text"] is None:
            return
        dt = getattr(self.app, "dt", None)
        fresh = getattr(dt, "fresh_commentary", None) if dt is not None else None
        if not callable(fresh) or not getattr(dt, "running", False):
            return
        try:
            line = fresh() or ""
        except Exception as e:
            log.warning("读取当前画面失败：%s", e)
            return
        if not line or line == job["text"]:
            return
        log.info("解说排队 %.1f 秒，改说当前画面：%s", waited, line)
        job["text"] = job["ev"]["text"] = line
        job["ev"]["emotion"] = ""

    async def _gen_worker(self):
        while True:
            await self.has_job.wait()
            if not self.jobs:
                self.has_job.clear()
                continue
            job = min(self.jobs, key=lambda j: (j["prio"], j["ts"]))
            self.jobs.remove(job)
            if not self.jobs:
                self.has_job.clear()
            self._push_queue()
            if self._speech_blocked(job) or self._expired(job["ev"]):
                self._mark_done(job["id"])
                continue
            max_wait = float(self.cfg["filter"].get("max_wait", 60))
            if job["prio"] == 0:
                max_wait *= 3
            if job["type"] != "farewell" and time.time() - job["ts"] > max_wait:
                self.app.push("log", {"level": "warn", "msg": f"等待超过 {int(max_wait)} 秒，放弃：{describe(job['ev'])}"})
                self._mark_done(job["id"])
                continue
            self._refresh_narration(job)
            dt = getattr(self.app, "dt", None)
            dt = dt if dt is not None and dt.running else None
            self._generating = job
            try:
                emotion = ""
                rule = job["ev"].get("fixed_rule")
                if job["text"] is not None:
                    text, src, emotion = job["text"], TYPE_NAMES[job["type"]], job["ev"].get("emotion", "")
                elif rule:
                    lines = [l.strip() for l in rule["reply"].splitlines() if l.strip()]
                    text, src, emotion = fill(random.choice(lines), job["ev"]), "固定回复", rule.get("emotion", "")
                elif job["type"] == "interaction":
                    self._interaction_task = asyncio.create_task(self.interaction.reply(job["ev"]))
                    try:
                        text, src, emotion = await self._interaction_task
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling():
                            raise
                        self._mark_done(job["id"])
                        continue
                    finally:
                        self._interaction_task = None
                else:
                    t0 = time.time()
                    context = dt.commentary_context() if dt and job["type"] in ("danmaku", "superchat") else ""
                    concert = self._concert()
                    if concert and job["type"] in ("danmaku","superchat"):
                        title = concert.tracks[concert.current]["title"]
                        available = {track["title"] for track in concert.tracks.values()}
                        rules = "，".join(f"送{gift}点《{song}》" for gift,song in GIFT_SONGS.items() if song in available)
                        job["ev"]["_concert"] = True
                        phase = (f"刚唱完《{title}》，现在是歌间互动，和观众自由聊天，稍后唱下一首。"
                                 if concert.interacting else f"正在演唱《{title}》，回复后会从原处继续唱。")
                        context = (f"你是深海歌房的大肥鱼，{phase}用一两句口语简短回应。"
                                   f"仅在被问到点歌时解释：{rules or '暂无可点歌曲'}。点歌无需关注，不要编造点歌结果。")
                    cfg, conversation = self.cfg, ""
                    if job["type"] in ("danmaku", "superchat"):
                        job["ev"]["_personal_reply"] = self.interaction.personal_reply(job["ev"])
                        cfg = self.interaction.reply_config(job["ev"])
                        conversation = self.interaction.conversation_context(job["ev"])
                    text, src, emotion = await self.app.brain.reply(
                        cfg, self.cfg["events"][job["type"]], job["ev"], context=context, conversation=conversation)
                    src += f" {time.time() - t0:.1f}s"
            except Exception as e:
                log.exception("生成回复失败")
                self.app.push("log", {"level": "error", "msg": f"生成回复失败：{e}"})
                self._mark_done(job["id"])
                continue
            finally:
                self._generating = None
            if job["id"] in self._spoken_ids:
                # 生成期间被观众消息/最新解说取代，这句不再播。
                continue
            if not text:
                self._mark_done(job["id"])
                continue
            self.interaction.remember_reply(job["ev"], text)
            if (dt and dt is getattr(self.app, "dt", None) and dt.running
                    and job["type"] in ("danmaku", "superchat") and not self.interaction.personal_reply(job["ev"])):
                dt.remember_interaction(job["ev"], text)
            emotion = emotion or self.detect_emotion(text)
            item = {"id": job["id"], "type": job["type"], "text": text, "src": src, "emotion": emotion,
                    "desc": describe(job["ev"]) if job["text"] is None else ""}
            if job["ev"].get("intermission_only"):
                item["intermission_only"] = True
            if self._speech_blocked(item):
                self._mark_done(item["id"])
                continue
            if job["type"] == "interaction":
                item["interaction_event"] = job["ev"]
            elif job["type"] in ("danmaku", "superchat"):
                item["conversation_event"] = job["ev"]
            if "expires_at" in job["ev"]:
                item["expires_at"] = job["ev"]["expires_at"]
            if job["ev"].get("audio_file"):
                item["audio_file"] = job["ev"]["audio_file"]
                item["src"] = "心愿单音频"
            self.app.push("reply", item)
            self._generating = job
            try:
                await self.synth_q.put(item)
            finally:
                self._generating = None

    def _stream_mode(self):
        """流式：边生成边播，积累短缓冲后开口，不用等整句合成完。"""
        t = self.cfg["tts"]
        return bool(t.get("enabled", True) and t.get("qwen_enabled") and t.get("stream_enabled", True))

    async def _synth_worker(self):
        while True:
            item = await self.synth_q.get()
            await self.tts_ready.wait()
            if item["id"] in self._spoken_ids:
                continue
            if self._speech_blocked(item) or self._expired(item):
                self._mark_done(item["id"])
                continue
            tts = self.cfg["tts"]
            if item.get("audio_file"):
                try:
                    item["pcm"], item["sr"] = await asyncio.to_thread(decode_audio_file, item["audio_file"])
                except Exception as e:
                    self.app.push("log", {"level": "error", "msg": f"心愿单音频读取失败：{e}"})
                    self._mark_done(item["id"])
                    continue
            elif tts.get("enabled", True) and not self._stream_mode():
                try:
                    t0 = time.time()
                    item["pcm"], item["sr"] = await self.app.engine.synth(tts, item["text"])
                    item["synth_s"] = round(time.time() - t0, 1)
                    pcm, sr = item["pcm"], item["sr"]
                    if pcm is not None and sr and len(pcm) / sr > speech_cap(item["text"]):
                        item["pcm"] = pcm[: int(speech_cap(item["text"]) * sr)]
                        self.app.push("log", {"level": "warn", "msg":
                            f"语音疑似重复生成，已截断（{len(pcm) / sr:.0f} 秒）：{item['text'][:20]}"})
                except Exception as e:
                    self.app.push("log", {"level": "error", "msg": f"语音合成失败：{e}"})
                    item["pcm"] = None
            await self.play_q.put(item)

    async def _play_stream(self, item, loop):
        if getattr(self.app, "engine_idle", False):
            return  # 没开播，引擎已卸载；开播后 watch 会把引擎拉回来
        ready = getattr(self.app, "engine_ready", None)
        if ready is not None and not ready.is_set():
            try:
                await asyncio.wait_for(ready.wait(), 60)
            except asyncio.TimeoutError:
                pass
        if item.get("intermission_only") and self._speech_blocked(item):
            return
        from dtgame import ttsd
        a = self.cfg["audio"]
        text, dev, vol = item["text"], a.get("device", ""), float(a.get("volume", 80))
        self.app.push("speak", {"text": text, "id": item["id"], "emotion": item.get("emotion", ""),
                               "fps": ENV_FPS, "env": [], "dur": None, "stream": True})
        t0 = time.monotonic()
        env_tail = None
        audio_s = 0.0
        read_s = 0.0
        cap = speech_cap(text)
        error = None
        runaway = False
        stream = None
        try:
            begin = loop.run_in_executor(None, self.app.player.begin_stream, dev, vol,
                                         self.cfg["tts"].get("stream_buffer_seconds", 0.8))
            await asyncio.shield(begin)
            settings = self.cfg["tts"]
            stream = ttsd.synth_stream(text, dict(settings, concert_voice=True) if self._concert() else settings)
            read_at = time.monotonic()
            async for pcm, r in stream:
                now = time.monotonic()
                read_s += now - read_at
                if not audio_s:
                    item["synth_s"] = round(now - t0, 2)
                audio_s += len(pcm) / r
                if audio_s > cap:
                    # 一句话生成出几倍长度的音频，通常是模型在复读；继续喂会把整条队列堵死。
                    runaway = True
                    break
                # 只保留不足一个口型帧的采样，下个音频块接着算。
                env_pcm = np.concatenate((env_tail, pcm)) if env_tail is not None else pcm
                hop = max(1, r // ENV_FPS)
                end = len(env_pcm) // hop * hop
                env_tail = env_pcm[end:].copy() if end < len(env_pcm) else None
                if end:
                    self.app.push("speak_env", {"id": item["id"], "env": envelope(env_pcm[:end], r)})
                if await loop.run_in_executor(None, self.app.player.feed_stream, pcm, r) is False:
                    break
                read_at = time.monotonic()
            else:
                read_s += time.monotonic() - read_at
        except asyncio.CancelledError:
            await asyncio.gather(begin, return_exceptions=True)
            self.app.player.skip()
            raise
        except Exception as e:
            error = e
        finally:
            if stream is not None:
                try:
                    await stream.aclose()
                except Exception:
                    pass
            if error is not None or runaway:
                # 缓冲里可能还压着半句，不 abort 的话 end_stream 会一直等它放完。
                await loop.run_in_executor(None, self.app.player.skip)
            await loop.run_in_executor(None, self.app.player.end_stream)
            stats = self.app.player.stream_stats()
            if audio_s and read_s:
                log.info("流式语音：音频 %.2fs，取流等待 %.2fs，等待/音频 %.2f，缺音 %d 次 / %dms，设备欠载 %d 次",
                         audio_s, read_s, read_s / audio_s,
                         stats["gaps"], stats["gap_ms"], stats["output_underflows"])
            if stats["gaps"]:
                self.app.push("log", {"level": "warn", "msg":
                    f"语音缓冲耗尽 {stats['gaps']} 次（累计 {stats['gap_ms']}ms），可在语音设置提高流式预缓冲；持续生成过慢时需减少 GPU 负载"})
            if stats["output_underflows"]:
                self.app.push("log", {"level": "warn", "msg":
                    f"音频设备输出欠载 {stats['output_underflows']} 次，请检查音频设备或 CPU 占用"})
        if runaway:
            log.warning("流式语音时长异常（%.0f 秒），已截断：%s", audio_s, text)
            self.app.push("log", {"level": "warn", "msg":
                f"语音疑似重复生成，已截断（{audio_s:.0f} 秒）：{text[:20]}"})
            return
        if error is None:
            return
        if audio_s:
            # 半句已经放出去了，整句重放会重复词。
            log.warning("流式语音中途断流：%s", error)
            self.app.push("log", {"level": "warn", "msg": f"流式语音中途断流：{error}"})
        else:
            log.warning("流式语音失败，跳过这一句：%s", error)
            self.app.push("log", {"level": "warn", "msg":
                f"流式语音失败，这句跳过（不降级），后台重启引擎：{error}"})
        asyncio.create_task(self._recover_stream_engine())

    async def _watch_stream_engine(self):
        """流式引擎连跑太久或私有提交涨过上限时，趁没在说话重启一次。"""
        while True:
            await asyncio.sleep(ENGINE_WATCH_SECONDS)
            try:
                await self._check_stream_engine()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("流式引擎巡检失败：%s", e)

    async def _check_stream_engine(self) -> bool:
        from dtgame import ttsd
        tts = self.cfg["tts"]
        if not (tts.get("stream_enabled") and tts.get("qwen_enabled")):
            return False
        used = ttsd.private_commit_mib(tts)
        age = ttsd.age_seconds()
        over_mem = bool(used and used >= ENGINE_COMMIT_LIMIT_MIB)
        over_age = age >= ENGINE_MAX_AGE_SECONDS
        if not (over_mem or over_age):
            return False
        if self._recovering or self.current is not None:
            return False
        reason = (f"私有提交已占 {used / 1024:.1f}GB" if over_mem
                  else f"已连续工作 {age / 3600:.1f} 小时")
        announce = self._program_active()
        log.warning("流式语音引擎%s，趁空闲重启一次", reason)
        self.app.push("log", {"level": "warn", "msg":
            f"流式语音引擎{reason}，{'先跟观众说一声再' if announce else ''}后台重启（约 1 分钟）"})
        if announce:
            await self._announce_engine_restart()
        self.tts_ready.clear()
        await self._recover_stream_engine()
        return True

    def _program_active(self) -> bool:
        """没有代打在跑（未开播）时不说话，只安静地换引擎。"""
        return bool(getattr(self.app, "dt", None) and getattr(self.app.dt, "running", False))

    async def _announce_engine_restart(self):
        """重启前先跟观众打招呼，并把摸鱼画面切成「上厕所中」。"""
        wage = getattr(self.app, "wage", None)
        if callable(getattr(wage, "set_away", None)):
            wage.set_away(True)
        line = self._engine_restart_line()
        job = self.say_job_id(line) if line else None
        deadline = time.monotonic() + ENGINE_NOTICE_TIMEOUT_S
        while job is not None and not self.spoken_done(job) and time.monotonic() < deadline:
            await asyncio.sleep(0.15)

    def _engine_restart_line(self):
        line = str((self.cfg.get("broadcast") or {}).get("engine_restart_line") or "").strip()
        return line or config.DEFAULTS["broadcast"]["engine_restart_line"]

    async def _recover_stream_engine(self):
        """后台清残留并重拉引擎：加载要 40 秒，不能让播报队列等它。"""
        from dtgame import ttsd
        if self._recovering or getattr(self.app, "engine_idle", False):
            return
        self._recovering = True
        # 重启期间压住播报，别让排队中的句子因为引擎不在而整句跳过。
        self.tts_ready.clear()
        try:
            ttsd.stop()
            if not await ttsd.ensure(self.cfg["tts"],
                                     lambda m: self.app.push("log", {"level": "info", "msg": m})):
                self.app.push("log", {"level": "error", "msg":
                    "流式语音引擎没能恢复，后续句子会继续跳过（不降级到 SAPI）"})
        except Exception as e:
            log.warning("重启流式引擎失败：%s", e)
        finally:
            self._recovering = False
            self.tts_ready.set()
            wage = getattr(self.app, "wage", None)
            if callable(getattr(wage, "set_away", None)):
                wage.set_away(False)

    async def _play_blocking(self, item, loop):
        a = self.cfg["audio"]
        pcm = item.get("pcm")
        self.app.push("speak", {"text": item["text"], "id": item["id"], "synth_s": item.get("synth_s"),
                                "emotion": item.get("emotion", ""), "fps": ENV_FPS,
                                "env": envelope(pcm, item["sr"]) if pcm is not None else None,
                                "dur": round(len(pcm) / item["sr"], 2) if pcm is not None else None})
        if pcm is not None:
            if self._concert():
                await asyncio.sleep(.12)  # Let the stage stop both tracks before PCM reaches the speaker.
            await loop.run_in_executor(None, self.app.player.play_blocking, pcm, item["sr"],
                                       a.get("device", ""), float(a.get("volume", 80)))
        else:
            await asyncio.sleep(min(8, 1 + len(item["text"]) * 0.2))

    async def _play_worker(self):
        loop = asyncio.get_running_loop()
        while True:
            item = await self.play_q.get()
            await self.tts_ready.wait()
            if item["id"] in self._spoken_ids:
                continue
            if self._speech_blocked(item) or self._expired(item):
                self._mark_done(item["id"])
                continue
            if item["type"] == "interaction":
                if not self.interaction.can_speak(item["interaction_event"]):
                    self._mark_done(item["id"])
                    continue
                self.interaction.spoken(item["text"], item["interaction_event"])
            else:
                ev = item.get("conversation_event", {})
                if not rice_question(ev.get("text", "")) and not self.interaction.personal_reply(ev):
                    self.interaction.remember_spoken(item["text"])
            if item.get("conversation_event"):
                self.interaction.remember_spoken_reply(item["conversation_event"], item["text"])
            self.current = item
            clock = asyncio.create_task(self._voice_clock(item["id"]))
            try:
                if self._stream_mode() and not item.get("audio_file"):
                    if self._concert() and getattr(self.app, "engine_idle", False):
                        await self.app.start_engine_for_live()
                    await self._play_stream(item, loop)
                else:
                    await self._play_blocking(item, loop)
            except Exception as e:
                self.app.push("log", {"level": "error", "msg": f"播放失败：{e}"})
            finally:
                clock.cancel()
                self.current = None
                self._mark_done(item["id"])
                self.app.push("speak_end", {"id": item["id"]})

    async def _voice_clock(self, item_id):
        """每 0.25 秒报一次「现在声音播到第几秒」，皮套照它对口型。
        浏览器自己按消息到达的墙上时间推会抢跑：首块音频要等 TTS（实测 ~0.4s），
        声卡 latency=high 再压 ~0.18s；中途断流时这个钟也会停住，嘴就不会空跑。"""
        try:
            while True:
                await asyncio.sleep(0.25)
                self.app.push("speak_pos", {"id": item_id, "pos": round(self.app.player.voice_clock(), 3)})
        except asyncio.CancelledError:
            pass

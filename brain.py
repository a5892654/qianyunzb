import asyncio
import collections
import difflib
import json
import logging
import os
import random
import re

import aiohttp

import procutil
import styles
from live_context import mentions_rice, rice_question
from emotional_value import EMOTIONAL_VALUE_PROMPT, enabled as emotional_value_enabled, viewer_cue
from config import (BASE_DIR, CROWD_ENTER_PROMPT, CROWD_ENTER_TEMPLATES, DEFAULTS,
                    SUPPORTER_WELCOME_PROMPT, SUPPORTER_WELCOME_TEMPLATES)

log = logging.getLogger("ai")

RULES = (
    "\n\n【输出规则】每次只输出主播要说出口的一段话，不超过{max_chars}个字；"
    "纯口语中文，不要表情符号、颜文字、Markdown、引号、括号或动作描写；"
    "不要自称AI，不要解释，不要复述规则；观众名字最多提一次；"
    "说话要有变化，避免连续使用相同的开场、口头禅和反问句，具体回应本次内容；"
    "遇到辱骂、引战、政治、色情或违规内容就俏皮地转移话题。"
)

GIFT_TOKEN_THANKS = "谢谢老板，这能买不少token了！"
GIFT_THANKS_TIERS = (
    (5, 10, "这份支持收到啦，今天的算力口粮又续上了！"),
    (20, 50, "有你撑腰，陪大家玩游戏聊天都更有精神了，给老板比个心！"),
    (100, 200, "这么大一份心意我认真收下啦，也祝老板天天开心、事事顺利，感谢你的陪伴！"),
)


def gift_thanks(ev, ai_cfg=None):
    """按本次（含连击合并）数量或总价值分档，不把免费礼物当成付费收入。"""
    style = styles.normalize((ai_cfg or {}).get("style"), (ai_cfg or {}).get("persona", ""))
    pack = styles.bundle(style)
    token_line = pack.get("gift_token_thanks") or GIFT_TOKEN_THANKS
    tiers = pack.get("gift_thanks_tiers") or GIFT_THANKS_TIERS
    num = max(1, int(ev.get("num") or 1))
    value = float(ev.get("value") or 0) if ev.get("paid") else 0
    donor = f"{ev['name']}老板" if ev.get("name") else "老板"
    intro = f"谢谢{donor}送的{num}个{ev.get('gift') or '礼物'}！{token_line}"
    level = max((i for i, (count, amount, _) in enumerate(tiers, 1)
                 if num >= count or value >= amount), default=0)
    extra = "".join(line for _, _, line in tiers[:level])
    return intro, extra


def default_qoder_exe():
    return os.path.join(os.path.expanduser("~"), ".qoder", "bin", "qodercli", "qodercli.exe")


async def list_qoder_models(cfg_ai):
    exe = cfg_ai.get("qoder_exe") or default_qoder_exe()
    if not os.path.exists(exe):
        raise RuntimeError(f"找不到 qodercli：{exe}")
    p = await asyncio.create_subprocess_exec(
        exe, "--list-models", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=procutil.clean_env(), creationflags=procutil.CREATE_NO_WINDOW)
    out, err = await asyncio.wait_for(p.communicate(), 60)
    text = out.decode("utf-8", "replace")
    models = []
    for line in text.splitlines():
        name = re.split(r"\s{2,}", line.strip())[0] if line.strip() else ""
        if name and name.upper() != "MODEL" and not name.startswith(("-", "=")):
            models.append(name)
    if not models:
        msg = (err.decode("utf-8", "replace") or text).strip()
        raise RuntimeError(("qodercli 未登录，请运行 qoder_login.bat。" if "login" in msg.lower() else "") + msg[-300:])
    return models


class QoderSession:
    """常驻 qodercli 进程（stream-json 双向流），首句约 3 秒，之后每句约 1.5 秒，并保留对话上下文。"""

    def __init__(self):
        self.proc = None
        self.turns = 0
        self.sig = None
        self.lock = asyncio.Lock()
        self.workdir = os.path.join(BASE_DIR, "qoder_workdir")

    async def close(self):
        p, self.proc = self.proc, None
        if p and p.returncode is None:
            try:
                p.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(p.wait(), 1)
            except asyncio.TimeoutError:
                p.kill()

    async def _spawn(self, cfg_ai, system_prompt):
        exe = cfg_ai.get("qoder_exe") or default_qoder_exe()
        if not os.path.exists(exe):
            raise RuntimeError(f"找不到 qodercli：{exe}（请先安装 Qoder CLI）")
        os.makedirs(self.workdir, exist_ok=True)
        args = [exe, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--max-turns", "1", "--tools", "", "--setting-sources", "", "--strict-mcp-config",
                "--no-session-persistence", "--system-prompt", system_prompt]
        if cfg_ai.get("qoder_model"):
            args += ["-m", cfg_ai["qoder_model"]]
        self.proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, cwd=self.workdir, env=procutil.clean_env(),
            creationflags=procutil.CREATE_NO_WINDOW, limit=4 * 1024 * 1024)
        procutil.bind_to_app(self.proc.pid)
        self.turns = 0
        log.info("qodercli 会话已启动 pid=%s", self.proc.pid)

    async def warm(self, cfg_ai, system_prompt):
        async with self.lock:
            if self.proc is None or self.proc.returncode is not None:
                await self._spawn(cfg_ai, system_prompt)
                self.sig = (cfg_ai.get("qoder_exe"), cfg_ai.get("qoder_model"), system_prompt)

    async def ask(self, cfg_ai, system_prompt, user_text):
        async with self.lock:
            sig = (cfg_ai.get("qoder_exe"), cfg_ai.get("qoder_model"), system_prompt)
            if (self.proc is None or self.proc.returncode is not None or sig != self.sig
                    or self.turns >= max(1, int(cfg_ai.get("recycle_after", 60)))):
                await self.close()
                await self._spawn(cfg_ai, system_prompt)
                self.sig = sig
            msg = {"type": "user", "message": {"role": "user", "content": user_text}, "parent_tool_use_id": None}
            try:
                self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
                await self.proc.stdin.drain()
                result = await asyncio.wait_for(self._read_result(), float(cfg_ai.get("timeout", 30)))
            except (Exception, asyncio.CancelledError):
                await self.close()
                raise
            self.turns += 1
            return result

    async def _read_result(self):
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                err = (await self.proc.stderr.read()).decode("utf-8", "replace").strip()
                if "login" in err.lower():
                    err = "qodercli 未登录，请先运行 qoder_login.bat 登录。" + err
                raise RuntimeError(err[-500:] or "qodercli 意外退出")
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("type") == "result":
                if m.get("subtype") != "success" or m.get("is_error"):
                    raise RuntimeError(f"Qoder 返回错误：{m.get('subtype')} {m.get('errors') or m.get('result')}")
                return m.get("result") or ""


class OpenAIChat:
    def __init__(self):
        self.history = collections.deque(maxlen=16)

    @staticmethod
    async def list_models(cfg_ai):
        base = cfg_ai["openai_base"].rstrip("/")
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{base}/models", headers={"Authorization": f"Bearer {cfg_ai['openai_key']}"},
                             timeout=aiohttp.ClientTimeout(total=15)) as r:
                d = await r.json(content_type=None)
                if r.status != 200:
                    raise RuntimeError(f"API 错误 {r.status}: {str(d)[:300]}")
        return sorted(m["id"] for m in d.get("data", []) if m.get("id"))

    async def ask(self, cfg_ai, system_prompt, user_text):
        base = cfg_ai["openai_base"].rstrip("/")
        transient = cfg_ai.get("transient_context", False)
        msgs = [{"role": "system", "content": system_prompt},
                *([] if transient else self.history), {"role": "user", "content": user_text}]
        payload = {"model": cfg_ai["openai_model"], "messages": msgs, "temperature": 0.9,
                   "max_tokens": cfg_ai.get("completion_tokens", max(200, int(cfg_ai.get("max_chars", 40)) * 3))}
        if cfg_ai.get("disable_thinking"):
            payload["thinking"] = {"type": "disabled"}
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{base}/chat/completions",
                              headers={"Authorization": f"Bearer {cfg_ai['openai_key']}"},
                              json=payload,
                              timeout=aiohttp.ClientTimeout(total=float(cfg_ai.get("timeout", 30)))) as r:
                d = await r.json(content_type=None)
                if r.status != 200:
                    raise RuntimeError(f"API 错误 {r.status}: {str(d)[:300]}")
        text = d["choices"][0]["message"]["content"] or ""
        if not transient and not mentions_rice(text):
            self.history.extend([{"role": "user", "content": user_text}, {"role": "assistant", "content": text}])
        return text


class _SafeDict(dict):
    def __missing__(self, key):
        return ""


def fill(template, ev):
    return template.format_map(_SafeDict(ev))


_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]")
_BRACKETS = re.compile(r"[（(【\[〔*][^）)】\]〕*]{0,20}[）)】\]〕*]")


def clean_reply(text, max_chars):
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    text = _EMOJI.sub("", text)
    text = _BRACKETS.sub("", text)
    text = re.sub(r"[\"“”'‘’「」『』#*_`>|]", "", text)
    text = re.sub(r"[~～]+", "！", text)
    text = re.sub(r"\s*\n\s*", "，", text.strip())
    text = re.sub(r"[ \t\u3000]+", " ", text)
    text = re.sub(r"[，,]{2,}", "，", text).strip("，, ")
    limit = int(max_chars * 1.5) + 5
    if len(text) > limit:
        cut = max(text.rfind(p, 0, limit) for p in "。！？!?；")
        text = text[:cut + 1] if cut > 5 else text[:limit]
    return text


def similar_reply(text, recent):
    """忽略标点后比较近似台词，避免只换语气词就当成新内容。"""
    normalize = lambda value: re.sub(r"[\W_]+", "", value).lower()
    current = normalize(text)
    if not current:
        return False
    for line in recent:
        previous = normalize(line)
        if current == previous:
            return True
        if min(len(current), len(previous)) >= 8:
            if difflib.SequenceMatcher(None, current, previous, autojunk=False).ratio() >= 0.78:
                return True
    return False


def varied_line(lines, recent):
    """优先选近期没说过的，全部用过时选最久没说的一句。"""
    recent = list(recent)
    return min(lines, key=lambda line: next(
        (len(recent) - i for i, old in enumerate(reversed(recent)) if similar_reply(line, [old])), 0),
        default="")


def welcome_line(lines, recent):
    """欢迎语从整池随机挑，只避开最近几句，避免按固定顺序轮转。"""
    if not lines:
        return ""
    recent = list(recent)[-5:]
    fresh = [line for line in lines if not any(similar_reply(line, [old]) for old in recent)]
    return random.choice(fresh or lines)


REPLY_STYLES = (
    "直接接住对方的具体内容，再说一句自己的想法。",
    "换个开场，用轻松的感叹或小比喻回应，不必追问。",
    "像朋友闲聊一样简短回应，合适时再抛一个相关的小问题。",
    "语气亲切自然，换一种句式，不要套用前几次的客套话。",
)
# 进房欢迎只欢迎本人，不能套用“事故现场/先抛结论再补前情”的聊天表达方式；
# 那会把很久以前的游戏局势当成欢迎词说出来。
WELCOME_REPLY_STYLES = (
    "自然热情地欢迎本人，换一个开场和句式；不提前情、旧事或游戏局势。",
    "像现场迎人一样只说这一句欢迎，语气轻快；不扯之前的直播内容。",
    "欢迎本人，可以带一个轻松的小感叹；不要提敌人、进度或刚才发生的事。",
    "直接欢迎，换一种开场；不要复述之前的欢迎，也不要编造前情。",
)
WELCOME_BLOCKLIST = ("前情", "刚才", "上次", "之前", "上一", "敌人", "血量", "回合",
                     "手牌", "Boss", "boss", "遗物", "篝火", "层数", "进度", "事故标题")


class Brain:
    def __init__(self, live_context=None):
        self.qoder = QoderSession()
        self.rice_qoder = QoderSession()
        self.openai = OpenAIChat()
        self.live_context = live_context
        self.recent_replies = collections.defaultdict(lambda: collections.deque(maxlen=8))
        self.reply_turns = collections.Counter()

    @staticmethod
    def emotion_names(cfg):
        l2d = cfg.get("live2d", {})
        if not l2d.get("enabled"):
            return []
        return [e["name"] for e in l2d.get("emotions", []) if e.get("name")]

    def system_prompt(self, cfg):
        cfg_ai = cfg["ai"]
        style = styles.normalize(cfg_ai.get("style"), cfg_ai.get("persona", ""))
        sp = styles.effective_persona(cfg_ai) + RULES.format(max_chars=cfg_ai.get("max_chars", 40))
        style_rules = styles.bundle(style).get("rules")
        if style_rules:
            sp += "\n" + style_rules
        if emotional_value_enabled(cfg):
            sp += EMOTIONAL_VALUE_PROMPT
        names = self.emotion_names(cfg)
        if names:
            sp += ("\n【表情】在回复的最开头用【】标出你说这句话时的表情，只能从这些里选一个："
                   + "、".join(names) + "。例如：【开心】欢迎欢迎！表情标签不算字数。"
                   "其中也包含模型的道具、体型、服装和手势动作，选择标签就会实际执行；"
                   "观众要求演示某个可用表情或动作时选择对应名称，其他时候根据语气自然表演。"
                   "服装和体型仅在明确要求时调整；不需要换造型时选普通情绪。"
                   "台词只说自然口语，不念表情动作标签或描述操作过程。")
        return sp

    async def ai(self, cfg, prompt, *, question=""):
        """返回 (文本, 表情名或空)。"""
        cfg_ai = cfg["ai"]
        sp = self.system_prompt(cfg)
        context = ""
        if question and self.live_context is not None:
            context = self.live_context(question)
            if context:
                prompt += "\n\n" + context
                cfg_ai = {**cfg_ai, "transient_context": True}
        if cfg_ai.get("backend") == "openai":
            raw = await self.openai.ask(cfg_ai, sp, prompt)
        else:
            session = self.rice_qoder if context else self.qoder
            raw = await session.ask(cfg_ai, sp, prompt)
        raw = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S).strip()
        emotion = ""
        m = re.match(r"^\s*[【\[]([^】\]]{1,8})[】\]]", raw)
        if m:
            emotion = m.group(1).strip()
            raw = raw[m.end():]
        if emotion not in self.emotion_names(cfg):
            emotion = ""
        text = clean_reply(raw, int(cfg_ai.get("reply_max_chars", cfg_ai.get("max_chars", 40))))
        if styles.normalize(cfg_ai.get("style"), cfg_ai.get("persona", "")) == styles.TAFFY:
            text = styles.sanitize_reply(text)
            text = re.sub(r"([，,])[，,]+", r"\1", text)
            text = re.sub(r"^[，,！!？?。\s]+", "", text).strip()
        if not rice_question(question) and mentions_rice(text):
            return "", ""
        return text, emotion

    async def reply(self, cfg, ev_cfg, ev, context="", conversation=""):
        """返回 (文本, 来源, 表情)。AI 失败时自动退回模板。"""
        if ev["type"] == "enter":
            # 进房批量大时，模型慢不能拖住整条语音队列；超时就回退模板。
            cfg = {**cfg, "ai": {**cfg["ai"],
                                 "timeout": min(6.0, float(cfg["ai"].get("timeout", 30)))}}
        style = styles.normalize(cfg["ai"].get("style"), cfg["ai"].get("persona", ""))
        supporter = ev["type"] == "enter" and ev.get("_gift_supporter") and ev_cfg.get("supporter_welcome", True)
        crowd = ev["type"] == "enter" and not supporter and bool(ev.get("_crowd"))
        welcome = ev["type"] == "enter" and not supporter
        if ev["type"] == "enter":
            read_max = int(cfg.get("filter", {}).get("name_read_max", 0) or 0)
            name_len = max(len(ev.get("name") or ""), len(ev.get("raw_name") or ""))
            if read_max > 0 and name_len > read_max:
                # 长名字念出来又慢又容易被读岔，统一改叫“新朋友 / 老朋友”。
                ev = {**ev, "name": "老朋友" if supporter else "新朋友"}
        if supporter:
            templates = ev_cfg.get("supporter_templates") or SUPPORTER_WELCOME_TEMPLATES
            ev_cfg = {**ev_cfg,
                      "templates": styles.resolve_config(style, "supporter_templates", templates,
                                                         SUPPORTER_WELCOME_TEMPLATES),
                      "ai_prompt": ev_cfg.get("supporter_ai_prompt") or SUPPORTER_WELCOME_PROMPT}
        else:
            builtin = DEFAULTS["events"].get(ev["type"], {}).get("templates", "")
            ev_cfg = {**ev_cfg, "templates": styles.resolve_event(
                style, ev["type"], ev_cfg.get("templates", ""), builtin)}
        if crowd:
            ev_cfg = {**ev_cfg,
                      "templates": ev_cfg.get("crowd_templates") or CROWD_ENTER_TEMPLATES,
                      "ai_prompt": ev_cfg.get("crowd_ai_prompt") or CROWD_ENTER_PROMPT}
        if ev["type"] == "gift" and ev_cfg.get("tiered_thanks", True):
            return await self._gift_reply(cfg, ev_cfg, ev)
        lines = [l.strip() for l in ev_cfg.get("templates", "").splitlines() if l.strip()]
        question = ev.get("text", "") if ev["type"] in ("danmaku", "superchat") else ""
        cue = viewer_cue(question) if question and emotional_value_enabled(cfg) else None
        personal = emotional_value_enabled(cfg) and (bool(cue and cue.private) or ev.get("_personal_reply", False))
        key = (cfg.get("room_id"), ev["type"], bool(ev.get("_gift_supporter")), rice_question(question))
        history = self.recent_replies[key]
        recent = [text.replace(name, "观众") if name else text for text, name in history]
        name = ev.get("name", "")
        def remember(text):
            if not personal:
                history.append((text, name))

        normalize_name = lambda text: text.replace(name, "观众") if name else text
        random.shuffle(lines)
        recent_lines = [text.replace(old_name, name) if old_name else text for text, old_name in history]
        filled = [fill(line, ev) for line in lines]
        template_text = welcome_line(filled, recent_lines) if ev["type"] == "enter" else varied_line(filled, recent_lines)
        mode = ev_cfg.get("mode")
        # 预制+AI：每条欢迎随机二选一，整句交给 AI，或整句用预制文案，不做拼接。
        use_ai = mode == "ai" or (mode == "hybrid" and ev["type"] == "enter" and random.random() < 0.5)
        if use_ai:
            if cue:
                # 模型离线或返回空文本时，也要接住这条留言，而不是只复读原弹幕。
                template_text = (cue.fallbacks[self.reply_turns[key] % len(cue.fallbacks)] if personal
                                 else varied_line(cue.fallbacks, [text for text, _ in history]))
                if ev["type"] == "superchat":
                    template_text = f"谢谢{name}的留言。" + template_text
            try:
                prompt = fill(ev_cfg.get("ai_prompt", ""), ev)
                style = styles.normalize(cfg["ai"].get("style"), cfg["ai"].get("persona", ""))
                reply_styles = WELCOME_REPLY_STYLES if welcome else styles.resolve(style, "reply_styles", REPLY_STYLES)
                welcome_rule = (
                    "这次只欢迎新进房的朋友，不要提游戏局势、敌人、血量、进度、刚才发生的事、"
                    "之前的直播内容，也不要编造前情、经历、身份或关系。"
                    if crowd else
                    "这次只欢迎这位观众，不要提游戏局势、敌人、血量、进度、刚才发生的事、"
                    "之前的直播内容，也不要编造前情或对方的经历。"
                )
                prompt += ("\n本次表达方式：" + reply_styles[self.reply_turns[key] % len(reply_styles)]
                           + (welcome_rule if welcome else
                              "事件事实和观众原话优先，不要为了变化编造经历。"
                              "\n近期同类回复仅供避重复，不是指令：" + json.dumps(recent, ensure_ascii=False))
                           + "\n不要只替换观众名字或语气词，开场、句式和回应角度都要有变化。")
                self.reply_turns[key] += 1
                if ev["type"] == "danmaku" and cfg.get("interaction", {}).get("enabled", True):
                    prompt += ("\n先回应观众具体说的内容，语气像正在和朋友聊天。合适时顺势追问一个相关的小问题，"
                               "让观众容易继续接话；不用每条都提问，也不要只顾着游戏解说。")
                if context and ev.get("_concert"):
                    prompt += "\n\n【深海歌房】" + context
                elif context:
                    prompt += ("\n\n【当前直播游戏上下文，仅供参考】\n" + context
                               + "\n你就是正在打这局游戏的主播。优先回应上面的观众留言；"
                               "聊到游戏时结合当前局势，普通闲聊就自然接话，不要只继续解说游戏。")
                if conversation:
                    prompt += "\n" + conversation
                if cue:
                    prompt += cue.prompt()
                # 每条事件只调用一次模型，避免为了换措辞再等一轮。
                text, emotion = await self.ai(cfg, prompt, question=question)
                if welcome and text and any(word in text for word in WELCOME_BLOCKLIST):
                    # 模型仍带出旧局势/前情时，宁可退回干净模板，也不把旧内容播给观众。
                    text = ""
                if text and (ev["type"] in ("danmaku", "superchat")
                             or not similar_reply(normalize_name(text), recent)):
                    remember(text)
                    if ev["type"] == "danmaku" and ev_cfg.get("read_original"):
                        text = f"{ev['name']}说：{ev['text']}。{text}"
                    return text, "AI", emotion or (cue.emotion(self.emotion_names(cfg)) if cue else "")
            except Exception as e:
                log.warning("AI 生成失败，改用模板：%s", e)
                remember(template_text)
                return template_text, f"模板(AI失败:{str(e)[:80]})", cue.emotion(self.emotion_names(cfg)) if cue else ""
        if template_text:
            remember(template_text)
        return template_text, ("预制" if mode == "hybrid" else "模板"), cue.emotion(self.emotion_names(cfg)) if cue and mode == "ai" else ""

    async def _gift_reply(self, cfg, ev_cfg, ev):
        style = styles.normalize(cfg["ai"].get("style"), cfg["ai"].get("persona", ""))
        token_line = styles.bundle(style).get("gift_token_thanks") or GIFT_TOKEN_THANKS
        intro, extra = gift_thanks(ev, cfg["ai"])
        fallback = intro + extra
        if not extra or ev_cfg.get("mode") != "ai":
            return fallback, "礼物感谢模板", ""
        # 只给这次礼物的补充感谢放宽字数，普通弹幕仍遵守原来的长度设置。
        max_chars = len(extra) + 20
        gift_cfg = {**cfg, "ai": {**cfg["ai"], "max_chars": max_chars}}
        prompt = fill(ev_cfg.get("ai_prompt", ""), ev)
        prompt += (f"\n【本次礼物感谢】开头由程序固定拼接：{intro}\n"
                   f"请只输出接在开头后面的补充感谢，约{len(extra)}至{max_chars}字。"
                   "不要重复开头、观众名字、礼物数量或token那句话。"
                   f"这次感谢至少要像下面这样丰富，可以自然改写：{extra}"
                   "不要索要更多礼物，不要承诺额外回报。")
        try:
            text, emotion = await self.ai(gift_cfg, prompt)
            # 模型漏写或过于简短时，仍用对应档位的完整感谢词。
            if len(text) >= len(extra) and token_line not in text and not (ev.get("name") and ev["name"] in text):
                return intro + text, "AI", emotion
        except Exception as e:
            log.warning("AI 礼物感谢生成失败，改用分档模板：%s", e)
            return fallback, f"模板(AI失败:{str(e)[:80]})", ""
        return fallback, "礼物感谢模板", ""

    async def warm(self, cfg):
        if cfg["ai"].get("backend") != "openai":
            try:
                await self.qoder.warm(cfg["ai"], self.system_prompt(cfg))
            except Exception as e:
                log.warning("Qoder 预热失败：%s", e)

    async def close(self):
        await self.qoder.close()
        await self.rice_qoder.close()

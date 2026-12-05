"""观众说“今天是我生日”时，屏幕上飘一条生日祝福，并让 AI 优先回复送礼观众。"""
import re
import time

from emotional_value import viewer_cue

MAX_NAME = 12


def is_birthday(text):
    cue = viewer_cue(text)
    return bool(cue and cue.kind == "birthday")


class BirthdayNotifier:
    def __init__(self, app):
        self.app = app
        self._announced = {}

    def handle(self, ev):
        if ev.get("type") not in ("danmaku", "superchat"):
            return False
        if not is_birthday(ev.get("text")):
            return False
        room = str(ev.get("room_id") or getattr(self.app.bili, "room_id", None)
                   or self.app.cfg.get("room_id") or "")
        name = re.sub(r"\s+", " ", str(ev.get("name") or "")).strip()[:MAX_NAME] or "观众"
        key = (room, str(ev.get("uid") or name), time.strftime("%Y-%m-%d"))
        if not ev.get("test") and key in self._announced:
            return False
        supporter = self._is_supporter(room, ev.get("uid"))
        ev["_birthday"] = True
        ev["_priority"] = 0 if supporter else 1
        banner = getattr(self.app, "gift_banner", None)
        if banner is not None:
            banner.bless(name, priority=supporter)
        if not ev.get("test"):
            self._announced[key] = time.time()
            self._prune()
        who = "送礼大哥" if supporter else "观众"
        self.app.push("log", {"level": "info", "msg": f"生日祝福飘屏：{name}（{who}）"})
        return True

    def _is_supporter(self, room, uid):
        pipe = getattr(self.app, "pipe", None)
        supporters = getattr(pipe, "supporters", None)
        try:
            return bool(supporters and supporters.contains(room, uid))
        except Exception:
            return False

    def _prune(self):
        cutoff = time.time() - 3 * 86400
        for key, at in list(self._announced.items()):
            if at < cutoff:
                self._announced.pop(key, None)

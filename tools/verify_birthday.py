"""Offline checks for the birthday banner and reply priority."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from birthday import BirthdayNotifier, is_birthday


def make_app(supporters=None, room_id=42):
    banner = Mock()
    banner.bless = Mock(return_value=True)
    pipe = SimpleNamespace(supporters=Mock(contains=Mock(side_effect=lambda room, uid: bool(
        supporters and str(uid) in supporters))))
    app = SimpleNamespace(cfg={"room_id": room_id}, bili=SimpleNamespace(room_id=room_id),
                          gift_banner=banner, pipe=pipe, pushes=[])
    app.push = lambda kind, data: app.pushes.append((kind, dict(data)))
    return app


class BirthdayTests(unittest.TestCase):
    def test_detection(self):
        for text in ("今天是我生日", "我今天生日", "今天过生日呀"):
            with self.subTest(text=text):
                self.assertTrue(is_birthday(text))
        for text in ("今天不是我生日", "生日礼物挑好了吗", "我生日在下周"):
            with self.subTest(text=text):
                self.assertFalse(is_birthday(text))

    def test_plain_viewer_banner_and_reply_priority(self):
        app = make_app()
        notifier = BirthdayNotifier(app)
        event = {"type": "danmaku", "uid": 7, "name": "小明", "text": "今天是我生日"}
        self.assertTrue(notifier.handle(event))
        self.assertEqual((event["_birthday"], event["_priority"]), (True, 1))
        app.gift_banner.bless.assert_called_once_with("小明", priority=False)

    def test_gift_supporter_gets_higher_priority(self):
        app = make_app(supporters={"8"})
        notifier = BirthdayNotifier(app)
        event = {"type": "danmaku", "uid": 8, "name": "大哥", "text": "今天是我生日"}
        self.assertTrue(notifier.handle(event))
        self.assertEqual(event["_priority"], 0)
        app.gift_banner.bless.assert_called_once_with("大哥", priority=True)

    def test_same_viewer_daily_dedupes_but_test_events_repeat(self):
        app = make_app()
        notifier = BirthdayNotifier(app)
        self.assertTrue(notifier.handle({"type": "danmaku", "uid": 9, "name": "小红", "text": "今天是我生日"}))
        self.assertFalse(notifier.handle({"type": "danmaku", "uid": 9, "name": "小红", "text": "今天我生日"}))
        self.assertEqual(app.gift_banner.bless.call_count, 1)
        for _ in range(2):
            self.assertTrue(notifier.handle({"type": "danmaku", "uid": 0, "name": "预览观众",
                                             "text": "今天是我生日", "test": True}))
        self.assertEqual(app.gift_banner.bless.call_count, 3)

    def test_non_birthday_or_other_events_are_ignored(self):
        app = make_app()
        notifier = BirthdayNotifier(app)
        self.assertFalse(notifier.handle({"type": "danmaku", "uid": 10, "name": "路人", "text": "这关卡真难"}))
        self.assertFalse(notifier.handle({"type": "gift", "uid": 11, "name": "老板",
                                          "gift": "小花花", "num": 1, "paid": True}))
        app.gift_banner.bless.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)

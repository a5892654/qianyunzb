"""Offline integration checks for the climbing program."""

import asyncio
import copy
from dataclasses import replace
import math
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer
import cv2
import numpy as np
from PIL import ImageChops

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from climb import (ASCENSION_TIME, BASE_Y, CARRY_POSES, CHAPTERS, CHARGE_TIME, Climb, DEFAULTS, GRAVITY, HEIGHT,
                   LEDGES, MAX_SPEED, MIN_SPEED, ROUND_BREAK, STEP, UFO_TIME, VAULT_TIME)
from climb_character import ClimbCharacter, character_frame_name
from climb_contact import cup_contact
from climb_course import CHECKPOINTS, LANDMARKS, PIXELS_PER_ALTITUDE_METER, SPACE_CHAPTER, SPACE_ENTRY, WATER_Y, Ledge
from climb_sky import ClimbSky, _project
from climb_voice import ClimbPresenter
from climb_weather import WEATHERS
from live_climb import ClimbScene
import config
from bili import _Handler
from blivedm.models.web import GuardBuyMessage, UserToastV2Message
import main


class ClimbTests(unittest.TestCase):
    def setUp(self):
        self.config = {**DEFAULTS, "boat_gift": "测试礼物"}
        self.game = Climb(lambda: self.config)
        self.game.motion_rng.seed(7)

    def tick(self, seconds):
        for _ in range(round(seconds * 60)):
            self.game.advance(1 / 60)

    def test_voice_describes_successive_jumps_before_launch(self):
        self.assertEqual(self.game.take_voice().kind, "opening")
        self.assertIsNone(self.game.take_voice())
        self.assertIsNone(self.game.take_operation_voice())
        self.tick(3)
        first = self.game.take_operation_voice()
        _, landing_x = self.game._target()
        self.assertIn("右上" if landing_x > self.game.x else "左上", first.fact)
        self.assertGreater(self.game.voice_remaining(first), 1.25)
        self.assertEqual(self.game.turns, 1)
        self.assertIsNone(self.game.take_operation_voice())
        self.tick(6.5)
        second = self.game.take_operation_voice()
        self.assertNotEqual(first.fact, second.fact)
        self.assertGreater(self.game.voice_remaining(second), 1.25)
        self.assertEqual(self.game.voice_remaining(first), 0)
        self.assertEqual(self.game.turns, 2)

    def test_forecast_waits_for_the_matching_landing_and_expires_on_reset(self):
        self.config["weather"] = False
        with patch.object(self.game, "_choose_mistake", return_value=None):
            for _ in range(900):
                self.game.advance(0.125)
                if self.game.on_ledge == 20:
                    break
            self.assertEqual(self.game.on_ledge, 20)
            plan = self.game.take_operation_voice()
            self.assertEqual(plan.at_ledge, 21)
            self.assertIsNone(self.game.voice_remaining(plan))
            for _ in range(60):
                self.game.advance(0.125)
                if self.game.on_ledge == plan.at_ledge:
                    break
            self.assertGreater(self.game.voice_remaining(plan), 1.5)
        self.game.reset()
        self.assertEqual(self.game.voice_remaining(plan), 0)

    def test_audience_voice_and_reset(self):
        self.game.take_voice()
        self.assertTrue(self.game.simulate("指路", 0))
        self.assertIn("点亮了灯", self.game.take_voice().fact)
        self.game.set_auto(False)
        self.assertIsNone(self.game.take_voice())
        self.assertIsNone(self.game.take_operation_voice())
        self.game.reset()
        self.game.set_auto(True)
        self.assertEqual(self.game.take_voice().kind, "opening")

    def test_opening_slip_loses_real_height_and_climbing_recovers(self):
        self.game.take_voice()
        self.tick(10)
        self.assertIn("打滑风险", self.game.take_operation_voice().fact)
        self.tick(5)
        self.assertIn("吸盘", self.game.take_voice().fact)
        self.assertEqual(self.game.snapshot()["slips"], 1)
        self.tick(1.25)
        state = self.game.snapshot()
        self.assertEqual((state["standing"], state["record"], state["misses"]), (1, 2, 1))
        self.assertIn("5米", self.game.take_voice().fact)
        self.tick(12)
        state = self.game.snapshot()
        self.assertEqual((state["record"], state["slips"], state["comebacks"]), (3, 1, 1))
        self.assertIn("刷新了最高落脚点", self.game.take_voice().fact)

    def test_audience_guidance_prevents_the_opening_slip(self):
        self.tick(11)
        self.assertTrue(self.game.simulate("指路", 0))
        self.tick(6)
        self.assertEqual(self.game.snapshot()["record"], 3)
        self.assertEqual(self.game.snapshot()["slips"], 0)

    def test_auto_climbs_the_mid_route_without_stalling(self):
        self.assertTrue(self.game.snapshot()["auto"])
        target = CHECKPOINTS[7]
        seen, passed_landmarks = set(), set()
        worst_reposition = 0
        for frame in range(8 * 6 * 3600):
            self.game.advance(0.125)
            worst_reposition = max(worst_reposition, self.game.reposition_attempt)
            if LEDGES[self.game.last_ledge].landmark:
                passed_landmarks.add(self.game.last_ledge)
            if frame % 80 == 0:
                seen.add(self.game.snapshot()["chapter"])
            if self.game.finished or self.game.record_ledge >= target:
                break
        result = self.game.snapshot()
        self.assertGreaterEqual(result["record"], target)
        self.assertGreaterEqual(len(seen), 6)
        self.assertEqual(passed_landmarks, {index for site in LANDMARKS for index in range(site.first, site.last + 1)})
        self.assertGreater(result["turns"], target)
        self.assertGreaterEqual(result["fall"], 20)
        self.assertLessEqual(worst_reposition, 60)

    def test_finished_round_restarts_without_input(self):
        self.game.take_voice()
        self.game.finished = True
        self.game.result_left = ROUND_BREAK
        clock = self.game.run_clock
        self.tick(3)
        self.assertEqual(self.game.snapshot()["clock"], clock)
        self.tick(ROUND_BREAK)
        new_round = self.game.snapshot()
        self.assertEqual(new_round["round"], 2)
        self.assertFalse(new_round["finished"])
        self.assertGreater(new_round["turns"], 0)

    def test_climbing_difficulty_increases_with_each_chapter(self):
        mountains = CHAPTERS[:SPACE_CHAPTER]
        for lower, higher in zip(mountains, mountains[1:]):
            self.assertLess(higher.width[0], lower.width[0])
            self.assertLess(higher.width[1], lower.width[1])
            self.assertGreater(higher.rise[0], lower.rise[0])
            self.assertGreater(higher.slope, lower.slope)
            self.assertGreater(higher.wind + higher.gust, lower.wind + lower.gust)
        ice = next(ledge for ledge in LEDGES if ledge.chapter >= 8 and ledge.material == "snow")
        steady_left, steady_right = ice.landing_bounds(0)
        fast_left, fast_right = ice.landing_bounds(300)
        self.assertLess(fast_right - fast_left, steady_right - steady_left)

    def test_orbit_doubles_the_original_course_and_ufo_lands_on_a_higher_ledge(self):
        self.assertEqual(BASE_Y - LEDGES[-1].y, 2 * (BASE_Y - LEDGES[SPACE_ENTRY - 1].y))
        ledge = LEDGES[SPACE_ENTRY]
        self.game.x = ledge.center
        self.game._land(SPACE_ENTRY, ledge)
        self.game.camera_y = self.game.y - 514
        self.assertFalse(self.game.weather_enabled())
        self.assertTrue(self.game.simulate("ufo", 0))
        target = self.game.ufo.target
        self.tick(1.15)
        state = self.game.snapshot()
        self.assertTrue(state["space"])
        self.assertEqual(state["ufo"]["beam"], 1)
        self.assertLess(state["y"], ledge.y)
        scene = ClimbScene(self.game, config.WEB_DIR)
        with_ufo = scene.render()
        clear = scene._compose({**state, "ufo": None})
        self.assertIsNotNone(ImageChops.difference(with_ufo, clear).crop((100, 100, 800, 480)).getbbox())
        self.tick(UFO_TIME - 1.15 + .1)
        self.assertIsNone(self.game.ufo)
        self.assertEqual(self.game.on_ledge, target)
        self.assertGreater(self.game.record_ledge, SPACE_ENTRY)

    def test_unbound_gifts_show_feedback_and_give_a_takeoff_charge(self):
        item = {"type": "gift", "name": "观众甲", "gift": "小心心", "paid": True,
                "num": 2, "gift_tid": "support-1"}
        self.assertTrue(self.game.on_event(item))
        self.assertFalse(self.game.on_event(item))
        self.assertEqual(self.game.snapshot()["gift_fuel"], 2)
        _, viewer, gift, count, label = self.game.snapshot()["gift_reactions"][0]
        self.assertEqual((viewer, gift, count), ("观众甲", "小心心", 2))
        self.assertIn("能量 +2", label)
        for _ in range(280):
            self.game.advance(STEP)
            if self.game.turns:
                break
        state = self.game.snapshot()
        self.assertEqual(state["jets"], 2)
        self.assertEqual(state["gift_fuel"], 1)
        self.assertIn("gift_trail", state["effects"])

    def test_aid_boat_catches_a_fall_before_the_water(self):
        start = SPACE_ENTRY + 1
        ledge = LEDGES[start]
        self.game.x = ledge.center
        self.game._land(start, ledge)
        self.game.on_ledge = None
        self.game.x, self.game.y, self.game.vy = 22, ledge.y + 173, 240
        self.assertTrue(self.game.simulate("boat", 0))
        self.tick(.1)
        state = self.game.snapshot()
        self.assertTrue(state["boat_riding"])
        self.assertLess(state["y"], BASE_Y)
        self.assertIn("空中接住", state["notice"])
        self.tick(1.6)
        self.assertEqual(self.game.on_ledge, start)

    def test_air_temperature_tracks_current_height_after_a_fall(self):
        self.config["weather"] = False
        self.assertEqual(self.game.snapshot()["temperature_c"], 24)
        self.game.best_y = self.game.y = BASE_Y - 7000 * PIXELS_PER_ALTITUDE_METER
        self.assertEqual(self.game.snapshot()["temperature_c"], -21.5)
        self.game.y = BASE_Y - 1000 * PIXELS_PER_ALTITUDE_METER
        state = self.game.snapshot()
        self.assertEqual(state["temperature_c"], 17.5)
        self.assertEqual(state["best"], 7000)

    def test_3d_scenery_has_depth_parallax_inside_the_same_zone(self):
        points = np.array(((0, 18, 3), (0, 110, 3)), dtype=np.float32)
        low, _ = _project(points, 0, 8)
        high, _ = _project(points, 0, 12)
        side, _ = _project(points, 4, 8)
        descent = high[:, 1] - low[:, 1]
        self.assertGreater(descent[1], 0)
        self.assertGreater(descent[0], descent[1] * 2)
        self.assertGreater(low[0, 0] - side[0, 0], low[1, 0] - side[1, 0])

        with (patch("climb_sky.Image.open", side_effect=AssertionError("unexpected image backdrop")),
              patch("climb_sky.np.load", wraps=np.load) as load):
            sky = ClimbSky(Path(config.WEB_DIR) / "assets" / "climb" / "terrain", prefer_gpu=False)
            dock = sky.render(0, 0, 0)
            climbed = sky.render(0, -40 * PIXELS_PER_ALTITUDE_METER, 0)
            summit = sky.render(0, LEDGES[-1].y - BASE_Y, 0)
            load.assert_called_once()
            self.assertEqual(load.call_args.args[0].name, "world.npz")
        self.assertIsNotNone(ImageChops.difference(dock, climbed).getbbox())
        self.assertIsNotNone(ImageChops.difference(climbed, summit).getbbox())
        self.assertIsNone(ImageChops.difference(dock, sky.render(0, 0, 0)).getbbox())

    def test_weather_rotates_after_the_intro_and_announces_its_effect(self):
        self.game.take_voice()
        for _ in range(60 * 150):
            self.game.advance(1 / 60)
            if self.game.snapshot()["weather"]["kind"] != "clear":
                break
        state = self.game.snapshot()
        self.assertTrue(state["weather"]["enabled"])
        self.assertNotEqual(state["weather"]["kind"], "clear")
        self.assertGreater(state["weather"]["since"], 0)
        cue = self.game.take_voice()
        self.assertIn(cue.fact, {weather.fact for weather in WEATHERS.values()})

    def test_weather_switch_changes_wind_and_disabled_weather_stays_clear(self):
        scenarios = {}
        for kind in ("head", "tail"):
            game = Climb(lambda: DEFAULTS)
            game.take_voice()
            game.set_weather(kind)
            first = game.snapshot()
            self.assertEqual(first["weather"]["prev"], "clear")
            self.assertLess(first["weather"]["mix"], 1)
            for _ in range(60 * 3):
                game.advance(1 / 60)
            scenarios[kind] = game.snapshot()
            self.assertEqual(scenarios[kind]["weather"]["mix"], 1)
        self.assertLess(scenarios["head"]["wind"] * scenarios["head"]["facing"], 0)
        self.assertGreater(scenarios["tail"]["wind"] * scenarios["tail"]["facing"], 0)
        self.assertEqual(scenarios["head"]["weather"]["kind"], "head")
        self.assertEqual(scenarios["tail"]["weather"]["kind"], "tail")
        self.config["weather"] = False
        self.game.set_weather("storm")
        state = self.game.snapshot()
        self.assertFalse(state["weather"]["enabled"])
        self.assertEqual(state["weather"]["kind"], "clear")

    def test_storm_adds_launch_slips(self):
        self.game.weather = replace(WEATHERS["storm"], slip=1.0)
        self.game.weather_until = 10 ** 9
        self.game.weather_until_clock = 10 ** 9
        while self.game.turns < 2:
            self.game.advance(1 / 60)
        self.assertGreater(self.game.snapshot()["slips"], 0)

    def test_fog_drifts_the_launch_sideways(self):
        clear, fog = Climb(lambda: DEFAULTS), Climb(lambda: DEFAULTS)
        for game in (clear, fog):
            game.take_voice()
            for _ in range(57):
                game.advance(1 / 60)
            self.assertIsNotNone(game.brace)
            game.flight_target = LEDGES[1]
        fog.set_weather("fog")
        shot = ((0.5, -0.866), 0.8, CARRY_POSES[0])
        clear._launch(*shot)
        fog._launch(*shot)
        self.assertNotEqual(fog.vx, clear.vx)

    def test_course_uses_distinct_transfer_lengths_and_ledge_shapes(self):
        profiles = {}
        for lower, upper in zip(LEDGES[4:SPACE_ENTRY - 1], LEDGES[5:SPACE_ENTRY]):
            profiles.setdefault(upper.terrain, []).append((abs(upper.center - lower.center), upper.width))
        self.assertEqual(len(profiles), 5)
        tight = profiles["贴壁窄台"]
        cross = profiles["断崖横沟"]
        self.assertLess(sum(gap for gap, _ in tight) / len(tight) + 50,
                        sum(gap for gap, _ in cross) / len(cross))
        self.assertLess(sum(width for _, width in tight) / len(tight),
                        sum(width for _, width in profiles["长台转角"]) / len(profiles["长台转角"]))

    def test_remaining_landmark_surfaces_are_solid(self):
        for site in LANDMARKS:
            for index in range(site.first, site.last + 1):
                ledge = LEDGES[index]
                x, y = ledge.center, ledge.y
                hit = cup_contact((x, y - 45), (x, y + 12))
                self.assertIs(hit.ledge, ledge)
                self.assertLess(hit.ny, -0.9)
                below = ledge.underside(y)
                underside = cup_contact((x, below + 40), (x, below - 7))
                self.assertIs(underside.ledge, ledge)
                self.assertGreater(underside.ny, 0.9)

    def test_house_roof_and_lower_wall_are_solid(self):
        house = LEDGES[1]
        self.assertEqual(house.model, "weigh_house")
        y = house.y + 175
        self.assertLess(y, house.underside(house.y))
        roof = cup_contact((house.center, house.y - 32), (house.center, house.y + 8))
        self.assertIs(roof.ledge, house)
        self.assertLess(roof.ny, -0.99)
        wall = cup_contact((house.x - 32, y), (house.x + 8, y))
        self.assertIs(wall.ledge, house)
        self.assertLess(wall.nx, -0.99)
        self.game.x, self.game.y, self.game.vx = house.x + 12, y + 31, 180
        self.game._rock_impact(house.x - 12, self.game.y)
        self.assertLess(self.game.vx, 0)
        self.assertLess(self.game.x, house.x + 7)

    def test_new_follower_fires_an_enduring_nitro_burst(self):
        follow = {"type": "follow", "uid": 7, "name": "新观众小满", "room_id": 9}
        self.assertTrue(self.game.on_event(follow))
        state = self.game.snapshot()
        self.assertIsNone(state["standing"])
        self.assertGreater(state["nitro"], 2.5)
        self.assertEqual(state["turns"], 1)
        self.assertIn("新观众小满", state["notice"])
        self.assertIn("氮气", state["notice"])
        self.tick(0.35)
        self.assertLess(self.game.snapshot()["y"], BASE_Y - 100)
        self.assertGreater(self.game.snapshot()["height"], 0)
        self.assertFalse(self.game.on_event(follow))
        self.tick(2)
        self.assertGreater(self.game.snapshot()["nitro"], 0)
        self.tick(1)
        self.assertEqual(self.game.snapshot()["nitro"], 0)
        self.game.reset()
        self.assertLessEqual(self.game.snapshot()["nitro"], 0)
        self.assertFalse(self.game.on_event(follow))

    def test_follower_nitro_also_lifts_an_airborne_climber(self):
        baseline = Climb(lambda: DEFAULTS)
        for game, followed in ((self.game, True), (baseline, False)):
            game.take_voice()
            while game.snapshot()["standing"] is not None:
                game.advance(1 / 60)
            for _ in range(24):
                game.advance(1 / 60)
            self.assertIsNone(game.snapshot()["standing"])
            if followed:
                self.assertTrue(game.on_event({"type": "follow", "uid": 8, "name": "观众小夏"}))
        for _ in range(30):
            self.game.advance(1 / 60)
            baseline.advance(1 / 60)
        nitro = self.game.snapshot()
        normal = baseline.snapshot()
        self.assertIsNone(normal["standing"])
        self.assertLess(nitro["y"], normal["y"] - 60)

    def test_guard_flight_cancels_sabotage_and_lands_on_the_actual_summit(self):
        self.game.simulate("torpedo", 0)
        self.tick(0.12)
        self.assertTrue(self.game.on_event({"type": "guard", "room_id": 8, "uid": 42, "level": 3, "name": "观众甲"}))
        self.assertNotIn("torpedo", self.game.effects)
        self.assertFalse(self.game.simulate("torpedo", 1))
        self.assertFalse(self.game.simulate("rocket", 1))
        self.assertEqual(self.game.snapshot()["ascension"]["stage"], "takeoff")
        self.tick(2.5)
        during = self.game.snapshot()
        self.assertEqual(during["ascension"]["stage"], "cruise")
        self.assertGreater(during["height"], 400)
        self.assertIsNone(during["standing"])
        self.assertFalse(during["finished"])
        scene = ClimbScene(self.game, config.WEB_DIR)
        cruise_frame = scene.render()
        self.assertEqual(cruise_frame.size, (1280, 720))
        self.tick(5)
        self.assertEqual(self.game.snapshot()["ascension"]["stage"], "approach")
        self.tick(ASCENSION_TIME - 7.5 + 0.12)
        finished = self.game.snapshot()
        self.assertEqual(finished["ascension"]["stage"], "arrived")
        self.assertIsNotNone(ImageChops.difference(scene.render(), cruise_frame).getbbox())
        self.assertTrue(finished["finished"])
        self.assertEqual(finished["standing"], len(LEDGES) - 1)
        self.assertEqual(finished["record"], len(LEDGES) - 1)
        self.assertEqual(finished["result_left"], ROUND_BREAK)
        self.tick(ROUND_BREAK + 0.15)
        self.assertEqual(self.game.round_number, 2)
        self.assertIsNone(self.game.snapshot()["ascension"])

    def test_both_guard_notifications_coalesce_and_other_supporters_join(self):
        handler = _Handler(self.game.on_event)
        client = SimpleNamespace(room_id=7)
        handler._on_buy_guard(client, GuardBuyMessage(uid=21, username="舰长甲", guard_level=3))
        self.tick(0.5)
        handler._on_user_toast_v2(client, UserToastV2Message(uid=21, username="舰长甲", guard_level=3))
        handler._on_user_toast_v2(client, UserToastV2Message(uid=22, username="提督乙", guard_level=2))
        handler._on_buy_guard(client, GuardBuyMessage(uid=23, username="总督丙", guard_level=1))
        flight = self.game.snapshot()["ascension"]
        self.assertAlmostEqual(flight["elapsed"], 0.5)
        self.assertEqual(flight["supporters"], (("舰长甲", "舰长"), ("提督乙", "提督"), ("总督丙", "总督")))

    def test_the_suction_cup_stays_fixed_as_the_grip_pivots(self):
        self.tick(5.9)
        start = self.game.snapshot()["rod"]
        self.tick(0.55)
        end = self.game.snapshot()["rod"]
        self.assertTrue(start[4] and end[4])
        self.assertEqual(start[2:4], end[2:4])
        self.assertNotEqual(start[:2], end[:2])
        for rod in (start, end):
            self.assertAlmostEqual((rod[0] - rod[2]) ** 2 + (rod[1] - rod[3]) ** 2,
                                   (start[0] - start[2]) ** 2 + (start[1] - start[3]) ** 2)

    def test_cup_sweeps_into_top_wall_and_overhang(self):
        rock = Ledge(100, 200, 160, 100)
        cases = [((160, 160), (160, 230), (0, -1)),
                 ((40, 230), (220, 230), (-1, 0)),
                 ((180, 305), (180, 230), (0, 1))]
        for start, end, normal in cases:
            hit = cup_contact(start, end, nearby=(rock,))
            self.assertIsNotNone(hit)
            self.assertEqual((hit.nx, hit.ny), normal)
            self.assertIsNone(cup_contact(hit.point, start, nearby=(rock,)))

    def test_releasing_without_rod_contact_does_not_launch(self):
        self.game._launch((0.5, -0.866), 0.8, CARRY_POSES[0])
        self.assertEqual(self.game.snapshot()["turns"], 0)
        self.assertEqual(self.game.snapshot()["standing"], 0)

    def test_release_speed_uses_elapsed_charge_and_changes_landing(self):
        outcomes = {}
        for mistake in (None, "overshoot", "undershoot"):
            with self.subTest(mistake=mistake):
                self.game.reset()
                self.game.motion_rng.seed(7)
                self.config["weather"] = False
                with patch.object(self.game, "_choose_mistake", return_value=mistake):
                    for _ in range(360):
                        charging_since = self.game.charge_at
                        self.game.advance(STEP)
                        if self.game.turns:
                            break
                elapsed = self.game.run_clock - charging_since
                speed = math.hypot(self.game.vx, self.game.vy - GRAVITY * STEP)
                self.assertAlmostEqual(speed, MIN_SPEED + (MAX_SPEED - MIN_SPEED) * elapsed / CHARGE_TIME)
                self.tick(1.6)
                self.assertEqual(self.game.on_ledge, 1)
                outcomes[mistake] = elapsed, self.game.x
        for index in (0, 1):
            self.assertLess(outcomes["undershoot"][index], outcomes[None][index])
            self.assertLess(outcomes[None][index], outcomes["overshoot"][index])

    def test_walking_past_platform_departure_loses_support(self):
        with patch.object(self.game, "_choose_mistake", return_value="walk"):
            for _ in range(360):
                self.game.advance(STEP)
                if self.game.on_ledge is None:
                    break
        self.assertIsNone(self.game.on_ledge)
        self.assertEqual(self.game.turns, 0)
        self.assertGreater(self.game.x, LEDGES[0].right)
        self.assertGreater(self.game.y, LEDGES[0].surface(self.game.x))
        self.assertIn("挪步走过头", self.game.snapshot()["notice"])

    def test_edge_landing_wobbles_and_falls_before_counting_as_progress(self):
        with patch.object(self.game, "_choose_mistake", return_value="edge"):
            for _ in range(440):
                self.game.advance(STEP)
                if self.game.edge_balance:
                    break
        self.assertIsNotNone(self.game.edge_balance)
        self.assertEqual(self.game.on_ledge, 1)
        self.assertEqual(self.game.record_ledge, 0)
        self.tick(0.23)
        self.assertNotEqual(self.game.snapshot()["rotation"], 0)
        self.tick(0.33)
        self.assertIsNone(self.game.on_ledge)
        self.assertLess(self.game.x, LEDGES[1].x)
        self.assertIn("边缘没站稳", self.game.snapshot()["notice"])

    def test_auto_vault_rotates_around_a_fixed_upper_platform_anchor(self):
        self.config["weather"] = False
        for _ in range(8 * 360):
            self.game.advance(0.125)
            if self.game.vault:
                break
        self.assertIsNotNone(self.game.vault)
        vault = self.game.vault
        target = LEDGES.index(vault.hit.ledge)
        first = self.game.snapshot()
        self.assertEqual(first["rod"][2:], (*vault.hit.point, True))
        self.assertLess((first["x"] - vault.hit.x) * vault.side, 0)
        while self.game.run_clock < vault.start + VAULT_TIME / 2:
            self.game.advance(STEP)
        mid = self.game.snapshot()
        self.assertEqual(mid["rod"][2:], first["rod"][2:])
        self.assertGreater(abs(mid["rotation"]), 2.8)
        self.assertEqual(character_frame_name(mid), "tuck")
        for _ in range(16):
            self.game.advance(0.125)
            if self.game.on_ledge is not None:
                break
        self.assertEqual(self.game.on_ledge, target)
        self.assertGreater((self.game.x - vault.hit.x) * vault.side, 0)

    def test_game_character_animates_through_a_real_jump(self):
        character = ClimbCharacter(Path(config.WEB_DIR) / "assets" / "climb")
        frames = {}
        for _ in range(4 * 120):
            self.game.advance(STEP)
            state = self.game.snapshot()
            phase, _ = state["animation"]
            frames.setdefault(phase, set()).add(character_frame_name(state))
            self.assertIsNotNone(character.frame(state).image.getbbox())
        self.assertGreaterEqual(len(frames["charge"]), 3)
        self.assertGreaterEqual(len(frames["launch"]), 3)
        self.assertGreaterEqual(len(frames["land"]), 3)
        right = character.frames["charge", 1]
        left = character.frames["charge", -1]
        self.assertEqual(right.cuffs[0], (-left.cuffs[0][0], left.cuffs[0][1]))

    def test_rod_hits_wall_before_the_basin_and_transfers_force(self):
        ledge = LEDGES[1]
        self.game.on_ledge = None
        self.game.x, self.game.y = ledge.x - 115, ledge.y + 78
        self.game.vx = 140
        self.game.flight_steps = 60
        self.game.release_angle = 0
        self.game.rod_length = 150
        self.game.carry_pose = (0, 1)
        self.game.cup_at = (ledge.x - 35, ledge.y + 37)
        self.game._air_rod()
        state = self.game.snapshot()
        self.assertEqual(state["rod_normal"], (-1, 0))
        self.assertLess(state["rod"][2], ledge.x)
        self.assertLess(state["vx"], 140)
        self.assertEqual(state["rod_hits"], 1)

    def test_edge_grab_holds_world_position_while_body_swings_up(self):
        ledge = LEDGES[1]
        self.game.on_ledge = None
        self.game.flight_target = ledge
        self.game.x, self.game.y = ledge.x - 66, ledge.y + 45
        self.game.flight_steps = 65
        self.game.cup_at = (ledge.x - 20, ledge.y - 20)
        self.game._boost(1, -0.5)
        first = self.game.snapshot()
        self.assertIsNone(first["standing"])
        self.assertTrue(first["rod"][4])
        self.tick(0.25)
        mid = self.game.snapshot()
        self.assertIsNone(mid["standing"])
        self.assertEqual(first["rod"][2:4], mid["rod"][2:4])
        self.assertNotEqual(first["y"], mid["y"])
        self.tick(0.4)
        self.assertEqual(self.game.snapshot()["standing"], 1)

    def test_pause_freezes_the_airborne_position(self):
        self.tick(2.1)
        self.assertIsNone(self.game.snapshot()["standing"])
        self.game.set_auto(False)
        position = self.game.snapshot()
        self.tick(2)
        self.assertEqual(self.game.snapshot(), position)
        self.game.set_auto(True)
        self.tick(1)
        self.assertGreater(self.game.snapshot()["record"], 0)

    def test_audience_cooldowns_and_distinct_viewers(self):
        self.assertTrue(self.game.on_event({"type": "danmaku", "text": "指路", "uid": 1}))
        self.assertIn("guidance", self.game.snapshot()["effects"])
        for uid in (1, 1, 2):
            self.game.on_event({"type": "danmaku", "text": "接住", "uid": uid})
        self.assertEqual(self.game.snapshot()["votes"]["接住"], (2, 3))
        self.game.on_event({"type": "danmaku", "text": "接住", "uid": 3})
        self.assertIn("net", self.game.snapshot()["effects"])
        for uid in (3, 4):
            self.game.on_event({"type": "danmaku", "text": "打气", "uid": uid})
        self.tick(2.0)
        self.assertEqual(self.game.snapshot()["jets"], 2)
        self.tick(16)
        self.assertNotIn("net", self.game.snapshot()["effects"])

    def test_paid_deduplicated_boat_recovers_last_rock(self):
        gift = {"type": "gift", "gift": "测试礼物", "paid": True, "gift_tid": "xy", "name": "观众甲"}
        self.assertFalse(self.game.on_event({**gift, "paid": False}))
        self.assertTrue(self.game.on_event(gift))
        self.assertFalse(self.game.on_event(gift))
        self.game.last_ledge = 2
        self.game.on_ledge = None
        self.game.x, self.game.y = 609, BASE_Y + 200
        self.tick(0.15)
        self.assertTrue(self.game.snapshot()["boat_riding"])
        self.tick(2.5)
        self.assertEqual(self.game.snapshot()["standing"], 2)
        self.assertNotIn("boat", self.game.snapshot()["effects"])
        self.assertFalse(self.game.on_event(gift))

    def test_falling_from_a_higher_area_can_reach_the_bottom_platform(self):
        checkpoint = CHECKPOINTS[1]
        start = checkpoint + 8
        self.game.checkpoint = checkpoint
        self.game.record_ledge = self.game.last_ledge = start
        self.game.on_ledge = None
        self.game.flight_target = LEDGES[start + 1]
        self.game.x, self.game.y, self.game.vy = 22, LEDGES[start].y, 100
        self.game.facing = -1
        self.game.camera_y = self.game.y - 548
        self.tick(3)
        mid = self.game.snapshot()
        self.assertLess(mid["y"] - mid["camera"][1], HEIGHT)
        self.assertFalse(mid["recovering"])
        self.assertLess(mid["y"], BASE_Y)
        self.tick(4.2)
        bottom = self.game.snapshot()
        self.assertEqual((bottom["zone"], bottom["standing"], bottom["record"]), ("旧船坞", 0, start))
        self.assertGreater(bottom["fall"], 600)

    def test_water_restarts_from_bottom_even_after_reaching_a_high_area(self):
        start = CHECKPOINTS[2]
        self.game.record_ledge = self.game.last_ledge = self.game.checkpoint = start
        self.game.on_ledge = None
        self.game.flight_target = LEDGES[start + 1]
        self.game.x, self.game.y, self.game.vy = 620, WATER_Y - 5, 250
        self.game.take_voice()
        self.tick(0.1)
        splash = self.game.snapshot()
        self.assertTrue(splash["recovering"])
        self.assertEqual((splash["y"], splash["zone"]), (WATER_Y, "旧船坞"))
        self.assertIn("最底层", self.game.take_voice().fact)
        self.tick(1.5)
        bottom = self.game.snapshot()
        self.assertEqual((bottom["standing"], bottom["record"]), (0, start))

    def test_paid_oil_gift_reduces_launch_lift_once(self):
        self.config["oil_gift"] = "测试抹油"
        gift = {"type": "gift", "gift": "测试抹油", "paid": True, "gift_tid": "oil-1", "name": "观众甲"}
        self.assertFalse(self.game.on_event({**gift, "paid": False}))
        self.assertTrue(self.game.on_event(gift))
        baseline = Climb(lambda: DEFAULTS)
        for _ in range(120):
            self.game.advance(1 / 60)
            baseline.advance(1 / 60)
        state = self.game.snapshot()
        self.assertEqual((state["turns"], state["slips"]), (1, 1))
        self.assertGreater(state["vy"], baseline.snapshot()["vy"] + 100)
        self.assertIn("观众甲", state["notice"])
        self.assertNotIn("oil", state["effects"])
        self.assertFalse(self.game.on_event(gift))

    def test_fish_torpedo_flies_then_knocks_climber_off_the_dock(self):
        self.config.update(torpedo_gift="测试鱼雷", weather=False)
        event = {"type": "gift", "gift": "测试鱼雷", "paid": True,
                 "gift_tid": "fish-1", "name": "观众甲"}
        self.assertTrue(self.game.on_event(event))
        self.assertFalse(self.game.on_event(event))
        self.assertFalse(self.game.simulate("torpedo", 0))
        start = self.game.snapshot()["effects"]["torpedo"]["x"]
        self.tick(0.16)
        state = self.game.snapshot()
        self.assertEqual(state["standing"], 0)
        self.assertGreater(state["effects"]["torpedo"]["x"], start)
        self.tick(0.25)
        state = self.game.snapshot()
        self.assertIsNone(state["standing"])
        self.assertNotIn("torpedo", state["effects"])
        self.assertIn("torpedo_blast", state["effects"])
        self.assertIn("从台上炸飞", state["notice"])
        self.assertEqual(state["animation"][0], "blast")
        scene = ClimbScene(self.game, config.WEB_DIR)
        self.assertEqual(scene.render().size, (1280, 720))
        self.tick(0.51)
        self.assertGreater(self.game.x, LEDGES[0].right)
        self.assertIsNone(self.game.on_ledge)

    def test_ink_changes_one_launch_and_guidance_reduces_the_error(self):
        baseline = Climb(lambda: {"weather": False})
        guided = Climb(lambda: {"weather": False})
        self.config["weather"] = False
        self.assertTrue(self.game.simulate("ink", 0))
        self.assertFalse(self.game.simulate("ink", 1))
        self.assertTrue(guided.simulate("ink", 0))
        self.assertTrue(guided.simulate("指路", 0))
        for _ in range(240):
            for game in (self.game, baseline, guided):
                game.advance(STEP)
        state = self.game.snapshot()
        self.assertEqual(state["turns"], 1)
        self.assertNotIn("ink", state["effects"])
        self.assertIn("ink_cloud", state["effects"])
        self.assertLess(state["vx"] + 100, baseline.vx)
        self.assertGreater(guided.vx, state["vx"] + 80)
        scene = ClimbScene(self.game, config.WEB_DIR)
        self.assertEqual(scene.render().size, (1280, 720))
        self.tick(2)
        self.assertNotIn("ink_cloud", self.game.effects)

    def test_rocket_gift_launches_a_strong_boost(self):
        self.config["rocket_gift"] = "测试火箭"
        gift = {"type": "gift", "gift": "测试火箭", "paid": True, "gift_tid": "rocket-1", "name": "观众丙"}
        self.assertFalse(self.game.on_event({**gift, "paid": False}))
        self.assertTrue(self.game.on_event(gift))
        state = self.game.snapshot()
        self.assertGreater(state["rocket"], 0)
        self.assertIsNone(state["standing"])
        self.assertEqual(state["turns"], 1)
        self.assertIn("观众丙", state["notice"])
        self.tick(0.4)
        self.assertGreater(self.game.snapshot()["height"], 3)
        self.assertFalse(self.game.on_event(gift))

    def test_magnet_gift_stops_slips_and_spends_one_charge_per_jump(self):
        game = Climb(lambda: {**DEFAULTS, "magnet_gift": "测试磁铁"})
        gift = {"type": "gift", "gift": "测试磁铁", "paid": True, "gift_tid": "magnet-1", "name": "观众丁"}
        self.assertTrue(game.on_event(gift))
        self.assertEqual(game.snapshot()["effects"]["magnet"]["jumps"], 3)
        game.last_ledge = game.record_ledge = game.on_ledge = 2
        ledge = LEDGES[2]
        game.x, game.y = ledge.center, ledge.surface(ledge.center)
        game.landed_at = game.run_clock - 2
        game.auto_at = game.run_clock + 0.7
        for _ in range(300):
            game.advance(1 / 60)
            if game.turns:
                break
        state = game.snapshot()
        self.assertEqual(state["turns"], 1)
        self.assertEqual(state["slips"], 0)
        self.assertEqual(state["effects"]["magnet"]["jumps"], 2)
        self.assertTrue(game.magnet_flight)

    def test_magnet_flight_hooks_a_lower_rim_instead_of_falling(self):
        ledge = LEDGES[1]
        self.game.on_ledge = None
        self.game.magnet_flight = True
        self.game.replan = True
        self.game.x, self.game.y = ledge.right - 80, ledge.y - 30
        self.game.vx, self.game.vy = 0, 100
        self.game.cup_at = (self.game.x, self.game.y - 30)
        self.assertTrue(self.game._fall_catch())
        self.assertIsNotNone(self.game.rim_grab)

    def test_feather_gift_returns_the_faller_to_the_record_ledge(self):
        self.config["feather_gift"] = "测试羽毛"
        gift = {"type": "gift", "gift": "测试羽毛", "paid": True, "gift_tid": "feather-1", "name": "观众戊"}
        self.assertTrue(self.game.on_event(gift))
        self.assertIn("feather", self.game.snapshot()["effects"])
        self.game.record_ledge = self.game.last_ledge = 5
        self.game.checkpoint = 0
        self.game.on_ledge = None
        self.game.flight_target = LEDGES[6]
        self.game.x, self.game.y, self.game.vy = 620, WATER_Y - 5, 250
        self.game.take_voice()
        self.tick(0.1)
        self.assertTrue(self.game.snapshot()["recovering"])
        self.assertNotIn("feather", self.game.snapshot()["effects"])
        self.assertIn("金羽毛", self.game.take_voice().fact)
        self.tick(1.5)
        self.assertEqual(self.game.snapshot()["standing"], 5)

    def test_sabotage_takes_turns_and_wind_pushes_against_launch(self):
        self.config["squall_gift"] = "测试逆风"
        gift = {"type": "gift", "gift": "测试逆风", "paid": True, "gift_tid": "wind-1", "name": "观众乙"}
        self.assertTrue(self.game.on_event(gift))
        self.assertTrue(self.game.simulate("oil", 0))
        self.assertFalse(self.game.simulate("oil", 1))
        self.game.reset()
        self.tick(2.5)
        windy = self.game.snapshot()
        self.assertLess(windy["gust"], 0)
        self.assertLess(windy["vx"], 250)
        self.assertIn("观众乙", windy["notice"])
        self.assertEqual(windy["slips"], 0)
        self.assertIn("oil", windy["effects"])
        self.assertNotIn("squall", windy["effects"])
        self.tick(7.5)
        state = self.game.snapshot()
        self.assertEqual((state["turns"], state["slips"], state["gust"]), (2, 1, 0))
        self.assertNotIn("oil", state["effects"])

    def test_step_creates_reachable_platform_on_launch(self):
        self.assertTrue(self.game.simulate("step", 0))
        self.assertNotIn("ledge", self.game.snapshot()["effects"]["step"])
        self.tick(2.3)
        ledge = self.game.snapshot()["effects"]["step"]["ledge"]
        self.assertGreater(ledge.y, LEDGES[1].y)
        self.assertLess(ledge.y, BASE_Y)
        self.tick(1.2)
        self.assertTrue(self.game.snapshot()["effects"]["step"]["used"])
        self.tick(10)
        self.assertGreater(self.game.snapshot()["record"], 0)


class GiftContextTests(unittest.TestCase):
    @staticmethod
    def app(settings, climb=True):
        fake = SimpleNamespace(cfg={"climb": settings, "rice_counter": {}})
        fake._is_climb = lambda: climb
        fake.climb_gift_context = main.App.climb_gift_context.__get__(fake, SimpleNamespace)
        return fake

    def test_gift_question_uses_current_bindings(self):
        text = main.App.live_context(self.app({**DEFAULTS, "boat_gift": "测试礼物"}), "测试礼物有什么用")
        self.assertIn("测试礼物 → 打捞艇", text)
        self.assertIn("暂未绑定", text)
        self.assertNotIn("心动卡", text)

    def test_gift_table_needs_climb_and_a_question(self):
        settings = {**DEFAULTS, "torpedo_gift": "测试鱼雷"}
        other = main.App.live_context(self.app(settings, climb=False), "测试鱼雷是干嘛的")
        idle = main.App.live_context(self.app(settings), "今天风好大")
        asked = main.App.live_context(self.app(settings), "测试鱼雷是干嘛的")
        self.assertEqual((other, idle), ("", ""))
        self.assertIn("测试鱼雷 → 鱼雷", asked)


class RoutesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        brain_patch = patch("climb_voice.Brain")
        self.brain = brain_patch.start().return_value
        self.addCleanup(brain_patch.stop)
        self.brain.ai = AsyncMock(return_value=("这盆真要爬上山，今天我就给它封个冠军。", "开心"))
        self.brain.close = AsyncMock()
        app = self.app = object.__new__(main.App)
        app.cfg = copy.deepcopy(config.DEFAULTS)
        app.cfg["game"]["active"] = "climb"
        app.dt = app.dt_task = None
        app.climb = Climb(lambda: app.cfg["climb"])
        app.climb_scene = ClimbScene(app.climb, config.WEB_DIR)
        app.rice_gift = Mock()
        app.pipe = Mock(paused=False)
        app.pipe.current = None
        app.pipe.pending_replies = set()
        app.pipe.tts_ready = asyncio.Event()
        app.pipe.tts_ready.set()
        app.engine_ready = asyncio.Event()
        app.engine_ready.set()
        app.engine_idle = app._engine_booting = False
        app.push = Mock()
        app.game = Mock()
        app.broadcast = main.Broadcast(app)
        app.broadcast.capture.start_program = Mock()
        app.broadcast.prepare_overlay = AsyncMock()
        self.client = TestClient(TestServer(main.build_web(app)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_native_program_and_status(self):
        result = await self.client.post("/api/broadcast/preview", json={"audio_device": 0},
                                        headers={"X-BVB": "1"})
        self.assertTrue((await result.json())["program"])
        source, device = self.app.broadcast.capture.start_program.call_args.args
        self.assertEqual(device, 0)
        self.assertEqual(source().shape, (1080, 1920, 4))
        status = await (await self.client.get("/api/dtgame/status")).json()
        self.assertEqual(status["game_kind"], "climb")
        self.assertTrue(status["running"])
        state = await (await self.client.get("/api/climb/state")).json()
        self.assertEqual(state["temperature_c"], 24)

    async def test_control_can_preview_the_guard_ascension(self):
        page = await self.client.get("/climb")
        self.assertIn('value="ascension"', await page.text())
        origin = str(self.client.make_url("/")).rstrip("/")
        socket = await self.client.ws_connect("/api/climb/control", origin=origin)
        try:
            await socket.send_json({"action": "simulate", "label": "ascension", "viewer": 0})
            async with asyncio.timeout(2):
                while True:
                    state = await (await self.client.get("/api/climb/state")).json()
                    if state["ascension"]:
                        break
                    await asyncio.sleep(0.02)
            self.assertEqual(state["ascension"]["stage"], "takeoff")
            self.assertEqual(state["ascension"]["supporters"], [["试播观众", "舰长"]])
        finally:
            await socket.close()

    async def test_controller_and_audience_share_one_scene(self):
        origin = str(self.client.make_url("/")).rstrip("/")
        socket = await self.client.ws_connect("/api/climb/control", origin=origin)
        stream = await self.client.get("/api/climb/stream.mjpg")
        try:
            self.assertIn(b"--frame", await stream.content.readuntil(b"\r\n"))
            self.app.on_event({"type": "danmaku", "uid": 3, "text": "指路"})
            self.assertIn("guidance", self.app.climb.snapshot()["effects"])
            await socket.send_json({"action": "weather", "kind": "fog"})
            await asyncio.sleep(0.05)
            self.assertEqual(self.app.climb.snapshot()["weather"]["kind"], "fog")
            self.app.on_event({"type": "follow", "uid": 9, "name": "新观众"})
            self.assertGreater(self.app.climb.snapshot()["nitro"], 0)
            for _ in range(45):
                state = self.app.climb.snapshot()
                if state["height"] > 0 and state["turns"] > 0:
                    break
                await asyncio.sleep(0.07)
            self.assertGreater(self.app.climb.snapshot()["height"], 0)
            self.assertEqual(self.app.climb.snapshot()["turns"], 1)
        finally:
            stream.close()
            await socket.close()

    async def test_browser_source_overlays_the_avatar_without_native_preview(self):
        self.app.cfg['live2d'].update(enabled=True, overlay_in_broadcast=True, model_file='model.model3.json')
        self.app.cfg['climb'].update(avatar_enabled=True, avatar_x=0.5, avatar_y=0.5)
        broadcast = self.app.broadcast
        layer = np.full((60, 60, 4), (230, 20, 232, 255), np.uint8)
        broadcast.overlay = Mock()
        broadcast.overlay.frame.return_value = layer
        broadcast._overlay_model = broadcast._model_key()
        self.assertFalse(broadcast.capture.previewing)
        stream = await self.client.get('/api/climb/stream.mjpg')

        async def center_pixel():
            marker = await stream.content.readuntil(b'\r\n')
            self.assertEqual(marker.strip(), b'--frame')
            await stream.content.readuntil(b'\r\n')
            length = int((await stream.content.readuntil(b'\r\n')).split(b':')[1])
            self.assertEqual(await stream.content.readexactly(2), b'\r\n')
            data = await stream.content.readexactly(length)
            self.assertEqual(await stream.content.readexactly(2), b'\r\n')
            frame = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
            return frame[frame.shape[0] // 2, frame.shape[1] // 2]

        try:
            np.testing.assert_allclose(await center_pixel(), layer[0, 0, :3], atol=8)
            self.app.cfg['climb']['avatar_enabled'] = False
            async with asyncio.timeout(3):
                while np.allclose(await center_pixel(), layer[0, 0, :3], atol=8):
                    pass
        finally:
            stream.close()

    async def test_voice_waits_for_engine_without_stalling_the_scene(self):
        self.app.engine_ready.clear()
        self.app.engine_idle = True

        async def warmup():
            self.app.engine_idle = False
            self.app._engine_booting = True

        self.app.start_engine_for_live = AsyncMock(side_effect=warmup)
        self.app.broadcast.capture.previewing = True
        await asyncio.sleep(0.15)
        self.assertGreater(self.app.climb.snapshot()["clock"], 0)
        self.app.start_engine_for_live.assert_awaited_once()
        self.app.pipe.narrate_fresh.assert_not_called()
        state = await (await self.client.get("/api/climb/state")).json()
        self.assertTrue(state["warming_up"])
        self.app._engine_booting = False
        self.app.engine_ready.set()
        await asyncio.sleep(0.1)
        self.app.pipe.narrate_fresh.assert_called_once()
        self.assertIn("给它封个冠军", self.app.pipe.narrate_fresh.call_args.args[0])
        cfg, prompt = self.brain.ai.await_args.args
        self.assertIn("卢本伟", cfg["ai"]["persona"])
        self.assertIn("靠吸盘杆爬上山顶", prompt)

    async def test_repeated_generated_line_does_not_enter_voice_queue(self):
        presenter = ClimbPresenter(self.app)
        self.addAsyncCleanup(presenter.close)
        cue = self.app.climb.take_voice()
        presenter.recent.append("这盆到山顶就封冠军。")
        result = asyncio.get_running_loop().create_future()
        result.set_result(("这盆到山顶就封冠军！", "开心"))
        presenter.jobs["reaction"] = (cue, result)
        presenter._collect(1)
        self.assertEqual(presenter.drafts, {})
        self.app.pipe.narrate_fresh.assert_not_called()

    async def test_duplicate_gift_mappings_are_rejected(self):
        with patch("config.save") as save:
            result = await self.client.post("/api/config", json={"climb": {"boat_gift": "同一种", "oil_gift": "同一种"}},
                                            headers={"X-BVB": "1"})
        self.assertEqual(result.status, 400)
        save.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)

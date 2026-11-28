"""The cliff scene shared by the operator page and the native broadcast source."""

from functools import lru_cache
import json
import logging
import math
import random
from pathlib import Path
from threading import Lock

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from climb import (ASCENSION_APPROACH, ASCENSION_TIME, FOLLOW_EFFECTS, GIFT_FUEL_MAX, GUARD_EFFECTS, HEIGHT, HELP_GIFTS,
                   INK_CLOUD_TIME, LEDGES, NITRO_BURN, POWER_GIFTS,
                   ROCKET_BURN, SABOTAGE_GIFTS, TITLE, TORPEDO_BLAST_TIME, TURN_CENTER_Y, WIDTH,
                   clamp, rotate_offset)
from climb_ascension import AscensionEffects
from climb_character import ClimbCharacter, free_hand_weight
from climb_course import (CHECKPOINTS, CONSTRUCTION_MODELS, CONSTRUCTION_PROFILE,
                          LANDMARKS, SPACE_CHAPTER, WATER_Y, ledge_indices)
from climb_landmarks import architecture_faces, ledge_faces
from climb_objects import CLIMB_OBJECTS
from climb_sky import ClimbSky
from live_capture import OUT_H, OUT_W


PALE = (247, 238, 214)
SOFT = (220, 217, 203)
GOLD = (224, 188, 112)
SAGE = (169, 212, 186)
CORAL = (247, 166, 143)
ICE = (157, 205, 231)
COLD_AIR = (122, 164, 213)
INK = (48, 47, 43)
WEATHER_COLORS = {"clear": SAGE, "tail": GOLD, "head": CORAL, "gusty": GOLD,
                  "storm": ICE, "fog": SOFT, "blizzard": ICE}
WIND_COLORS = {"tail": (198, 214, 190), "head": (232, 188, 168), "gusty": (216, 218, 208),
               "storm": (180, 198, 210), "blizzard": (232, 240, 244)}
log = logging.getLogger(__name__)
ICON_SIZE = 18
GIFT_ROW_H = 22
THRUST_GROW = 0.22
THRUST_IGNITE = 0.46
THRUST_TAIL = 0.9


@lru_cache(maxsize=12)
def _font(size):
    for name in ("msyh.ttc", "simhei.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def _text(draw, pos, text, size, color=PALE, anchor="lt"):
    draw.text(pos, text, font=_font(size), fill=color, anchor=anchor,
              stroke_width=2, stroke_fill=(37, 39, 36))


def _paste(frame, image, x, y):
    frame.paste(image, (round(x), round(y)), image)


@lru_cache(maxsize=8)
def _radial_glow(color, radius):
    mask = Image.radial_gradient("L").resize((radius * 2, radius * 2), Image.Resampling.BILINEAR)
    mask = ImageOps.invert(mask).point([round(255 * (value / 255) ** 1.15) for value in range(256)])
    layer = Image.new("RGBA", mask.size, (*color, 255))
    layer.putalpha(mask)
    return layer


@lru_cache(maxsize=8)
def _landmark_bitmap(landmark):
    faces = architecture_faces(landmark)
    xs, ys = zip(*(point for _, polygon in faces for point in polygon))
    x, y = math.floor(min(xs)), math.floor(min(ys))
    layer = Image.new("RGBA", (math.ceil(max(xs)) - x + 1, math.ceil(max(ys)) - y + 1))
    draw = ImageDraw.Draw(layer)
    for color, polygon in faces:
        draw.polygon([(px - x, py - y) for px, py in polygon], fill=(*color, 255))
    pixels = np.array(layer)
    width, height = layer.size
    random = np.random.default_rng(landmark.first)
    grain = random.normal(0, 2.8, (height, width))
    light = np.linspace(10, -10, width)[None, :] + np.linspace(5, -8, height)[:, None]
    pixels[..., :3] = np.clip(pixels[..., :3].astype(np.float32) + (light + grain)[..., None], 0, 255)
    return Image.fromarray(pixels), x, y


class ClimbScene:
    def __init__(self, game, web_dir):
        self.game = game
        self.assets = Path(web_dir) / "assets" / "climb"
        self._render_lock = Lock()
        self._ready = False

    def _load(self):
        terrain = self.assets / "terrain"
        construction = terrain / "construction"
        self.sky = ClimbSky(terrain)
        self.cloud_veil = self._bottom_mist((220, 231, 239), 86, HEIGHT)
        self.breath = self._flake(8, 135, 3.0)
        self.fog_banks = ((self._fog_bank(271, 1520, 340, 46), 48, 9),
                          (self._fog_bank(613, 1520, 300, 38), 236, 15),
                          (self._fog_bank(947, 1520, 260, 30), 408, 23))
        self.storm_vignette = self._vignette((8, 15, 23), 62, 62, 26)
        self.storm_base = self._stack(self._storm_shade(),
                                      self._bottom_mist((98, 119, 134), 55, 240))
        self.fog_base = self._stack(self._bottom_mist((207, 212, 207), 56, 300),
                                    self._vignette((46, 52, 49), 30, 72, 30))
        self.blizzard_base = self._stack(self._bottom_mist((236, 243, 247), 56, 250),
                                         self._frost_edge())
        self.snowflakes = {2: self._flake(2, 120, 0.8), 3: self._flake(3, 150, 1.1),
                           5: self._flake(5, 135, 1.8), 8: self._flake(8, 125, 3.2),
                           12: self._flake(12, 85, 5.2)}
        types = {ledge.material for ledge in LEDGES}
        self.material = {name: Image.open(terrain / f"{name}.webp").convert("RGBA") for name in types}
        self.construction = {name: Image.open(construction / f"{name}.webp").convert("RGBA")
                             for name in CONSTRUCTION_MODELS}
        self.construction.update({
            name: Image.open(terrain / "objects" / f"{name}.webp").convert("RGBA")
            for name in CLIMB_OBJECTS
        })
        self.recesses = {
            name: ImageEnhance.Brightness(value).enhance(0.46).resize((220, 630), Image.Resampling.LANCZOS)
            for name, value in self.material.items() if name not in {"steel", "wood", "scaffold"}
        }
        self.character = ClimbCharacter(self.assets)
        self.ascension_fx = AscensionEffects(self.assets)
        self.gift_icons = {}
        icons = self.assets / "gifts"
        manifest = icons / "icons.json"
        if manifest.exists():
            for name, file in json.loads(manifest.read_text(encoding="utf-8")).items():
                path = icons / file
                if path.exists():
                    icon = Image.open(path).convert("RGBA")
                    icon.thumbnail((ICON_SIZE, ICON_SIZE), Image.Resampling.LANCZOS)
                    self.gift_icons[name] = icon
        self._ready = True

    @staticmethod
    def _fog_bank(seed, width, height, count):
        rng = random.Random(seed)
        layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        for _ in range(count):
            center_x = rng.uniform(0, width)
            center_y = rng.uniform(height * 0.25, height * 0.75)
            spread = rng.uniform(150, 520)
            tall = rng.uniform(36, 130)
            draw.ellipse((center_x - spread / 2, center_y - tall / 2,
                          center_x + spread / 2, center_y + tall / 2),
                         fill=(219, 224, 220, rng.randint(18, 42)))
        pixels = np.array(layer.filter(ImageFilter.GaussianBlur(20)))
        fade_x = np.ones(width)
        fade_x[:70] = np.linspace(0, 1, 70)
        fade_x[-70:] = np.linspace(1, 0, 70)
        fade_y = np.ones(height)
        fade_y[:60] = np.linspace(0, 1, 60)
        fade_y[-60:] = np.linspace(1, 0, 60)
        pixels[..., 3] = (pixels[..., 3] * fade_x[None, :] * fade_y[:, None]).astype(np.uint8)
        return Image.fromarray(pixels)

    @staticmethod
    def _storm_shade():
        layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        for y in range(0, 380, 4):
            alpha = int(52 * (1 - y / 380) ** 1.35)
            if alpha:
                draw.rectangle((0, y, WIDTH, y + 4), fill=(22, 30, 38, alpha))
        return layer.filter(ImageFilter.GaussianBlur(7))

    @staticmethod
    def _stack(*layers):
        image = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        for layer in layers:
            image = Image.alpha_composite(image, layer)
        return image

    @staticmethod
    def _vignette(color, alpha, width, blur):
        layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        ImageDraw.Draw(layer).rectangle((0, 0, WIDTH - 1, HEIGHT - 1),
                                        outline=(*color, alpha), width=width)
        return layer.filter(ImageFilter.GaussianBlur(blur))

    @staticmethod
    def _bottom_mist(color, alpha, height):
        layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        for step in range(height):
            draw.line((0, HEIGHT - height + step, WIDTH, HEIGHT - height + step),
                      fill=(*color, int(alpha * (step / height) ** 2)))
        return layer.filter(ImageFilter.GaussianBlur(18))

    @staticmethod
    def _frost_edge():
        layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        ImageDraw.Draw(layer).rectangle((3, 3, WIDTH - 4, HEIGHT - 4),
                                        outline=(239, 247, 251, 104), width=34)
        return layer.filter(ImageFilter.GaussianBlur(17))

    @staticmethod
    def _flake(radius, alpha, blur):
        size = radius * 2 + 10
        mask = Image.new("L", (size, size))
        ImageDraw.Draw(mask).ellipse((5, 5, size - 5, size - 5), fill=alpha)
        layer = Image.new("RGBA", (size, size), (246, 249, 251))
        layer.putalpha(mask.filter(ImageFilter.GaussianBlur(blur)))
        return layer

    def _weather_grade(self, frame, kind, prev, mix, cold):
        grades = {"storm": (0.78, 0.84, (52, 64, 74), 0.18),
                  "blizzard": (0.88, 0.94, (228, 235, 238), 0.16),
                  "fog": (0.72, 1.0, (208, 212, 207), 0.26),
                  "head": (0.88, 0.93, None, 0),
                  "gusty": (0.94, 1.0, None, 0)}
        start = grades.get(prev, (1.0, 1.0, None, 0))
        end = grades.get(kind, (1.0, 1.0, None, 0))
        blend = mix if prev != kind and mix < 1 else 1
        saturation = start[0] + (end[0] - start[0]) * blend
        brightness = start[1] + (end[1] - start[1]) * blend
        if saturation != 1:
            frame = ImageEnhance.Color(frame).enhance(saturation)
        if start[2] and end[2]:
            tint = tuple(round(a + (b - a) * blend) for a, b in zip(start[2], end[2]))
            alpha = start[3] + (end[3] - start[3]) * blend
        elif end[2]:
            tint, alpha = end[2], end[3] * blend
        elif start[2]:
            tint, alpha = start[2], start[3] * (1 - blend)
        else:
            tint, alpha = (0, 0, 0), 0
        if alpha or cold or brightness != 1:
            # Both tints and the brightness adjustment are linear for each RGB channel.
            scale = brightness * (1 - alpha) * (1 - cold)
            shift = (ink * alpha * (1 - cold) + ice * cold for ink, ice in zip(tint, COLD_AIR))
            frame = frame.point([round(value * scale + add) for add in shift for value in range(256)])
        return frame

    def _weather_layer(self, state, kind, density=1):
        if kind == "clear":
            if abs(state["wind"]) < 70:
                return None
            overlay = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
            self._wind_streaks(ImageDraw.Draw(overlay), state, kind, density)
            return overlay
        overlay = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        if kind == "storm":
            overlay.paste(self.storm_base, (0, 0), self.storm_base)
            self._rain(draw, state, density)
            self._wet_rock(draw, state, density)
            self._wind_streaks(draw, state, kind, density)
            overlay.paste(self.storm_vignette, (0, 0), self.storm_vignette)
            self._lightning(draw, state)
        elif kind == "fog":
            self._fog_banks(overlay, state, density)
            overlay.paste(self.fog_base, (0, 0), self.fog_base)
            self._fog_haze(draw)
        elif kind == "blizzard":
            self._snow(overlay, state, density)
            self._snow_streaks(draw, state, density)
            self._wind_streaks(draw, state, kind, density)
            self._snow_rock(draw, state, density)
            overlay.paste(self.blizzard_base, (0, 0), self.blizzard_base)
        else:
            self._wind_streaks(draw, state, kind, density)
            if kind in ("tail", "head", "gusty"):
                self._wind_dust(draw, state, kind, density)
        return overlay

    def _weather_overlay(self, frame, state, kind, prev, mix):
        layers = []
        if prev != kind and mix < 1:
            layers.append((prev, 1 - mix))
        layers.append((kind, mix if prev != kind and mix < 1 else 1))
        for key, strength in layers:
            if strength <= 0:
                continue
            layer = self._weather_layer(state, key, strength)
            if layer is None:
                continue
            if strength < 0.999:
                layer.putalpha(layer.getchannel("A").point(
                    lambda value, ratio=strength: round(value * ratio)))
            frame.paste(layer, (0, 0), layer)
        return frame

    def _altitude_effects(self, frame, state, kind):
        if state["space"]:
            return
        temperature = state["temperature_c"]
        frost = clamp(-temperature / 23, 0, 1)
        fog = self.sky.cloud_fog(state["camera"][1])
        if fog > 0:
            mask = self.cloud_veil.getchannel("A").point([round(alpha * fog) for alpha in range(256)])
            frame.paste(self.cloud_veil, (0, 0), mask)
        if frost > 0 and kind != "blizzard":
            layer = Image.new("RGBA", (WIDTH, HEIGHT))
            self._snow_rock(ImageDraw.Draw(layer), state, frost)
            if temperature < -6 and kind != "storm":
                self._snow(layer, state, clamp((-temperature - 6) / 63, 0, 0.39))
            frame.paste(layer, (0, 0), layer)

    def _wind_streaks(self, draw, state, kind, density=1):
        clock, wind = state["clock"], state["wind"]
        direction = 1 if wind >= 0 else -1
        color = WIND_COLORS.get(kind, (206, 215, 211))
        fade = 0.72 if kind == "storm" else 0.85 if kind == "clear" else 1
        bands = ((22, 28, 72, round(68 * fade), 0.6),
                 (12, 80, 170, round(105 * fade), 0.9),
                 (5, 150, 260, round(40 * fade), 1.3))
        for band, (count, low, high, alpha, speed) in enumerate(bands):
            for index in range(round(count * density)):
                seed = (index * 2654435761 + band * 2246822519) & 0xFFFFFFFF
                y = 80 + (seed >> 5) % 1000 / 1000 * (HEIGHT - 190)
                length = low + (seed >> 15) % (high - low)
                x = (seed % (WIDTH + 260) - 130 + clock * direction
                     * (150 + abs(wind)) * speed) % (WIDTH + 300) - 150
                wobble = math.sin(clock * 1.2 + (seed >> 9) % 9) * (2 + band * 2)
                points = ((x, y), (x + length * 0.35, y + wobble * 0.4),
                          (x + length * 0.7, y - wobble * 0.3), (x + length, y))
                if band == 2:
                    draw.line(points, fill=(*color, 24), width=6)
                draw.line(points, fill=(*color, alpha), width=1 + band)
                if band == 2 and kind in ("tail", "head"):
                    draw.line((x + length, y, x + length - direction * 7, y - 3),
                              fill=(*color, alpha), width=1)
                    draw.line((x + length, y, x + length - direction * 7, y + 3),
                              fill=(*color, alpha), width=1)

    def _wind_dust(self, draw, state, kind, density=1):
        clock, wind = state["clock"], state["wind"]
        direction = 1 if wind >= 0 else -1
        color = {"tail": (214, 201, 156), "head": (224, 184, 166),
                 "gusty": (178, 174, 156)}[kind]
        for index in range(round(26 * density)):
            seed = (index * 1103515245 + 12345) & 0x7FFFFFFF
            x = (seed % (WIDTH + 40) - 20 + clock * direction * (120 + (seed >> 8) % 160)) % (WIDTH + 60) - 30
            y = 120 + (seed >> 13) % 1000 / 1000 * (HEIGHT - 220) + math.sin(clock + index) * 5
            radius = 1 + (seed >> 20) % 2
            draw.ellipse((x - radius, y - radius, x + radius, y + radius),
                         fill=(*color, 80 + (seed >> 22) % 50))
        if kind == "gusty":
            for index in range(round(7 * density)):
                seed = (index * 2246822519 + 13) & 0xFFFFFFFF
                x = (seed % (WIDTH + 40) - 20 + clock * direction
                     * (150 + (seed >> 7) % 120)) % (WIDTH + 60) - 30
                y = 140 + (seed >> 15) % 1000 / 1000 * (HEIGHT - 260)
                angle = clock * 3.6 + index * 1.7
                dx, dy = 4.5 * math.cos(angle), 3 * math.sin(angle)
                draw.polygon(((x, y), (x + dx, y + dy), (x + dx * 2, y), (x + dx, y - dy)),
                             fill=(110, 100, 72, 165))

    def _rain(self, draw, state, density=1):
        clock, direction = state["clock"], 1 if state["wind"] >= 0 else -1
        for band, (count, speed, length, width, alpha, color) in enumerate((
                (54, 780, 9, 1, 55, (171, 193, 208)),
                (42, 1320, 17, 1, 95, (182, 203, 216)),
                (26, 1950, 29, 2, 140, (190, 212, 224)))):
            for index in range(round(count * density)):
                seed = (index * 2654435761 + band * 40503) & 0xFFFFFFFF
                x = seed % (WIDTH + 100) - 50
                y = ((seed >> 7) % 1000 / 1000 * (HEIGHT + 80) + clock * speed) % (HEIGHT + length + 80) - length
                slant = direction * (length * 0.2 + abs(state["wind"]) * 0.02)
                draw.line((x, y, x + slant, y + length), fill=(*color, alpha), width=width)

    def _wet_rock(self, draw, state, density=1):
        cx, cy = state["camera"]
        clock = state["clock"]
        for index in ledge_indices(cy - 60, cy + HEIGHT + 40):
            ledge = LEDGES[index]
            for step in range(2 if density >= 0.5 else 1):
                seed = index * 97 + step * 211
                x = ledge.x + 14 + seed % max(14, ledge.width - 28)
                y = ledge.surface(x) - cy + 2
                if not -16 < y < HEIGHT + 16:
                    continue
                half = 4 + int(5 * ((clock * 0.7 + index * 0.23 + step * 0.41) % 1))
                draw.line((x - cx - half, y, x - cx + half, y),
                          fill=(151, 196, 206, 65), width=1)
                phase = (clock * 1.6 + index * 0.31 + step * 0.47) % 1
                if phase < 0.22:
                    rise = 2 + int(5 * (1 - phase / 0.22))
                    draw.line((x - cx - 2, y, x - cx, y - rise), fill=(190, 215, 225, 140), width=1)
                    draw.line((x - cx + 2, y, x - cx, y - rise), fill=(190, 215, 225, 140), width=1)
                ripple = (clock * 0.75 + index * 0.27 + step * 0.39) % 1
                if ripple < 0.6:
                    radius = 1 + int(10 * ripple / 0.6)
                    alpha = int(52 * (1 - ripple / 0.6))
                    draw.arc((x - cx - radius, y - radius // 2, x - cx + radius, y + radius // 2),
                             0, 360, fill=(181, 214, 223, alpha), width=1)
            if density >= 0.35:
                seed = index * 131 + 7
                x = ledge.x + 12 + seed % max(12, ledge.width - 24)
                under = ledge.underside(ledge.surface(x)) - cy + 4
                drop = 2 + int(6 * ((clock * 0.8 + index * 0.63) % 1))
                if 0 < under < HEIGHT:
                    draw.line((x - cx, under, x - cx, under + drop), fill=(169, 204, 215, 110), width=1)

    def _snow(self, overlay, state, density=1):
        clock, direction = state["clock"], 1 if state["wind"] >= 0 else -1
        for band, (count, radius, speed) in enumerate(((52, 2, 55), (34, 3, 100),
                                                       (12, 8, 155), (5, 12, 195))):
            sprite = self.snowflakes[radius]
            for index in range(round(count * density)):
                seed = (index * 2654435761 + band * 977) & 0xFFFFFFFF
                x = (seed % (WIDTH + 60) - 30 + clock * direction * speed * 0.55
                     + math.sin(clock * 0.9 + seed) * (6 + band * 7)) % (WIDTH + 80) - 40
                y = ((seed >> 9) % 1000 / 1000 * (HEIGHT + 60) + clock * speed) % (HEIGHT + 80) - 40
                overlay.alpha_composite(sprite, (int(x), int(y)))

    def _snow_streaks(self, draw, state, density=1):
        clock, direction = state["clock"], 1 if state["wind"] >= 0 else -1
        for index in range(round(18 * density)):
            seed = (index * 40503 + 977) & 0xFFFFFFFF
            x = (seed % (WIDTH + 60) - 30 + clock * direction * 760) % (WIDTH + 90) - 40
            y = ((seed >> 8) % 1000 / 1000 * (HEIGHT + 60) + clock * 680) % (HEIGHT + 80) - 40
            length = 10 + (seed >> 18) % 14
            draw.line((x, y, x + direction * (3 + length * 0.25), y + length),
                      fill=(244, 248, 251, 95), width=1)

    def _snow_rock(self, draw, state, density=1):
        cx, cy = state["camera"]
        for index in ledge_indices(cy - 40, cy + HEIGHT + 30):
            ledge = LEDGES[index]
            left, right = ledge.x + 10, ledge.right - 10
            draw.line((left - cx, ledge.surface(left) - cy,
                       right - cx, ledge.surface(right) - cy),
                      fill=(238, 246, 249, round(112 * density)), width=2)
            for step in range(2 if density >= 0.45 else 1):
                x = ledge.x + 18 + (index * 79 + step * 157) % max(16, ledge.width - 36)
                y = ledge.surface(x) - cy
                draw.ellipse((x - cx - 9, y - 2, x - cx + 9, y + 3),
                             fill=(242, 248, 250, round(153 * density)))

    def _fog_banks(self, overlay, state, density=1):
        clock, direction = state["clock"], 1 if state["wind"] >= 0 else -1
        banks = self.fog_banks[:1] if density < 0.35 else self.fog_banks[:2] if density < 0.7 else self.fog_banks
        for bank, y, speed in banks:
            x = -int((clock * speed * direction) % bank.width)
            overlay.paste(bank, (x, y), bank)
            overlay.paste(bank, (x + bank.width, y), bank)

    @staticmethod
    def _fog_haze(draw):
        draw.rectangle((0, 0, WIDTH, 74), fill=(220, 225, 221, 16))
        draw.rectangle((0, HEIGHT - 118, WIDTH, HEIGHT), fill=(218, 224, 220, 24))

    def _lightning(self, draw, state):
        elapsed = state["clock"] - state["weather"].get("since", 0)
        phase = (elapsed + 1.7) % 8.8
        if phase >= 0.38:
            return
        strength = 96 if phase < 0.07 else 60 if phase < 0.15 else 26 if phase < 0.26 else 10
        for y in range(0, HEIGHT, 4):
            alpha = int(strength * (0.12 + 0.88 * (1 - y / HEIGHT) ** 1.7))
            draw.line((0, y, WIDTH, y), fill=(236, 244, 255, alpha), width=4)
        if phase < 0.12:
            rng = random.Random(int((elapsed + 1.7) // 8.8) * 977 + 19)
            x = rng.randint(210, WIDTH - 210)
            points = [(x, 0)]
            for step in range(1, 4):
                x += rng.randint(-64, 64)
                points.append((x, step * 52 + rng.randint(-14, 14)))
            origin = points[0]
            draw.ellipse((origin[0] - 150, -82, origin[0] + 150, 92), fill=(202, 222, 255, 34))
            draw.line(points, fill=(188, 214, 255, 45), width=5)
            draw.line(points, fill=(248, 251, 255, 175), width=1)
            fork = points[2]
            draw.line((fork, (fork[0] + rng.randint(-54, 54), fork[1] + rng.randint(24, 52))),
                      fill=(196, 220, 255, 125), width=1)

    def render(self):
        state = self.game.snapshot()
        with self._render_lock:
            if not self._ready:
                self._load()
            return self._compose(state)

    def frame(self):
        bgr = cv2.cvtColor(np.asarray(self.render()), cv2.COLOR_RGB2BGRA)
        return cv2.resize(bgr, (OUT_W, OUT_H), interpolation=cv2.INTER_LINEAR)

    def jpeg(self, avatar=None):
        pixels = np.asarray(self.render())
        frame = cv2.cvtColor(pixels, cv2.COLOR_RGB2BGRA if avatar else cv2.COLOR_RGB2BGR)
        if avatar:
            try:
                avatar.apply(frame)
            except (TypeError, ValueError, cv2.error) as error:
                log.debug("攀爬浏览器源皮套合成失败：%s", error)
        ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 86])
        return data.tobytes() if ok else b""

    @lru_cache(maxsize=192)
    def _ledge_bitmap(self, material, width, depth, slope, seed=0):
        texture = self.material[material]
        rendered = texture.resize((width + 12, depth + 20), Image.Resampling.LANCZOS)
        pad = abs(slope) // 2 + 3
        if slope:
            rendered = rendered.transform((rendered.width, rendered.height + 2 * pad), Image.Transform.AFFINE,
                                          (1, 0, 0, -slope / rendered.width, 1, slope / 2 - pad),
                                          Image.Resampling.BICUBIC)
        ledge_top = clamp(depth * (0.11 if material in {"wood", "steel", "scaffold"} else 0.09), 4, 28)
        return self._decorate_ledge(rendered, material, width, depth, slope,
                                    ledge_top + (pad if slope else 0), seed)

    @lru_cache(maxsize=96)
    def _construction_bitmap(self, name, width, depth, slope):
        source = self.construction[name]
        prop = CLIMB_OBJECTS.get(name)
        left, rim, span, thickness = prop.projection if prop else CONSTRUCTION_PROFILE
        sx, sy = width / span, depth / thickness
        grade = slope / width
        min_x, min_y, max_x, max_y = source.getbbox()
        x0 = math.floor((min_x - left) * sx) - 2
        x1 = math.ceil((max_x - left) * sx) + 2
        tilt = max(abs(x0 - width / 2), abs(x1 - width / 2)) * abs(grade)
        y0 = math.floor((min_y - rim) * sy - tilt) - 2
        y1 = math.ceil((max_y - rim) * sy + tilt) + 2
        image = source.transform(
            (x1 - x0, y1 - y0), Image.Transform.AFFINE,
            (1 / sx, 0, left + x0 / sx,
             -grade / sy, 1 / sy, rim + (y0 - (x0 - width / 2) * grade) / sy),
            Image.Resampling.BICUBIC,
        )
        return image, x0, y0

    def _decorate_ledge(self, image, material, width, depth, slope, surface, seed):
        rng = random.Random((seed + 1) * 7919 + width * 31 + depth * 17 + sum(map(ord, material)))
        alpha = np.array(image)[..., 3]
        pixels = np.array(image)
        opaque = pixels[..., 3] > 50
        average = pixels[opaque][:, :3].mean(axis=0) if opaque.any() else np.array([120, 120, 120])
        base = tuple(int(v) for v in average)
        dark = tuple(int(v * 0.55) for v in base)
        light = tuple(min(255, int(v * 1.22 + 10)) for v in base)
        moss = (108, 133, 84, 215)
        snow_white = (238, 244, 247, 235)
        ice = (196, 226, 238, 232)
        top_pad = 16
        extra = 46 if material == "snow" else 12
        canvas = Image.new("RGBA", (image.width, image.height + top_pad + extra))
        canvas.paste(image, (0, top_pad))
        draw = ImageDraw.Draw(canvas)
        surface += top_pad
        center = image.width / 2

        def surf(x):
            return surface + (x - center) * (slope / width)

        def bottom(x):
            column = alpha[:, min(max(int(x), 0), alpha.shape[1] - 1)]
            rows = np.nonzero(column > 60)[0]
            return top_pad + int(rows.max()) if len(rows) else surface + depth - 4

        def rock_chip():
            x = rng.uniform(8, image.width - 8)
            y = surf(x) + rng.uniform(4, max(6, depth * 0.5))
            size = rng.randint(3, 7)
            draw.polygon([(x - size, y), (x + size * 0.4, y - size), (x + size, y + size)],
                         fill=(*dark, 150))

        if material == "sandstone":
            for layer in range(rng.randint(2, 4)):
                y0 = surface + depth * (layer + 1) / 5
                points = [(x, y0 + rng.randint(-2, 2) + (x - center) * slope / width)
                          for x in range(6, image.width - 6, 19)]
                draw.line(points, fill=(*dark, 130), width=1)
            for _ in range(rng.randint(2, 5)):
                x = rng.uniform(10, image.width - 10)
                y = surf(x) - rng.randint(2, 7)
                draw.line((x, y, x - rng.randint(1, 3), y - rng.randint(3, 8)), fill=moss, width=1)
        elif material == "granite":
            for _ in range(int(width * depth / 700)):
                x = rng.uniform(7, image.width - 7)
                y = rng.uniform(surface + 6, surface + depth - 3)
                draw.point((x, y), fill=(*dark, 170))
            for _ in range(rng.randint(1, 3)):
                rock_chip()
        elif material == "basalt":
            for _ in range(rng.randint(2, 4)):
                x = rng.uniform(10, image.width - 10)
                y = surf(x) + rng.randint(6, max(8, depth // 3))
                points = [(x, y)]
                for _ in range(rng.randint(2, 4)):
                    x += rng.randint(-14, 14)
                    y += rng.randint(4, 13)
                    points.append((x, y))
                draw.line(points, fill=(*dark, 175), width=1)
            for _ in range(rng.randint(2, 4)):
                x = rng.uniform(12, image.width - 12)
                y = surf(x) - rng.randint(1, 4)
                draw.ellipse((x - 5, y - 2, x + 5, y + 2), fill=moss)
        elif material == "limestone":
            for _ in range(rng.randint(2, 4)):
                x = rng.uniform(12, image.width - 12)
                y = surf(x) + rng.randint(4, 10)
                draw.line((x, y, x, y + rng.randint(10, 26)), fill=(*light, 85), width=2)
            for _ in range(rng.randint(1, 2)):
                rock_chip()
        elif material == "snow":
            for _ in range(max(3, width // 42)):
                x = rng.uniform(8, image.width - 8)
                y = surf(x)
                rw = rng.randint(10, 26)
                rh = rng.randint(3, 7)
                draw.ellipse((x - rw, y - rh, x + rw, y + rh // 2), fill=snow_white)
            for _ in range(rng.randint(3, 7)):
                x = rng.uniform(10, image.width - 10)
                y = bottom(x) - 1
                draw.polygon([(x - 3, y), (x + 3, y), (x, y + rng.randint(8, 30))], fill=ice)
        elif material == "wood":
            for part in (0.33, 0.66):
                y = surface + depth * part
                draw.line((6, y, image.width - 6, y), fill=(*dark, 190), width=1)
            for _ in range(rng.randint(1, 3)):
                x = rng.uniform(12, image.width - 12)
                y = surface + rng.uniform(0.18, 0.75) * depth
                radius = rng.randint(2, 4)
                draw.ellipse((x - radius, y - radius, x + radius, y + radius),
                             outline=(*dark, 170), width=1)
            if rng.random() < 0.5:
                x = rng.uniform(20, image.width - 20)
                y = surf(x) - 4
                draw.arc((x - 8, y - 7, x + 8, y + 5), 200, 340, fill=(176, 150, 106, 230), width=2)
        elif material == "scaffold":
            for _ in range(rng.randint(1, 3)):
                x0 = rng.uniform(8, image.width * 0.45)
                x1 = min(image.width - 6, x0 + rng.uniform(30, 90))
                draw.line((x0, surface + 6, x1, surface + depth - 4), fill=(*light, 200), width=3)
                draw.line((x0, surface + depth - 4, x1, surface + 6), fill=(*light, 200), width=3)
            draw.line((6, surface + 3, 6, surface + depth), fill=(*dark, 180), width=2)
            draw.line((image.width - 6, surface + 3, image.width - 6, surface + depth),
                      fill=(*dark, 180), width=2)
        elif material == "steel":
            draw.line((6, surface + depth * 0.3, image.width - 6, surface + depth * 0.3),
                      fill=(*dark, 190), width=2)
            for x in range(12, image.width - 8, 27):
                draw.ellipse((x - 2, surface + 6, x + 2, surface + 10), fill=(*light, 235))
                if rng.random() < 0.5:
                    draw.line((x, surface + 14, x, surface + rng.randint(20, max(22, depth - 6))),
                              fill=(150, 86, 56, 135), width=2)
            for _ in range(rng.randint(1, 3)):
                x = rng.uniform(10, image.width - 10)
                y0 = surface + rng.randint(12, max(14, depth - 6))
                draw.line((x, y0, x + rng.randint(-6, 6), min(surface + depth - 2, y0 + rng.randint(8, 20))),
                          fill=(120, 68, 46, 90), width=1)

        roll = rng.random()
        if material == "snow" and roll < 0.28:
            x = rng.uniform(18, image.width - 18)
            y = surf(x)
            draw.polygon([(x - 5, y - 1), (x + 5, y - 2), (x, y - rng.randint(10, 16))], fill=ice)
        elif material in {"wood", "scaffold"} and roll < 0.26:
            x = rng.uniform(18, image.width - 18)
            y = surf(x) - 1
            draw.rectangle((x - 3, y - 15, x + 3, y - 9), fill=(198, 164, 108, 235))
            draw.line((x, y - 15, x, y - 20), fill=(120, 96, 70, 235), width=1)
        elif material in {"granite", "basalt"} and roll < 0.24:
            for _ in range(rng.randint(2, 4)):
                x = rng.uniform(10, image.width - 10)
                y = surf(x) + rng.uniform(2, 8)
                draw.ellipse((x - 2, y - 1, x + 2, y + 1), fill=(196, 164, 88, 220))
        elif material in {"sandstone"} and roll < 0.24:
            x = rng.uniform(18, image.width - 18)
            y = surf(x)
            draw.rectangle((x - 2, y - 9, x + 2, y), fill=(224, 213, 196, 230))
            draw.ellipse((x - 3, y - 12, x + 3, y - 7), fill=(150, 74, 62, 230))

        return canvas, surface

    def _compose(self, state):
        ascension = state["ascension"]
        cx, cy = state["camera"]
        weather = state.get("weather") or {}
        enabled = weather.get("enabled", True)
        kind = weather.get("kind", "clear") if enabled else "clear"
        prev = weather.get("prev", "clear") if enabled else "clear"
        mix = float(weather.get("mix", 1)) if enabled else 1
        frame = self.sky.render(cx, cy, state["clock"], state["ufo"])
        cold = 0.18 * clamp((8 - state["temperature_c"]) / 36, 0, 1)
        frame = self._weather_grade(frame, kind, prev, mix, cold)
        for landmark in LANDMARKS:
            if LEDGES[landmark.last].y - 230 < cy + HEIGHT and LEDGES[landmark.first].y + 380 > cy:
                art, x, y = _landmark_bitmap(landmark)
                _paste(frame, art, x - cx, y - cy)
        visible = ledge_indices(cy - 405, cy + HEIGHT + 25)
        for index in visible:
            ledge = LEDGES[index]
            if not (ledge.piece or ledge.model) and index % 5 == 2 and ledge.material in self.recesses:
                toward = ledge.x - 152 if ledge.center < WIDTH / 2 else ledge.right - 58
                _paste(frame, self.recesses[ledge.material], toward - cx, ledge.y - cy - 24)
        for index in reversed(visible):
            ledge = LEDGES[index]
            if ledge.piece:
                continue
            if ledge.model:
                depth = ledge.underside(ledge.y) - ledge.y
                texture, left, top = self._construction_bitmap(ledge.model, ledge.width, depth, ledge.slope)
            else:
                texture, top = self._ledge_bitmap(ledge.material, ledge.width, ledge.depth, ledge.slope, index)
                left, top = -6, -top
            x, y = ledge.x - cx + left, ledge.y - cy + top
            if y < HEIGHT and y + texture.height > 0:
                _paste(frame, texture, x, y)
        draw = ImageDraw.Draw(frame)
        for index in visible:
            ledge = LEDGES[index]
            if ledge.piece:
                for color, polygon in ledge_faces(ledge):
                    draw.polygon([(x - cx, y - cy) for x, y in polygon], fill=color)
            if ledge.chapter >= SPACE_CHAPTER:
                self._orbit_ledge(draw, ledge, cx, cy)
            if not ledge.slick:
                continue
            start, end = ledge.x + 15, ledge.right - 15
            for spot in range(start, end, 27):
                tail = min(end, spot + 12)
                draw.line((spot - cx, ledge.surface(spot) - cy + 1,
                           tail - cx, ledge.surface(tail) - cy + 2), fill=(117, 193, 202), width=3)
        self._world_details(draw, state, cx, cy)
        self._altitude_effects(frame, state, kind)
        self._sabotage_art(frame, draw, state, cx, cy)
        x, y = state["x"] - cx, state["y"] - cy
        if state["ufo"]:
            self._ufo_beam(frame, state["ufo"], cx, cy, x, y)
        flying = ascension and ascension["stage"] != "arrived"
        elapsed = ascension["elapsed"] if flying else 0
        show_jet = flying and 0.19 <= elapsed < ASCENSION_TIME - 0.20
        if state["recovering"]:
            self._rescue(draw, state, x, cy)
        elif not show_jet:
            self._player(frame, draw, state, x, y)
        frame = self._weather_overlay(frame, state, kind, prev, mix)
        if flying:
            if ascension["stage"] == "takeoff":
                self.ascension_fx.shockwave(frame, x, y - 43, elapsed - 0.15)
                if show_jet:
                    t = clamp((elapsed - 0.19) / 0.62, 0, 1)
                    self.ascension_fx.aircraft(frame, x, y - 100, elapsed, state["facing"], 0.62 + 0.23 * t, 0.24 + 0.70 * t)
            elif ascension["stage"] == "cruise":
                self.ascension_fx.streaks(frame, elapsed, 1.0)
                self.ascension_fx.aircraft(frame, x, y - 103, elapsed, state["facing"], 1.12)
            else:
                t = clamp((ASCENSION_TIME - elapsed) / ASCENSION_APPROACH, 0, 1)
                self.ascension_fx.shockwave(frame, x, y - 28, elapsed - (ASCENSION_TIME - 0.53))
                if show_jet:
                    self.ascension_fx.aircraft(frame, x, y - 110, elapsed, state["facing"], 0.63 + 0.22 * t, 0.09 + 0.43 * t)
            self._ascension_hud(frame, state, ascension)
            self._gift_overlay(frame, state)
            return frame
        if ascension:
            self.ascension_fx.celebration(frame, ascension["arrival_age"])
        self._hud(ImageDraw.Draw(frame), frame, state)
        self._gift_overlay(frame, state)
        return frame

    @staticmethod
    def _orbit_ledge(draw, ledge, cx, cy):
        if ledge.material not in {"steel", "scaffold"}:
            return
        x0, x1 = ledge.x + 9, ledge.right - 9
        y0, y1 = ledge.surface(x0) - cy, ledge.surface(x1) - cy
        draw.line((x0 - cx, y0 + 1, x1 - cx, y1 + 1), fill=(56, 119, 150), width=8)
        draw.line((x0 - cx, y0, x1 - cx, y1), fill=(153, 237, 240), width=2)
        for x in range(round(x0 + 6), round(x1), 29):
            y = ledge.surface(x) - cy + 9
            draw.ellipse((x - cx - 2, y - 2, x - cx + 2, y + 2), fill=(244, 206, 128))

    @staticmethod
    def _ufo_beam(frame, ufo, cx, cy, x, y):
        beam = ufo["beam"]
        if beam <= 0:
            return
        draw = ImageDraw.Draw(frame, "RGBA")
        sx, sy = ufo["x"] - cx, ufo["y"] - cy + 27
        end_y = y - 13
        for widen, alpha in ((1, 47), (0.71, 51), (0.38, 69)):
            draw.polygon([(sx - 23 * widen, sy), (sx + 23 * widen, sy),
                          (x + 102 * widen, end_y), (x - 102 * widen, end_y)],
                         fill=(95, 244, 218, round(alpha * beam)))
        for i in range(5):
            p = (ufo["elapsed"] * 1.2 + i / 5) % 1
            px, py = x + (sx - x) * p, end_y + (sy - end_y) * p
            w = 12 + 91 * (1 - p)
            draw.ellipse((px - w, py - w * .19, px + w, py + w * .19),
                         outline=(181, 255, 227, round((133 + 82 * p) * beam)), width=2)

    @staticmethod
    def _gift_overlay(frame, state):
        reactions = state["gift_reactions"]
        fuel = state["gift_fuel"]
        trail = state["effects"].get("gift_trail")
        if not (reactions or fuel or trail):
            return
        draw = ImageDraw.Draw(frame, "RGBA")
        clock = state["clock"]
        x, y = state["x"] - state["camera"][0], state["y"] - state["camera"][1] - 45
        if trail or reactions:
            began = trail["at"] if trail else reactions[-1][0]
            life = clamp((clock - began) / 0.94, 0, 1)
            if life < 1:
                radius = 46 + life * 99
                alpha = round(210 * (1 - life) ** 1.3)
                for i in range(21):
                    a = i * math.tau / 21 + life * 0.4
                    px = x + math.cos(a) * radius * (0.72 + i % 3 * .13)
                    py = y + math.sin(a) * radius * 0.61 + 37 * life
                    r = 2 + (i % 4) * (1 - life)
                    color = (254, 222, 139) if i % 3 == 0 else (137, 249, 233)
                    draw.ellipse((px - r, py - r, px + r, py + r), outline=(*color, alpha), width=2)
        for row, (_, name, gift, count, effect) in enumerate(reversed(reactions)):
            top = 555 - 55 * (len(reactions) - row - 1)
            draw.rounded_rectangle((927, top, 1248, top + 49), radius=8, fill=(11, 34, 48, 230),
                                   outline=(99, 186, 176, 216), width=1)
            draw.rounded_rectangle((927, top + 4, 933, top + 45), radius=2, fill=(146, 245, 214, 255))
            _text(draw, (941, top + 7), f"{name[:10]} · {gift[:8]} ×{count}", 15, PALE)
            _text(draw, (941, top + 27), effect, 14, (157, 242, 205))
        if fuel:
            draw.rounded_rectangle((1025, 622, 1248, 656), radius=6, fill=(11, 34, 48, 223))
            _text(draw, (1037, 640), f"应援能量 {fuel}", 13, SAGE, "lm")
            for i in range(GIFT_FUEL_MAX):
                left = 1120 + 14 * i
                color = (121, 234, 201, 255) if i < fuel else (77, 107, 119, 190)
                draw.rounded_rectangle((left, 634, left + 9, 646), radius=2, fill=color)

    @staticmethod
    def _ascension_hud(frame, state, flight):
        draw = ImageDraw.Draw(frame, "RGBA")
        stage = {"takeoff": "点火升空", "cruise": "超音速巡航", "approach": "峰顶进场"}[flight["stage"]]
        name, rank = flight["supporters"][0]
        draw.rounded_rectangle((424, 28, 856, 136), radius=14, fill=(8, 18, 37, 203), outline=(149, 224, 243, 178), width=2)
        _text(draw, (640, 60), "大航海 · 得道飞升", 34, (255, 237, 173), "mm")
        _text(draw, (640, 106), f"{name} 开通{rank}", 19, (213, 240, 251), "mm")
        progress = flight["progress"]
        draw.rounded_rectangle((370, 610, 910, 687), radius=14, fill=(8, 18, 37, 213), outline=(142, 211, 229, 158), width=2)
        _text(draw, (395, 635), stage, 19, GOLD, "lm")
        _text(draw, (885, 635), f"海拔 {state['height']:,} m    {progress:.0%}", 19, ICE, "rm")
        draw.rounded_rectangle((395, 657, 885, 669), radius=6, fill=(64, 94, 120, 191))
        draw.rounded_rectangle((395, 657, 395 + max(8, int(490 * progress)), 669), radius=6,
                               fill=(139, 236, 246, 255))
        if not state["auto"]:
            _text(draw, (640, 700), "飞升已暂停", 16, PALE, "mm")

    def _world_details(self, draw, state, cx, cy):
        if state["gust"]:
            direction = 1 if state["gust"] > 0 else -1
            speed = abs(state["gust"])
            for index in range(9):
                x = (index * 193 + state["clock"] * direction * (280 + speed)) % WIDTH
                y = 142 + index * 54 + math.sin(index) * 23
                draw.line((x, y, x + direction * (19 + speed * 0.19), y - 6),
                          fill=(181, 192, 195), width=2)
        chapter, clock = state["chapter"], state["clock"]
        if chapter in (6, 7):
            for index in range(12):
                x = (index * 157 + clock * 29) % WIDTH
                y = (index * 211 + clock * 11) % HEIGHT
                draw.ellipse((x, y, x + 3, y + 2), fill=(168, 118, 82))
        elif chapter in (10, 11):
            for index in range(6):
                x = (index * 241 + clock * 15) % WIDTH
                y = 90 + index * 87 + math.sin(clock * 0.7 + index) * 18
                draw.line((x, y, x + 26, y - 4), fill=(206, 214, 216), width=1)
        for index in (*CHECKPOINTS, len(LEDGES) - 1):
            ledge = LEDGES[index]
            x = (ledge.right - 45) - cx
            y = ledge.y - cy
            if not 0 <= y <= HEIGHT:
                continue
            draw.line((x, y + 3, x + 4, y - 51), fill=(80, 61, 46), width=10)
            draw.line((x + 2, y, x + 6, y - 50), fill=(140, 111, 80), width=2)
            if index != 0:
                draw.polygon([(x + 7, y - 50), (x + 40, y - 44), (x + 7, y - 32)],
                             fill=(192, 157, 86) if index != len(LEDGES) - 1 else (217, 188, 121))
            else:
                draw.line((x - 3, y - 26, x + 10, y - 22), fill=(169, 141, 96), width=4)
        water = WATER_Y - cy
        if water < HEIGHT:
            points = [(x, round(water + math.sin(x / 29 + state["clock"] * 2) * 2))
                      for x in range(0, WIDTH + 15, 12)]
            draw.polygon([*points, (WIDTH, HEIGHT), (0, HEIGHT)], fill=(50, 72, 72))
            draw.line(points, fill=(142, 154, 131), width=2)
        effects = state["effects"]
        if "guidance" in effects:
            guide = effects["guidance"]
            x, y = guide["x"] - cx, guide["y"] - cy
            draw.arc((x - 25, y - 12, x + 25, y + 9), 0, 360, fill=SAGE, width=3)
            draw.line((x, y - 20, x, y - 39), fill=SAGE, width=2)
        if "net" in effects:
            net = effects["net"]
            x, y = net["x"] - cx, net["y"] - cy
            points = [(x + t - 153, y + 24 * math.sin(t / 306 * math.pi)) for t in range(0, 307, 17)]
            draw.line(points, fill=SAGE, width=3)
            for px, py in points:
                draw.line((px, py, px, py + 8), fill=(122, 161, 139), width=2)
        plank = effects.get("step", {})
        if "ledge" in plank:
            ledge = plank["ledge"]
            x, y = ledge.x - cx, ledge.y - cy
            draw.rounded_rectangle((x, y - 4, x + ledge.width, y + 10), radius=7,
                                   fill=(104, 139, 147), outline=(200, 225, 220), width=2)
            for i in range(3):
                px = x + 17 + i * 47
                draw.ellipse((px, y + 12, px + 13, y + 25), outline=(172, 200, 203), width=2)
            _text(draw, (x + ledge.width / 2, y - 14), plank["by"], 14, SAGE, "ms")
        boat = effects.get("boat")
        if boat and not state["recovering"]:
            x = 110
            y = min(HEIGHT - 34, WATER_Y - cy) + math.sin(state["clock"] * 3) * 2
            self._boat(draw, x, y)
            _text(draw, (x, y - 46), f"{boat['by']} 号", 15, GOLD, "ms")

    @staticmethod
    def _fish(draw, x, y, angle, wag, scale=1.0):
        def point(px, py):
            dx, dy = rotate_offset(px * scale, py * scale, angle)
            return x + dx, y + dy

        draw.polygon([point(-19, 0), point(-37, -13 + wag), point(-32, 0), point(-37, 13 + wag)],
                     fill=(75, 123, 151), outline=(27, 54, 68))
        draw.polygon([point(-17, -9), point(-5, -20), point(3, -10)],
                     fill=(85, 131, 144), outline=(27, 54, 68))
        outline = [(-25, 0), (-17, -8), (-5, -12), (12, -10), (25, -5), (28, 0),
                   (23, 6), (12, 11), (-5, 12), (-18, 8)]
        draw.polygon([point(*p) for p in outline], fill=(99, 156, 169), outline=(26, 61, 75))
        draw.line([point(-17, 4), point(-4, 7), point(13, 6), point(22, 2)],
                  fill=(181, 220, 209), width=max(1, round(3 * scale)))
        draw.line([point(-5, -9), point(-2, 8)], fill=(227, 176, 96), width=max(1, round(3 * scale)))
        ex, ey = point(15, -3)
        r = 3.4 * scale
        draw.ellipse((ex - r, ey - r, ex + r, ey + r), fill=PALE, outline=(29, 63, 69))

    def _sabotage_art(self, frame, draw, state, cx, cy):
        effects, clock = state["effects"], state["clock"]
        fish = effects.get("torpedo")
        if fish:
            x, y, angle = fish["x"] - cx, fish["y"] - cy, fish["angle"]
            for i in range(7):
                phase = (clock * 8 + i / 7) % 1
                trail_x, trail_y = rotate_offset(-32 - 76 * phase, math.sin(i * 3.4) * phase * 13, angle)
                r = 1 + 4 * (1 - phase)
                px, py = x + trail_x, y + trail_y
                draw.ellipse((px-r, py-r, px+r, py+r), outline=(204, 229, 216), width=1)
            self._fish(draw, x, y, angle, 5 * math.sin(clock * 39))
        for key, life, ink in (("torpedo_blast", TORPEDO_BLAST_TIME, False), ("ink_cloud", INK_CLOUD_TIME, True)):
            hit = effects.get(key)
            if not hit:
                continue
            t = clamp((clock - hit["at"]) / life, 0, 1)
            layer = Image.new("RGBA", (288, 288))
            fx = ImageDraw.Draw(layer)
            fade = (1 - t) ** 1.4
            if ink:
                size = 26 + 58 * t ** 0.5
                for i in range(14):
                    angle = i * 2.39996
                    x = 144 + math.cos(angle) * size * (0.44 + i % 3 * 0.17)
                    y = 144 + math.sin(angle) * size * 0.66 - 17 * t
                    r = size * (0.21 + i % 4 * 0.052)
                    fx.ellipse((x-r, y-r, x+r, y+r), fill=(44 + 7 * (i % 3), 38, 84, round((164 + i % 5 * 11) * fade)))
            else:
                radius = 18 + 106 * t ** 0.7
                for delta, color in ((0, (243, 215, 155)), (-9, (182, 232, 221))):
                    r = max(3, radius + delta)
                    fx.ellipse((144-r, 144-r, 144+r, 144+r), outline=(*color, round(225 * fade)),
                               width=max(1, round(6 * fade)))
                for i in range(19):
                    angle = i * 2.39996
                    travel = radius * (0.56 + i % 6 * 0.112)
                    x = 144 + math.cos(angle) * travel + hit["side"] * t * 13
                    y = 144 + math.sin(angle) * travel - t * 17
                    r = (3 + i % 4 * 2) * (0.4 + fade)
                    fx.ellipse((x-r, y-r, x+r, y+r), fill=(192, 229, 219, round(95 * fade)),
                               outline=(247, 234, 190, round(235 * fade)), width=2)
                if t < 0.24:
                    r = 13 + 41 * t
                    fx.ellipse((144-r, 144-r, 144+r, 144+r), fill=(255, 232, 178, round(210 * (1 - t / 0.24))))
            _paste(frame, layer, hit["x"] - cx - 144, hit["y"] - cy - 144)

    def _player(self, frame, draw, state, x, y):
        facing = state["facing"]
        rotation = state["rotation"]
        character = self.character.frame(state)
        sprite = character.image
        if state["standing"] is not None:
            draw.ellipse((x - 62, y - 8, x + 58, y + 7), fill=(78, 67, 50))
        if state["rocket"]:
            self._thruster_flames(frame, draw, state, x, y, state["rocket"], big=True)
        elif state["nitro"]:
            self._thruster_flames(frame, draw, state, x, y, state["nitro"])
        def screen_point(point):
            dx, dy = rotate_offset(point[0], point[1] + TURN_CENTER_Y, rotation)
            return x + dx, y - TURN_CENTER_Y + dy

        sprite_x, sprite_y = screen_point((0, sprite.height / 2 - self.character.pivot_y))
        if rotation:
            sprite = sprite.rotate(-math.degrees(rotation), resample=Image.Resampling.BICUBIC, expand=True)
        cx, cy = state["camera"]
        wx, wy, ax, ay, contact = state["rod"]
        hx, hy, tx, ty = wx - cx, wy - cy, ax - cx, ay - cy
        rod_length = max(1, math.hypot(tx - hx, ty - hy))
        dx, dy = (tx - hx) / rod_length, (ty - hy) / rod_length
        nx, ny = -dy, dx
        other_x, other_y = hx + dx * min(25, rod_length * 0.38), hy + dy * min(25, rod_length * 0.38)
        free = free_hand_weight(state)
        if free:
            if state["finished"]:
                wave = math.sin(state["clock"] * 16)
                reach = (facing * (62 + 8 * wave), -165 + 5 * wave)
            else:
                reach = (-facing * 28, -105 + 12 * math.sin(state["clock"] * 19))
            rx, ry = screen_point(reach)
            other_x += (rx - other_x) * free
            other_y += (ry - other_y) * free
        bend = rotate_offset(-facing * 0.30, 1, rotation)
        self._sleeve(draw, screen_point(character.cuffs[1]), (other_x, other_y), bend, far=True)
        _paste(frame, sprite, sprite_x - sprite.width / 2, sprite_y - sprite.height / 2)
        cold = 0 if state["space"] else clamp((4 - state["temperature_c"]) / 15, 0, 1)
        age = state["clock"] % 1.82
        if cold and age < 0.74 and abs(rotation) < 0.2:
            opacity = cold * math.sin(math.pi * age / 0.74)
            mask = self.breath.getchannel("A").point([round(alpha * opacity) for alpha in range(256)])
            face_x, face_y = screen_point(character.face)
            face_x += facing * age * 30
            face_y -= age * 15
            frame.paste(self.breath, (round(face_x - 13), round(face_y - 13)), mask)
        self._sleeve(draw, screen_point(character.cuffs[0]), (hx, hy), bend)
        draw.line((hx, hy, tx, ty), fill=(62, 43, 32), width=10)
        draw.line((hx, hy - 1, tx, ty - 1), fill=(164, 112, 59), width=6)
        draw.line((hx, hy - 3, tx, ty - 3), fill=(223, 171, 99), width=2)
        hand_angle = math.atan2(dy, dx)
        if rod_length > 23 or free:
            self._hand(draw, other_x, other_y, hand_angle, free)
        self._hand(draw, hx, hy, hand_angle)
        if contact and state["rod_normal"]:
            normal_x, normal_y = state["rod_normal"]
            rim_x, rim_y = -normal_y, normal_x
            outer_left = (tx - rim_x * 13 - normal_x * 5, ty - rim_y * 13 - normal_y * 5)
            outer_right = (tx + rim_x * 13 - normal_x * 5, ty + rim_y * 13 - normal_y * 5)
            inner_left = (tx - rim_x * 7 + normal_x * 4, ty - rim_y * 7 + normal_y * 4)
            inner_right = (tx + rim_x * 7 + normal_x * 4, ty + rim_y * 7 + normal_y * 4)
            draw.polygon([outer_left, outer_right, inner_right, inner_left], fill=(48, 50, 45))
            draw.line((outer_left, outer_right), fill=(164, 143, 86), width=2)
        else:
            draw.polygon([(tx - dx * 9 + nx * 5, ty - dy * 9 + ny * 5),
                          (tx - dx * 9 - nx * 5, ty - dy * 9 - ny * 5),
                          (tx - nx * 15, ty - ny * 15),
                          (tx + nx * 15, ty + ny * 15)], fill=(55, 54, 50))
            draw.line((tx - nx * 15, ty - ny * 15, tx + nx * 15, ty + ny * 15),
                      fill=(131, 111, 77), width=3)
        if state["rod_impact"]:
            at, hit = state["rod_impact"]
            age = state["clock"] - at
            for i in range(5):
                travel = 12 + age * (82 + i * 11)
                spread = (i - 2) * travel * 0.34
                px = hit.x - cx + hit.nx * travel - hit.ny * spread
                py = hit.y - cy + hit.ny * travel + hit.nx * spread
                draw.line((px, py, px + hit.nx * 5, py + hit.ny * 5),
                          fill=GOLD if i % 2 else PALE, width=2)
        if "school" in state["effects"]:
            for i in range(9):
                wave = state["clock"] * 2.6 + i * 0.72
                px, py = x - facing * (85 + 19 * (i % 5)) + math.cos(wave) * 18, y - 95 + math.sin(wave) * 45 + i * 7
                self._fish(draw, px, py, .08 if facing > 0 else math.pi + .08, 2.5 * math.sin(wave * 3), .30)

    @staticmethod
    def _sleeve(draw, shoulder, hand, bend, *, far=False):
        sx, sy = shoulder
        hx, hy = hand
        distance = math.hypot(hx - sx, hy - sy)
        if distance < 7:
            return
        curve = clamp(16 - distance * 0.12, 4, 13)
        ex, ey = (sx + hx) / 2 + bend[0] * curve, (sy + hy) / 2 + bend[1] * curve
        reach = max(1, math.hypot(hx - ex, hy - ey))
        cuff = (hx + (ex - hx) * 8 / reach, hy + (ey - hy) * 8 / reach)
        arm = [shoulder, (ex, ey), cuff]
        draw.line(arm, fill=(19, 23, 41), width=11 if far else 13, joint="curve")
        draw.line(arm, fill=(42, 49, 75) if far else (52, 61, 99), width=8 if far else 10, joint="curve")
        draw.line((cuff, hand), fill=(232, 222, 217), width=10)
        draw.ellipse((cuff[0] - 2, cuff[1] - 2, cuff[0] + 2, cuff[1] + 2), fill=(252, 240, 231))

    @staticmethod
    def _hand(draw, x, y, angle, opening=0):
        draw.ellipse((x - 5, y - 6, x + 5, y + 6), fill=(239, 195, 170), outline=(141, 99, 92))
        if opening > 0.4:
            for offset in (-3, 0, 3):
                draw.line((x + offset, y - 2, x + offset * 1.8, y - 6 - opening * 4),
                          fill=(240, 201, 178), width=2)
        else:
            dx, dy = rotate_offset(4, 0, angle)
            draw.line((x - dx - dy * 0.45, y - dy + dx * 0.45,
                       x + dx - dy * 0.45, y + dy + dx * 0.45), fill=(188, 134, 119), width=1)

    def _thruster_flames(self, frame, draw, state, x, y, remaining, big=False):
        total = ROCKET_BURN if big else NITRO_BURN
        elapsed = max(0.0, total - remaining)
        clock, facing = state["clock"], state["facing"]
        scale = 1.58 if big else 1.0
        grow = clamp(elapsed / THRUST_GROW, 0, 1)
        tail = clamp(remaining / THRUST_TAIL, 0.15, 1.0)
        power = grow * (0.45 + 0.55 * tail)
        flicker = 0.84 + 0.16 * math.sin(clock * 23.3)
        if big:
            outer, mid, soft, core, spark = (104, 158, 202), ICE, (198, 230, 248), (250, 252, 244), (240, 248, 255)
        else:
            outer, mid, soft, core, spark = (229, 124, 92), CORAL, (252, 198, 138), (255, 242, 205), (255, 224, 168)
        for color, radius, boost in ((outer, 92 if big else 72, 1.15), (core, 38 if big else 30, 0.6)):
            glow = _radial_glow(color, radius)
            level = clamp(power * flicker * boost * (1.2 if big else 1.0), 0, 1)
            mask = glow.getchannel("A").point(lambda value, k=level: round(value * k))
            frame.paste(glow, (round(x - glow.width / 2), round(y + 8 - glow.height / 2)), mask)
        if big:
            left, top = round(x - 214), round(y - 152)
            layer = Image.new("RGBA", (428, 448), (0, 0, 0, 0))
        else:
            left, top = round(x - 150), round(y - 92)
            layer = Image.new("RGBA", (300, 344), (0, 0, 0, 0))
        fx = ImageDraw.Draw(layer)
        nx, ny = x - left, y - top + 3
        if elapsed < THRUST_IGNITE:
            self._ignition_burst(fx, nx, ny, elapsed / THRUST_IGNITE, outer, core, scale)
        self._thruster_smoke(fx, clock, nx, ny, power, scale, big)
        self._thruster_sparks(fx, clock, nx, ny, power, scale, facing, spark, big)
        frame.paste(layer, (left, top), layer)
        span = 40 * scale
        reach = (66 if big else 64) * scale * (0.5 + 0.5 * tail) * grow * flicker
        peak_x = x + math.sin(clock * 17) * 3 - facing * 4
        draw.polygon([(x - span, y + 4), (x - span * 0.6, y + 4 + reach * 0.42),
                      (x - span * 0.2, y + 4 + reach * 0.8), (peak_x, y + 4 + reach),
                      (x + span * 0.32, y + 4 + reach * 0.78), (x + span * 0.68, y + 4 + reach * 0.36),
                      (x + span, y + 4)], fill=outer)
        for index in range(5):
            born = clamp((elapsed - index * 0.03) / THRUST_GROW, 0, 1)
            sway = math.sin(clock * 22 + index * 1.9) * 3.6 + math.sin(clock * 41 + index * 0.8) * 1.6
            start = x + (index * 15 - 30) * scale
            length = (30 + (index % 3) * 16) * scale * (0.55 + 0.45 * tail) * born * flicker
            tip_x = start + 3 + sway - facing * 6 * born
            base = 7.2 * scale
            draw.polygon([(start - base, y + 4), (tip_x, y + 4 + length), (start + base, y + 4)],
                         fill=mid)
            draw.polygon([(start - base * 0.66, y + 4), (tip_x + sway * 0.35, y + 4 + length * 0.66),
                          (start + base * 0.66, y + 4)], fill=soft)
            draw.polygon([(start - 2.8 * scale, y + 4), (tip_x + sway * 0.5, y + 4 + length * 0.38),
                          (start + 2.8 * scale, y + 4)], fill=core)
        for index in range(3 if big else 2):
            phase = (clock * 3.1 + index * 0.43) % 1.0
            ember_x = x + math.sin(clock * 9 + index * 2.2) * 15 * scale
            ember_y = y + 8 + phase * (88 if big else 70) * scale
            draw.line((ember_x, ember_y, ember_x + 1.5, ember_y + 4 + (index % 2) * 3), fill=spark)

    @staticmethod
    def _ignition_burst(fx, nx, ny, t, outer, core, scale):
        fade = (1 - t) ** 1.5
        flash = clamp(1 - t / 0.35, 0, 1)
        if flash > 0:
            radius = (10 + 26 * t) * scale
            fx.ellipse((nx - radius, ny - radius * 0.6, nx + radius, ny + radius * 0.6),
                       fill=(*core, round(175 * flash)))
        rx = (30 + 110 * t) * scale
        ry = rx * 0.62
        fx.ellipse((nx - rx, ny - ry, nx + rx, ny + ry),
                   outline=(*outer, round(165 * fade)), width=3)
        inner = rx * 0.55
        fx.ellipse((nx - inner, ny - inner * 0.62, nx + inner, ny + inner * 0.62),
                   outline=(*core, round(140 * fade)), width=2)
        for index in range(8):
            angle = index * math.pi / 4 + 0.35
            r0 = (14 + 40 * t) * scale
            r1 = r0 + (12 + 30 * fade) * scale
            fx.line((nx + math.cos(angle) * r0 * 1.25, ny + math.sin(angle) * r0 * 0.7,
                     nx + math.cos(angle) * r1 * 1.25, ny + math.sin(angle) * r1 * 0.7),
                    fill=(*core, round(205 * fade)), width=2)

    @staticmethod
    def _thruster_smoke(fx, clock, nx, ny, power, scale, big):
        count = 6 if big else 4
        for index in range(count):
            phase = (clock * (1.3 if big else 1.05) + index / count) % 1.0
            age = phase * 1.15
            side = -1 if index % 2 else 1
            px = nx + side * (6 + index * 5) * scale + math.sin(clock * 2.1 + index * 1.7) * 3
            py = ny + 6 + age * (86 if big else 66) * scale
            radius = (4.2 + age * (9.5 if big else 7.5)) * scale
            alpha = round(142 * (1 - phase) ** 1.5 * (0.4 + 0.6 * power))
            if alpha > 6:
                fx.ellipse((px - radius, py - radius, px + radius, py + radius),
                           fill=(136, 141, 137, alpha))

    @staticmethod
    def _thruster_sparks(fx, clock, nx, ny, power, scale, facing, color, big):
        count = round((9 if big else 6) * (0.35 + 0.65 * power))
        for index in range(count):
            phase = (clock * (2.8 + (index % 3) * 0.55) + index * 0.37) % 1.0
            angle = math.pi * 0.5 + (index - count / 2) * 0.3
            speed = (70 + (index * 31) % 62) * scale
            px = nx + math.cos(angle) * speed * phase * 0.75 - facing * 7 * phase
            py = ny + 2 + math.sin(angle) * speed * phase + 44 * scale * phase * phase
            fade = (1 - phase) ** 1.3
            streak = 4 + round(5 * fade)
            fx.line((px, py, px - math.cos(angle) * streak, py - math.sin(angle) * streak),
                    fill=(*color, round(30 + 220 * fade * power)), width=2)

    def _rescue(self, draw, state, x, cy):
        y = min(HEIGHT - 38, state["y"] - cy)
        t = state["recovery_left"]
        if not state["boat_riding"]:
            r = 22 + 22 * (1.5 - min(t, 1.5))
            draw.arc((x - r, y - 12, x + r, y + 12), 0, 360, fill=(182, 215, 211), width=3)
            return
        x = x - clamp((t - 0.9) * 420, 0, 500)
        self._boat(draw, x, y)

    def _boat(self, draw, x, y):
        draw.polygon([(x - 65, y - 17), (x + 65, y - 17), (x + 43, y + 10), (x - 46, y + 10)],
                     fill=(150, 91, 46), outline=(225, 183, 116), width=3)
        draw.rectangle((x - 26, y - 42, x + 23, y - 18), fill=(218, 195, 145))
        draw.rectangle((x - 12, y - 38, x + 11, y - 27), fill=(54, 76, 78))
        draw.line((x + 12, y - 43, x + 12, y - 61), fill=(216, 196, 157), width=2)
        draw.polygon([(x + 12, y - 60), (x + 36, y - 53), (x + 12, y - 48)], fill=(185, 103, 62))

    def _gift_panel(self, draw, frame, top, state):
        groups = (
            ("援助", SAGE, HELP_GIFTS),
            ("强力", ICE, POWER_GIFTS),
            ("捣乱", CORAL, SABOTAGE_GIFTS),
            ("关注", GOLD, FOLLOW_EFFECTS),
            ("大航海", GOLD, GUARD_EFFECTS),
        )
        names = {**state["gifts"], "nitro": "新关注", "ascension": "上舰"}
        effects = state["effects"]
        right = 1247
        effect_width = round(max(_font(14).getlength(effect)
                                 for _, _, gifts in groups for effect in gifts.values()))
        effect_x = right - 48
        icon_x = effect_x - effect_width - ICON_SIZE - 5
        y = top
        for title, color, gifts in groups:
            _text(draw, (icon_x, y), title, 12, color)
            y += 16
            for kind, effect in gifts.items():
                name = names[kind]
                if kind == "nitro":
                    draw.ellipse((icon_x, y + 1, icon_x + ICON_SIZE - 1, y + ICON_SIZE),
                                 outline=GOLD, width=2)
                    _text(draw, (icon_x + ICON_SIZE // 2, y + 1 + ICON_SIZE // 2),
                          "+", 11, GOLD, "mm")
                elif kind == "ascension":
                    x = icon_x + ICON_SIZE / 2
                    draw.polygon([(x, y + 1), (x + 3, y + 8), (x + 8, y + 10), (x + 3, y + 12),
                                  (x, y + 18), (x - 3, y + 12), (x - 8, y + 10), (x - 3, y + 8)],
                                 fill=GOLD)
                else:
                    icon = self.gift_icons.get(name) if name else None
                    if icon is not None:
                        _paste(frame, icon, icon_x, y + 1)
                    elif kind == "torpedo":
                        self._fish(draw, icon_x + 10, y + 10, -0.2, 0, 0.26)
                    elif kind == "ink":
                        draw.ellipse((icon_x + 1, y + 4, icon_x + 16, y + 17), fill=(107, 80, 147), outline=(190, 144, 211))
                        draw.ellipse((icon_x + 6, y + 7, icon_x + 9, y + 10), fill=(230, 196, 240))
                    else:
                        draw.ellipse((icon_x, y + 1, icon_x + ICON_SIZE - 1, y + ICON_SIZE),
                                     outline=(150, 150, 140), width=1)
                        _text(draw, (icon_x + ICON_SIZE // 2, y + 1 + ICON_SIZE // 2),
                              "?", 10, (170, 170, 160), "mm")
                center = y + 1 + ICON_SIZE // 2
                _text(draw, (effect_x, center), effect, 14, color, "rm")
                status = None
                status_color = SOFT
                if kind == "nitro" and state["nitro"]:
                    status, status_color = f"加速 {math.ceil(state['nitro'])}s", GOLD
                elif kind == "nitro":
                    status, status_color = "免费", SOFT
                elif kind == "ascension":
                    status, status_color = "上舰", GOLD
                elif kind == "rocket" and state["rocket"]:
                    status, status_color = "喷发中", ICE
                elif kind == "magnet" and kind in effects:
                    status, status_color = f"剩{effects[kind]['jumps']}跳", ICE
                elif kind == "school" and kind in effects:
                    status, status_color = f"护航{effects[kind]['jumps']}跳", SAGE
                elif kind == "step" and "ledge" in effects.get(kind, {}):
                    status, status_color = "已成形", SAGE
                elif kind == "torpedo" and kind in effects:
                    status, status_color = "来袭", CORAL
                elif kind == "torpedo" and "torpedo_blast" in effects:
                    status, status_color = "命中", CORAL
                elif kind == "ink" and "ink_cloud" in effects:
                    status, status_color = "墨雾", CORAL
                elif kind in effects:
                    status, status_color = "待命", GOLD
                if status:
                    _text(draw, (right, center), status, 11, status_color, "rm")
                y += GIFT_ROW_H

    def _weather_icon(self, draw, x, y, kind, color):
        cx, cy = x + 8, y + 8
        if kind == "clear":
            draw.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), outline=color, width=1)
            for dx, dy in ((0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1)):
                draw.line((cx + dx * 5, cy + dy * 5, cx + dx * 7, cy + dy * 7), fill=color)
        elif kind in ("tail", "head"):
            direction = 1 if kind == "tail" else -1
            for offset in (4, 8, 12):
                start, end = (x + 2, x + 12) if direction > 0 else (x + 12, x + 2)
                draw.line((start, y + offset, end, y + offset), fill=color)
                draw.line((end, y + offset, end - direction * 3, y + offset - 2), fill=color)
                draw.line((end, y + offset, end - direction * 3, y + offset + 2), fill=color)
        elif kind == "gusty":
            for offset in (5, 9, 13):
                draw.line(((x + 1, y + offset), (x + 5, y + offset - 2),
                           (x + 9, y + offset + 1), (x + 13, y + offset - 1)),
                          fill=color, joint="curve")
        elif kind == "storm":
            draw.arc((x + 1, y + 1, x + 13, y + 10), 180, 360, fill=color)
            draw.line((x + 1, y + 6, x + 13, y + 6), fill=color)
            draw.line((x + 8, y + 7, x + 5, y + 12, x + 9, y + 12, x + 7, y + 16), fill=color)
        elif kind == "fog":
            for offset in (4, 8, 12):
                draw.line(((x + 1, y + offset), (x + 5, y + offset - 1),
                           (x + 9, y + offset + 1), (x + 14, y + offset)),
                          fill=color, joint="curve")
        elif kind == "blizzard":
            for angle in (0, math.pi / 3, 2 * math.pi / 3):
                dx, dy = math.cos(angle) * 6, math.sin(angle) * 6
                draw.line((cx - dx, cy - dy, cx + dx, cy + dy), fill=color)
                for side in (-1, 1):
                    tip_x, tip_y = cx + dx * side, cy + dy * side
                    draw.line((tip_x, tip_y, tip_x - dx * 0.35 - dy * 0.25,
                               tip_y - dy * 0.35 + dx * 0.25), fill=color)
                    draw.line((tip_x, tip_y, tip_x - dx * 0.35 + dy * 0.25,
                               tip_y - dy * 0.35 - dx * 0.25), fill=color)

    def _hud(self, draw, frame, state):
        _text(draw, (31, 27), TITLE, 25)
        _text(draw, (33, 60), state["zone"], 16, SOFT)
        hours, rest = divmod(int(state["clock"]), 3600)
        minutes, seconds = divmod(rest, 60)
        elapsed = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        _text(draw, (33, 85), elapsed, 16, SOFT)
        _text(draw, (33, 107), state["landmark"] or state["terrain"], 17, GOLD)
        _text(draw, (33, 130), f"失手 {state['misses']}   翻回 {state['comebacks']}", 16, SOFT)
        weather = state.get("weather") or {}
        if weather.get("enabled"):
            color = WEATHER_COLORS.get(weather.get("kind"), SOFT)
            self._weather_icon(draw, 33, 152, weather.get("kind", "clear"), color)
            _text(draw, (57, 152), f"天气 {weather.get('name', '')} · {weather.get('hint', '')}",
                  15, color)
        temperature = state["temperature_c"]
        _text(draw, (33, 175 if weather.get("enabled") else 152), f"气温 {temperature:.1f} °C",
              16, ICE if temperature <= 0 else SOFT)
        _text(draw, (1247, 30), f"当前 {state['height']:02d} m   最高 {state['best']:02d} m", 19, PALE, "rt")
        guidance, air, net = (state["votes"][name] for name in ("指路", "打气", "接住"))
        effects = state["effects"]
        votes = (f"指路  {'亮灯' if 'guidance' in effects else f'{guidance[0]}/{guidance[1]}'}    "
                 f"打气  {'就绪' if 'air' in effects else f'{air[0]}/{air[1]}'}    "
                 f"接住  {'已张网' if 'net' in effects else f'{net[0]}/{net[1]}'}")
        _text(draw, (1247, 60), votes, 15, SAGE, "rt")
        if state["gust"]:
            _text(draw, (886, 90), "阵风向右" if state["gust"] > 0 else "阵风向左", 16, GOLD, "rt")
        self._gift_panel(draw, frame, 83, state)
        if state["notice"]:
            notice = state["notice"]
            accent = CORAL if any(word in notice for word in (
                "打滑", "掉回下层", "落水到底", "没够到", "逆风", "捣乱", "过头", "力气不够", "没站稳", "快翻了", "鱼雷", "墨团")) else GOLD
            right = max(281, 54 + round(draw.textlength(notice, font=_font(18))))
            draw.rounded_rectangle((26, 619, right, 661), radius=8, fill=INK)
            draw.rounded_rectangle((26, 619, 31, 661), radius=2, fill=accent)
            _text(draw, (43, 640), notice, 18, accent, "lm")
        if state["ufo"]:
            _text(draw, (640, 673), "UFO 牵引 · 正在送往更高平台", 18, ICE, "mm")
        elif state["charging"]:
            x, y = 497, 689
            draw.rounded_rectangle((x, y, x + 285, y + 9), radius=4, fill=(63, 64, 54))
            draw.rounded_rectangle((x, y, x + max(6, round(285 * state["power"])), y + 9),
                                   radius=4, fill=GOLD)
            _text(draw, (640, 675), f"{state['motion']} · 蓄力 {state['power']:.0%}", 15, GOLD, "mm")
        elif state["motion"]:
            _text(draw, (640, 675), state["motion"], 15, PALE, "mm")
        if state["finished"]:
            flight = state["ascension"]
            supporters = flight["supporters"] if flight else ()
            left = 414 if supporters else 455
            bottom = 461 + 20 * (len(supporters) - 1) if supporters else 418
            draw.rounded_rectangle((left, 270, WIDTH - left, bottom), radius=14, fill=INK, outline=GOLD, width=2)
            _text(draw, (640, 318), "大肥鱼爬出海了", 29, PALE, "mm")
            _text(draw, (640, 365),
                  f"用时 {elapsed}  ·  最大落差 {state['fall']} m", 17, SOFT, "mm")
            _text(draw, (640, 393), f"{state['result_left']} 秒后开始下一局", 15, SOFT, "mm")
            if supporters:
                lead, rank = supporters[0]
                _text(draw, (640, 431), f"感谢{lead}开通{rank} · 助力飞升", 17, GOLD, "mm")
                for i, (name, rank) in enumerate(supporters[1:]):
                    _text(draw, (640, 452 + i * 20), f"感谢{name}开通{rank}", 15, SOFT, "mm")
        if not state["auto"]:
            _text(draw, (640, 656), "自动攀爬已暂停", 17, PALE, "mm")

"""Cinematic rendering for the audience-triggered flight to the summit."""

import math
import random

import numpy as np
from PIL import Image, ImageDraw, ImageOps

from climb import HEIGHT, WIDTH, clamp, rotate_offset


class AscensionEffects:
    def __init__(self, assets):
        with Image.open(assets / "ascension-jet.webp") as source:
            jet = source.convert("RGBA")
            jet.thumbnail((382, 362), Image.Resampling.LANCZOS)
        self.jets = {1: jet, -1: ImageOps.mirror(jet)}
        self.plate = self._sky_plate()
        rng = random.Random(3259)
        self.stars = [(rng.uniform(0, math.tau), rng.random(), rng.uniform(0.64, 1.25), rng.random())
                      for _ in range(278)]
        self.confetti = [(rng.uniform(180, 1100), rng.random(), rng.uniform(2.1, 5), rng.uniform(-95, 95))
                         for _ in range(103)]

    @staticmethod
    def _sky_plate():
        y, x = np.ogrid[:HEIGHT, :WIDTH]
        glow = np.exp(-(((x - 817) / 540) ** 2 + ((y - 120) / 366) ** 2))
        ribbon = np.exp(-((0.57 * x + y - 590) / 220) ** 2)
        base = np.array([5, 13, 35]) + glow[..., None] * np.array([26, 84, 110])
        base += ribbon[..., None] * np.array([2, 17, 36])
        return Image.fromarray(base.astype(np.uint8), "RGB")

    def tunnel(self, elapsed):
        frame = self.plate.copy()
        draw = ImageDraw.Draw(frame, "RGBA")
        vx, vy = 821 + 31 * math.sin(elapsed * 1.5), 122 + 15 * math.sin(elapsed * 2.1)
        for i, (angle, offset, speed, tone) in enumerate(self.stars):
            t = (elapsed * (0.52 + speed * 0.20) + offset) % 1
            dx, dy = math.cos(angle), math.sin(angle) * 0.76
            dist = 32 + 1330 * t * t
            x, y = vx + dx * dist, vy + dy * dist
            if not -150 < x < WIDTH + 150 or not -150 < y < HEIGHT + 150:
                continue
            length = (12 + 163 * t * t) * speed
            color = (255, 221, 157) if tone > 0.84 else (140, 231, 255)
            width = 1 if t < 0.42 else 2 + i % 3
            draw.line((x, y, x + dx * length, y + dy * length),
                      fill=(*color, round(65 + 166 * t)), width=width)
        for i in range(5):
            t = (elapsed * 0.57 + i / 5) % 1
            radius = 39 + 570 * t * t
            rw, rh = radius * 1.32, radius * 0.68
            draw.arc((vx - rw, vy - rh, vx + rw, vy + rh), 42, 306,
                     fill=(130, 232, 248, round(160 * (1 - t))), width=max(1, round(5 * t)))
        return frame

    def aircraft(self, frame, x, y, elapsed, facing, size=1.0, power=1.0):
        image = self.jets[facing]
        width, height = image.size
        if size != 1:
            image = image.resize((round(width * size), round(height * size)), Image.Resampling.LANCZOS)
        bank = facing * (0.10 * math.sin(elapsed * 3.3) + 0.025 * math.sin(elapsed * 7.8))
        draw = ImageDraw.Draw(frame, "RGBA")
        dx, dy = rotate_offset(-facing * 0.78, 0.63, bank)
        nozzles = []
        for i, (px, py) in enumerate(((0.168, 0.837), (0.271, 0.902))):
            ox, oy = rotate_offset((px - 0.5) * facing * width * size, (py - 0.5) * height * size, bank)
            engine_x, engine_y = x + ox, y + oy
            nozzles.append((engine_x, engine_y))
            self._exhaust(draw, engine_x, engine_y, dx, dy, elapsed, i, power)
        image = image.rotate(-math.degrees(bank), resample=Image.Resampling.BICUBIC, expand=True)
        frame.paste(image, (round(x - image.width / 2), round(y - image.height / 2)), image)
        for engine_x, engine_y in nozzles:
            for radius, color, alpha in ((19, (52, 196, 251), 163), (11, (163, 243, 246), 213), (5, (255, 240, 176), 233)):
                r = radius * size * (0.65 + power * 0.35)
                draw.ellipse((engine_x - r, engine_y - 1.14 * r, engine_x + r, engine_y + 1.14 * r),
                             fill=(*color, round(alpha * (0.35 + power * 0.65))))

    @staticmethod
    def _exhaust(draw, x, y, dx, dy, time, engine, power):
        flicker = 0.91 + 0.09 * math.sin(time * 38 + engine * 2)
        length = (85 + 450 * power) * flicker
        spread = 12 + 12 * power
        nx, ny = -dy, dx
        for color, reach, width in (((36, 121, 225, 82), 1.23, 2.2), ((54, 196, 248, 170), 1, 1.36),
                                    ((153, 242, 247, 225), 0.77, 0.81), ((255, 229, 161, 240), 0.51, 0.47),
                                    ((255, 254, 234, 251), 0.23, 0.28)):
            broad = spread * width
            draw.polygon([(x - nx * broad, y - ny * broad),
                          (x + dx * length * reach * 0.22 - nx * broad * 1.22,
                           y + dy * length * reach * 0.22 - ny * broad * 1.22),
                          (x + dx * length * reach, y + dy * length * reach),
                          (x + dx * length * reach * 0.25 + nx * broad * 1.14,
                           y + dy * length * reach * 0.25 + ny * broad * 1.14),
                          (x + nx * broad, y + ny * broad)], fill=color)
        for i in range(21):
            t = (time * 3.0 + i * 0.618) % 1
            drift = math.sin(i * 3.4) * (10 + t * 41)
            tail = length * (0.16 + t)
            px, py = x + dx * tail + nx * drift, y + dy * tail + ny * drift
            draw.line((px, py, px + dx * (8 + t * 19), py + dy * (8 + t * 19)),
                      fill=(255, 230, 183, round(222 * (1 - t))), width=2)

    @staticmethod
    def shockwave(frame, x, y, age):
        draw = ImageDraw.Draw(frame, "RGBA")
        for delay, color in ((0, (255, 229, 160)), (0.16, (142, 236, 251)), (0.3, (250, 228, 155))):
            t = (age - delay) / 0.78
            if not 0 <= t < 1:
                continue
            r = 24 + 640 * t ** 0.86
            alpha = round((1 - t) ** 1.7 * 217)
            draw.ellipse((x - r, y - 0.53 * r, x + r, y + 0.53 * r),
                         outline=(*color, alpha), width=max(2, round(10 * (1 - t))))

    def celebration(self, frame, age):
        if age > 5.4:
            return
        draw = ImageDraw.Draw(frame, "RGBA")
        if age < 1.05:
            self.shockwave(frame, WIDTH / 2, 495, age)
        palette = ((254, 205, 110), (123, 225, 254), (240, 162, 162), (218, 243, 210))
        for i, (start_x, start, size, sway) in enumerate(self.confetti):
            t = age - start * 1.9
            if not 0 <= t <= 3.5:
                continue
            x = start_x + sway * t + math.sin(t * 5 + i) * 13
            y = -36 + 62 * t + 51 * t * t
            wx = size * math.sin(t * 9 + i)
            draw.polygon([(x - wx, y), (x + wx, y - size), (x + wx + 3, y + size), (x - wx + 3, y + size * 2)],
                         fill=(*palette[i % 4], round(235 * min(1, 3.5 - t))))

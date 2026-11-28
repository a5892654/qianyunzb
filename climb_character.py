"""Frame animation for the in-game climber. The rod remains anchored in world space."""

from dataclasses import dataclass
import json

from PIL import Image, ImageOps

from climb import clamp


ATLAS_NAME = "character-frames"

# The timestamps are seconds unless the caller supplies charge or vault progress.
LOOK = ((0, "idle"), (0.36, "look"), (1.38, "idle"), (2.5, "look"))
BRACE = ((0, "look"), (0.11, "idle"), (0.24, "brace"))
CHARGE = ((0, "brace"), (0.32, "step"), (0.76, "charge"))
LAUNCH = ((0, "charge"), (0.034, "step"), (0.071, "release"), (0.147, "rise"))
ASCENT = ((0, "rise"), (0.33, "release"), (0.52, "look"))
DESCENT = ((0, "release"), (0.55, "look"), (0.71, "brace"), (0.86, "step"))
VAULT = ((0, "pull"), (0.14, "step"), (0.28, "tuck"), (0.65, "charge"),
         (0.78, "release"), (0.90, "look"))
PULL = ((0, "brace"), (0.09, "pull"), (0.24, "tuck"), (0.41, "release"))
SCOOT = ((0, "idle"), (0.07, "step"), (0.19, "brace"), (0.25, "idle"))
BALANCE = ((0, "step"), (0.10, "balance"), (0.25, "brace"), (0.33, "balance"), (0.44, "drop"))
FALL = ((0, "drop"), (0.18, "balance"), (0.31, "drop"), (0.51, "tuck"))
LAND = ((0, "brace"), (0.065, "impact"), (0.17, "charge"), (0.26, "step"),
        (0.37, "brace"), (0.46, "idle"))
SOFT_LAND = ((0, "brace"), (0.06, "step"), (0.17, "brace"), (0.28, "look"))
SUMMIT = ((0, "impact"), (0.12, "release"), (0.28, "smile"), (0.84, "look"), (1.05, "smile"))


def _keyframe(sequence, time):
    return next(frame for start, frame in reversed(sequence) if time >= start)


def character_frame_name(state):
    phase, age = state["animation"]
    match phase:
        case "look":
            return _keyframe(LOOK, age % 3.4)
        case "brace":
            return _keyframe(BRACE, age)
        case "charge":
            return _keyframe(CHARGE, state["power"])
        case "launch":
            return _keyframe(LAUNCH, age)
        case "air":
            return _keyframe(ASCENT if state["vy"] < -35 else DESCENT, age)
        case "thrust":
            return _keyframe(ASCENT, age % 0.77)
        case "vault":
            return _keyframe(VAULT, age)
        case "pull":
            return _keyframe(PULL, age)
        case "scoot":
            return _keyframe(SCOOT, state["clock"] % (1 / 3))
        case "balance":
            return _keyframe(BALANCE, age)
        case "blast":
            return _keyframe(FALL, age)
        case "fall":
            return _keyframe(FALL, age % 0.72)
        case "land":
            return _keyframe(LAND if state["landing_force"] > 0.42 else SOFT_LAND, age)
        case "summit":
            return _keyframe(SUMMIT, min(age, 1.05))
    return "idle"


def free_hand_weight(state):
    phase, age = state["animation"]
    if phase == "balance":
        return clamp(age * 8, 0, 1) * 0.90
    if phase in ("fall", "blast"):
        return 0.72
    if phase == "summit":
        return clamp((age - 0.16) * 5, 0, 1)
    return 0.0


@dataclass(frozen=True, slots=True)
class CharacterFrame:
    image: Image.Image
    cuffs: tuple[tuple[float, float], tuple[float, float]]
    face: tuple[float, float]


class ClimbCharacter:
    def __init__(self, directory):
        data = json.loads((directory / f"{ATLAS_NAME}.json").read_text(encoding="utf-8"))
        width, height = data["cell_size"]
        self.pivot_y = data["pivot_y"]
        self.frames = {}
        with Image.open(directory / f"{ATLAS_NAME}.webp") as atlas:
            for name, info in data["frames"].items():
                col, row = info["cell"]
                left, top = col * width, row * height
                image = atlas.crop((left, top, left + width, top + height)).convert("RGBA")
                for facing in (1, -1):
                    def local(point):
                        return (point[0] - width / 2) * facing, point[1] - self.pivot_y

                    self.frames[name, facing] = CharacterFrame(image if facing == 1 else ImageOps.mirror(image),
                                                                tuple(local(pt) for pt in info["cuffs"]),
                                                                local(info["face"]))

    def frame(self, state):
        return self.frames[character_frame_name(state), state["facing"]]

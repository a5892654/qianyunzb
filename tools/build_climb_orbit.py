"""Add the orbital scenery and editable UFO to the continuous Blender world."""

from math import cos, pi, sin, tau
import random

import bpy

from build_climb_construction import box, cylinder, member, mesh
from climb_course import scenery_height


def _lathe(collection, name, profile, materials, inks, segments=32):
    vertices = [(r * cos(tau * i / segments), r * sin(tau * i / segments), z)
                for z, r in profile for i in range(segments)]
    faces = [(row + i, row + (i + 1) % segments, row + segments + (i + 1) % segments, row + segments + i)
             for row in range(0, (len(profile) - 1) * segments, segments) for i in range(segments)]
    item = mesh(collection, name, vertices, faces, materials[0])
    for material in materials[1:]:
        item.data.materials.append(material)
    for polygon in item.data.polygons:
        polygon.material_index = inks[polygon.index // segments]
        polygon.use_smooth = True
    return item


def _sphere(collection, name, center, scale, materials, seed, *, bands=18, segments=40):
    profile = [(sin(pi * (r / bands - .5)), max(.001, cos(pi * (r / bands - .5)))) for r in range(bands + 1)]
    obj = _lathe(collection, name, profile, materials, [0] * bands, segments)
    obj.location, obj.scale = center, scale
    tint = obj.data.color_attributes.new(name="OrbitTint", type="FLOAT_COLOR", domain="POINT")
    colors = [list(mat["srgb"]) for mat in materials]
    for i, point in enumerate(tint.data):
        row, column = divmod(i, segments)
        u, v = column * tau / segments, row * pi / bands
        land = .49 + .19 * sin(3 * u + sin(7 * v + seed)) + .16 * sin(8 * u - v * 13 + seed)
        clouds = .18 * sin(25 * v + seed + 2.5 * cos(4 * u)) + .11 * cos(11 * u + 33 * v)
        level = min(len(colors) - 1.001, max(0, (land + clouds) * (len(colors) - 1)))
        index, amount = int(level), level % 1
        point.color = tuple((a + (b - a) * amount) / 255 for a, b in zip(colors[index], colors[index + 1])) + (1.,)
    for face in obj.data.polygons:
        row, column = divmod(face.index, segments)
        u, v = column * tau / segments, row * pi / bands
        detail = sin(3 * u + sin(8 * v + seed)) * .33 + sin(8 * u - v * 13 + seed) * .17
        stripes = .52 + .20 * sin(21 * v + seed + .9 * cos(2 * u)) + detail
        face.material_index = min(len(materials) - 1, int(max(0, stripes) * len(materials)))
    obj["surface_style"] = 4
    return obj


def _fragment(collection, name, center, radius, materials, rng):
    # Irregular convex hull with a bright mineral seam and dark chipped faces.
    rings = (-1.0, -.46, .06, .63, .92)
    verts = [(cos(tau * i / 8) * radius * (r * rng.uniform(.76, 1.22)),
              sin(tau * i / 8) * radius * (r * rng.uniform(.68, 1.17)),
              (z + rng.uniform(-.12, .12)) * radius * .66)
             for z, r in zip(rings, (.03, .81, 1.0, .78, .034)) for i in range(8)]
    faces = [(a + i, a + (i + 1) % 8, a + (i + 1) % 8 + 8, a + i + 8)
             for a in range(0, 32, 8) for i in range(8)]
    obj = mesh(collection, name, verts, faces, materials[0])
    obj.location = center
    obj.rotation_euler = (rng.random() * .5, rng.random() * .7, rng.random() * tau)
    for material in materials[1:]:
        obj.data.materials.append(material)
    for face in obj.data.polygons:
        face.material_index = rng.choices(range(len(materials)), weights=(4, 5, 2, .7))[0]
    obj["surface_style"] = 4


def _station(collection, center, metal, shade, solar, light):
    x, y, z = center
    parts = [cylinder(collection, "Orbital station · pressure hull", center, 7.4, 30, metal, 24, "Y"),
             cylinder(collection, "Orbital station · forward airlock", (x, y - 17, z), 4.4, 4, shade, 24, "Y"),
             cylinder(collection, "Orbital station · navigation lens", (x, y - 19.1, z), 2.1, .35, light, 24, "Y"),
             member(collection, "Solar wing support", (x - 38, y, z - 2), (x + 38, y, z + 2), 1.2, 1.0, metal)]
    for side in (-1, 1):
        for panel in range(5):
            px = x + side * (14 + panel * 5.2)
            parts.append(box(collection, "Framed solar cell", (px, y - 1.2, z), (4.8, 1.2, 10.8), metal, bevel=0))
            for row in range(4):
                parts.append(box(collection, "Solar glass", (px, y - 1.86, z + (row - 1.5) * 2.55),
                                 (4.28, .16, 2.23), solar, bevel=0))
    for part in parts:
        part["surface_style"] = 5 if part.data.materials[0] == light else 4


def orbit_world(scene, palette):
    collection = bpy.data.collections.new("05 · Atmosphere into orbit")
    scene.collection.children.link(collection)
    rng = random.Random(64120)
    _sphere(collection, "Earth · ocean, continents and clouds", (-84, 525, 156), (273, 156, 111),
            palette("122f55", "184474", "236ca0", "438b99", "81abc2", "c8dde0"), 3.2, bands=38, segments=76)
    moon = _sphere(collection, "Ringed moon · banded limestone", (127, 415, 432), (43, 42, 43),
                   palette("626681", "8d8ba8", "aaa1b5", "cec4c7", "e8d8cb"), 2.1)
    rings = _lathe(collection, "Ringed moon · ice rings", [(0, r) for r in (49, 53, 64, 68, 78)],
                   palette("4b5977", "7e8cb0", "66789b", "a5a9c5"), [0, 1, 2, 3], 96)
    rings.location = moon.location
    rings.rotation_euler = (pi * .28, -.21, .15)
    rings["surface_style"] = 4
    # Back faces of the ring are visible above the orbital plane.
    solidify = rings.modifiers.new("Ice sheet thickness", "SOLIDIFY")
    solidify.thickness = .12
    back = _lathe(collection, "Ringed moon · underside of rings", [(0, r) for r in (78, 68, 64, 53, 49)],
                  palette("4b5977", "7e8cb0", "66789b", "a5a9c5"), [3, 2, 1, 0], 96)
    back.location, back.rotation_euler, back["surface_style"] = rings.location, rings.rotation_euler, 4
    stars, faces = [], []
    for _ in range(510):
        x, z = rng.uniform(-450, 450), rng.uniform(273, 734)
        y, r = 711, rng.uniform(.34, 1.45)
        start = len(stars)
        stars.extend(((x-r, y, z), (x, y, z-r), (x+r, y, z), (x, y, z+r)))
        faces.append((start, start + 1, start + 2, start + 3))
    star_materials = palette("768daa", "a9bce2", "e4eefb", "d7bc9c")
    star_field = mesh(collection, "Distant star field · world-space lights", stars, faces, star_materials[0])
    star_field["surface_style"] = 5
    for mat in star_materials[1:]:
        star_field.data.materials.append(mat)
    for face in star_field.data.polygons:
        face.material_index = rng.randrange(len(star_materials))
    stones = palette("374357", "565e75", "81859b", "82adb9")
    for i in range(52):
        z = rng.uniform(264, 506)
        _fragment(collection, f"Belt fragment {i + 1:02d}", (rng.choice((-1, 1)) * rng.uniform(19, 86),
                                                            rng.uniform(48, 174), z), rng.uniform(1.0, 8.0), stones, rng)
    metal, shade, solar, lamp = palette("a9afbb", "4d5b7a", "3b6f9e", "8df3ec")
    for index, h in enumerate((9340, 10870, 13300, 15720, 16880)):
        side = -1 if index % 2 else 1
        _station(collection, (side * (34 + index * 12), 102 + index * 5, scenery_height(h) - 4), metal, shade, solar, lamp)
    return build_ufo(scene, palette)


def build_ufo(scene, palette):
    collection = bpy.data.collections.new("06 · UFO visitor and beam emitter")
    scene.collection.children.link(collection)
    root = bpy.data.objects.new("UFO · flight rig", None)
    collection.objects.link(root)
    navy, metal, gold, glass, dark, mint, ice = palette("344e77", "a6bac6", "d6a358", "7c74cc", "222d53", "43efdb", "c7fff3")
    mats = (navy, metal, gold, glass, dark, mint, ice)
    profile = [(-.48, .035), (-.48, .60), (-.43, .93), (-.34, 1.28), (-.23, 1.92), (-.14, 2.33),
               (0, 2.51), (.11, 2.46), (.26, 1.94), (.37, 1.45), (.40, 1.14), (.40, .04)]
    hull = _lathe(collection, "Saucer · swept alloy hull", profile, mats, [5, 6, 2, 4, 0, 2, 1, 0, 1, 2, 4], 48)
    dome = _lathe(collection, "Saucer · glazed pilot dome", [(.36 + .96 * sin(i * pi / 24), max(.008, 1.12 * cos(i * pi / 24)))
                                                               for i in range(13)], mats, [3] * 12, 40)
    seam = _lathe(collection, "Saucer · luminous belt", [(-.125, 2.35), (-.106, 2.42), (-.084, 2.43), (-.065, 2.40)],
                  mats, [2, 5, 2], 48)
    emitter = _lathe(collection, "Saucer · tractor light core", [(-.53, .02), (-.53, .56), (-.51, .67), (-.47, .72)],
                     mats, [6, 5, 2], 32)
    for part in (hull, dome, seam, emitter):
        part.parent = root
        part["surface_style"] = 5 if part in (seam, emitter) else 4
    for i in range(14):
        a = tau * i / 14
        p = (2.01 * cos(a), 2.01 * sin(a), .14)
        lamp = cylinder(collection, "Saucer · navigation bead", p, .075, .10, mint, 8)
        lamp.parent = root
        lamp["surface_style"] = 5
    return root


def animate_ufo(scene, root, view):
    for frame, x, vertical, bank in ((129, -42, 5.8, .12), (155, -3.5, 3.8, -.11),
                                      (173, 0, 3.2, .06), (200, 38, 8, -.18)):
        scene.frame_set(frame)
        root.location = (x, -3.1, view.location.z + vertical)
        root.rotation_euler = (.08, bank, frame * .12)
        root.keyframe_insert(data_path="location", frame=frame)
        root.keyframe_insert(data_path="rotation_euler", frame=frame)

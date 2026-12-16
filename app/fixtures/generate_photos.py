"""Regenerate the synthetic sample photos referenced by catalog.json.

Stdlib only: each image is a painted scene (sky gradient, sun, layered hills)
encoded as PNG. Run from anywhere:  python3 app/fixtures/generate_photos.py
"""
import json
import math
import os
import struct
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))


def _chunk(kind, data):
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def encode_png(width, height, rows):
    raw = b"".join(b"\x00" + row for row in rows)
    return (b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(raw, 9))
            + _chunk(b"IEND", b""))


def _mix(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def paint(width, height, seed, sky_top, sky_bottom, land, sun):
    """Return PNG rows for a simple landscape-style scene."""
    sun_x, sun_y, sun_r = width * (0.25 + 0.5 * ((seed * 37) % 100) / 100), height * 0.3, min(width, height) * 0.09
    layers = []
    for i in range(3):
        base = height * (0.55 + 0.12 * i)
        amp = height * (0.08 - 0.02 * i)
        freq = (1.5 + i + (seed % 3) * 0.7) * math.pi / width
        phase = seed * 1.3 + i * 2.1
        colour = _mix(land, (20, 20, 30), 0.25 * i)
        layers.append((base, amp, freq, phase, colour))
    rows = []
    for y in range(height):
        sky = _mix(sky_top, sky_bottom, y / height)
        row = bytearray()
        for x in range(width):
            px = sky
            d = math.hypot(x - sun_x, y - sun_y)
            if d < sun_r:
                px = sun
            elif d < sun_r * 2.2:
                px = _mix(sun, sky, (d - sun_r) / (sun_r * 1.2))
            for base, amp, freq, phase, colour in layers:
                if y > base + amp * math.sin(x * freq + phase):
                    px = colour
            row += bytes(px)
        rows.append(bytes(row))
    return rows


def main():
    with open(os.path.join(HERE, "catalog.json"), encoding="utf-8") as fh:
        catalog = json.load(fh)
    for index, photo in enumerate(catalog["photos"]):
        palette = photo["palette"]
        rows = paint(photo["width"], photo["height"], index + 1,
                     tuple(palette["skyTop"]), tuple(palette["skyBottom"]),
                     tuple(palette["land"]), tuple(palette["sun"]))
        path = os.path.join(HERE, photo["file"])
        with open(path, "wb") as fh:
            fh.write(encode_png(photo["width"], photo["height"], rows))
        print("wrote", os.path.relpath(path, HERE))


if __name__ == "__main__":
    main()

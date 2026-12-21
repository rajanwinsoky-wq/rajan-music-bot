"""Render the looping background video (musicbot/static/bg.mp4). Needs Pillow and ffmpeg."""
import math
import random
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

W, H, FPS, FRAMES = 960, 540, 24, 24 * 10
OUT = Path(__file__).resolve().parent.parent / "musicbot" / "static"
random.seed(11)


def mix(a, b, t):
    return tuple(int(x + (y - x) * t) for x, y in zip(a, b))


def glow(layer, x, y, r, color, alpha):
    dot = Image.new("RGBA", (int(r * 4), int(r * 4)))
    ImageDraw.Draw(dot).ellipse((r, r, r * 3, r * 3), fill=(*color, alpha))
    layer.alpha_composite(dot.filter(ImageFilter.GaussianBlur(r * 0.45)), (int(x - r * 2), int(y - r * 2)))


def scene():
    base = Image.new("RGBA", (W, H))
    draw = ImageDraw.Draw(base)
    stops = [(0, (16, 6, 38)), (0.5, (62, 24, 92)), (0.8, (142, 52, 128)), (1, (236, 108, 160))]
    for y in range(H):
        t = y / (H - 1)
        for (p, a), (q, b) in zip(stops, stops[1:]):
            if p <= t <= q:
                draw.line((0, y, W, y), fill=mix(a, b, (t - p) / (q - p)))
    glow(base, 760, 130, 100, (255, 190, 230), 90)
    draw.ellipse((708, 78, 812, 182), fill=(255, 232, 244, 255))
    for color, level, height, step in [((72, 30, 96), 430, 70, 160), ((46, 18, 70), 470, 50, 120), ((24, 9, 42), 510, 30, 90)]:
        points = [(0, H)] + [(x, level - height * random.random()) for x in range(0, W + step, step)] + [(W + step, H)]
        draw.polygon(points, fill=color)
    ink = (20, 6, 34)  # torii gate on the near hill
    for box in [(150, 392, 162, 520), (228, 392, 240, 520), (138, 414, 252, 422)]:
        draw.rectangle(box, fill=ink)
    draw.polygon([(118, 378), (195, 388), (272, 378), (268, 396), (122, 396)], fill=ink)
    return base


def petal(size, angle, squash):
    img = Image.new("RGBA", (size * 4, size * 4))
    ImageDraw.Draw(img).ellipse((size, size * (2 - squash), size * 3, size * (2 + squash)), fill=(255, 172, 214, 225))
    return img.rotate(angle, resample=Image.BICUBIC).resize((size * 2, size * 2), Image.LANCZOS)


def main():
    base = scene()
    stars = [(random.randrange(W), random.randrange(300), random.random()) for _ in range(130)]
    lanterns = [(random.randrange(W), random.random(), random.uniform(3, 9), random.random()) for _ in range(28)]
    petals = [(random.random() * W, random.random(), random.randint(5, 11), random.random(), random.choice((1, 2)))
              for _ in range(60)]
    encoder = subprocess.Popen(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
         "-i", "-", "-c:v", "libx264", "-preset", "slow", "-crf", "30", "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", str(OUT / "bg.mp4")], stdin=subprocess.PIPE)
    for frame in range(FRAMES):
        t = frame / FRAMES  # everything repeats exactly at t = 1, so the video loops cleanly
        img = base.copy()
        draw = ImageDraw.Draw(img, "RGBA")
        for x, y, phase in stars:
            a = int(70 + 150 * (0.5 + 0.5 * math.sin(2 * math.pi * (t * 3 + phase))))
            draw.ellipse((x, y, x + 2, y + 2), fill=(255, 240, 255, a))
        for x, start, r, phase in lanterns:
            y = (1 - (start + t) % 1) * (H + 80) - 40
            glow(img, (x + 24 * math.sin(2 * math.pi * (t + phase))) % W, y, r, (255, 140, 200), 120)
        for x, start, size, phase, speed in petals:
            y = ((start + t * speed) % 1) * (H + 60) - 30
            px = (x + t * W + 30 * math.sin(2 * math.pi * (t * 2 + phase))) % W
            sprite = petal(size, 360 * ((t * speed + phase) % 1), 0.45 + 0.35 * math.sin(2 * math.pi * (t * 3 + phase)))
            img.paste(sprite, (int(px) - size, int(y) - size), sprite)
        frame_rgb = img.convert("RGB")
        if frame == 0:
            frame_rgb.save(OUT / "poster.jpg", quality=80)
        encoder.stdin.write(frame_rgb.tobytes())
    encoder.stdin.close()
    if encoder.wait():
        raise SystemExit("ffmpeg failed")


if __name__ == "__main__":
    main()

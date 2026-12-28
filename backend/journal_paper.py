"""One paper layout for the owner's touch layers and the companion's on-demand flat image."""

import base64
import io
import json
import math
import random
import threading
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from .web_worlds import check

ART = Path(__file__).with_name("journal_art")
STAMPS = {
    "cat": "halftone-cat-sleeping",
    "cup": "halftone-coffee-cup",
    "camera": "halftone-camera",
    "ticket": "admit-one-ticket",
    "heart": "red-heart-outline",
    "tick": "red-check-mark",
    "love": "stamp-heart-mini",
    "mark": "red-exclaim-double",
}
FONTS = ("LXGWWenKai-Regular", "InstrumentSerif-Regular", "Caveat-Medium", "SpaceMono-Bold")
INK = {"user": "#b15262", "ai": "#327589", "auto": "#7b6851"}
LABEL = {"user": "我", "ai": "晏川", "auto": "自动"}
# One drawing job per small relay instance. The database is closed before encoding.
PAINT = threading.BoundedSemaphore(1)
WIDTH = 744
HOUR = 104
PAPER = "#fffcf6"


@lru_cache(maxsize=36)
def font(n, f=0):
    return ImageFont.truetype(str(ART / (FONTS[f] + ".ttf")), n)


def line(text, limit):
    return text if len(text) <= limit else text[: limit - 1] + "…"


def encoded(im, kind="WEBP", quality=87):
    data = io.BytesIO()
    im.save(data, format=kind, quality=quality)
    return base64.b64encode(data.getvalue()).decode("ascii")


@lru_cache(maxsize=8)
def decal(name):
    with Image.open(ART / (STAMPS[name] + ".png")) as src:
        im = src.convert("RGBA")
    im = im.crop(im.getbbox())
    im.thumbnail((380, 380), Image.Resampling.LANCZOS)
    return im


@lru_cache(maxsize=1)
def kit():
    out = {}
    for name in STAMPS:
        im = decal(name).copy()
        im.thumbnail((120, 120), Image.Resampling.LANCZOS)
        out[name] = encoded(im)
    return out


def tape(im, x, y, width, color):
    d = ImageDraw.Draw(im)
    d.polygon([(x + 4, y), (x + width, y), (x + width - 3, y + 33), (x, y + 33)], fill="#f9ecdd")
    for i in range(0, width - 5, 12):
        d.rectangle((x + i + 3, y, x + i + 8, y + 33), fill=color)
    for j in (4, 16, 28):
        for i in range(0, width - 5, 12):
            d.rectangle((x + i, y + j, x + i + 11, y + j + 4), fill=color)
            d.rectangle(
                (x + i + 3, y + j, x + i + 8, y + j + 4), fill="#98525a" if color == "#e6a3a1" else "#4a808b"
            )


def slip(row):
    text = row["text"]
    lines = []
    for para in text.splitlines() or [""]:
        buf = ""
        for ch in para:
            if font(27).getlength(buf + ch) > 286:
                lines.append(buf)
                buf = ""
            buf += ch
        lines.append(buf)
    if len(lines) > 7 and row["kind"] != "flower":
        lines = lines[:6] + [line("".join(lines[6:]), 10)]
    author = row["author"]
    h = 95 + 34 * len(lines) + (36 if row.get("link_title") else 0)
    im = Image.new("RGBA", (342, h))
    d = ImageDraw.Draw(im)
    rng = random.Random(row["id"])
    top = [(x, 20 + rng.randint(-3, 5)) for x in range(6, 337, 5)]
    bottom = [(x, h - 12 + rng.randint(-4, 4)) for x in range(336, 5, -5)]
    d.polygon([(x + 3, y + 5) for x, y in top + bottom], fill="#3e281b28")
    d.polygon(top + bottom, fill="#fffcf0" if author == "user" else "#ecf5f3")
    for x in range(17, 333, 20):
        d.line((x, 26, x, h - 16), fill="#e9e3d6")
    for y in range(34, h - 17, 20):
        d.line((7, y, 335, y), fill="#e8e2d6")
    tape(im, 113, 0, 114, "#e6a3a1" if author == "user" else "#92c3cc")
    d.text((25, 43), LABEL[author], font=font(20), fill=INK[author])
    d.text((86, 42), row["time"], font=font(18, 3), fill=INK[author])
    for n, t in enumerate(lines):
        d.text((25, 71 + 34 * n), t, font=font(27), fill=INK[author])
    if row.get("link_title"):
        d.text((25, h - 52), "· " + line(row["link_title"], 13), font=font(19), fill="#766454")
    if row["hearts"]:
        mark = decal("love").copy()
        mark.thumbnail((54, 48))
        im.alpha_composite(mark, (280, h - 52))
    return im


def pressed_flower(row):
    # A preserved inscription is not an editable note. Use the original date even on later visits.
    note = slip(dict(row, time=row["day"].replace("-", ".")))
    im = Image.new("RGBA", (342, note.height + 153))
    im.alpha_composite(note, (0, 153))
    d = ImageDraw.Draw(im)
    name = row["time"]
    d.line([(157, 175), (173, 107), (164, 58)], fill="#78804b", width=5)
    d.polygon([(169, 128), (133, 117), (116, 88), (151, 100)], fill="#8b965c")
    d.polygon([(171, 115), (190, 94), (217, 89), (199, 108)], fill="#758052")
    if name == "郁金香":
        d.polygon([(127, 24), (147, 37), (163, 10), (183, 34), (202, 19), (196, 68),
                   (168, 91), (138, 77)], fill="#cc6d7e", outline="#8f434f", width=2)
        d.polygon([(127, 24), (162, 47), (178, 82), (159, 90), (133, 67)], fill="#e9a6a4")
        d.polygon([(202, 19), (170, 46), (153, 86), (172, 90), (195, 69)], fill="#d88690")
    elif name == "红玫瑰":
        for layer, radius in enumerate((44, 32, 20, 10)):
            for n in range(5):
                a = n * math.tau / 5 + layer * .65
                points = [(164 + round(math.cos(a + j) * radius * r), 54 + round(math.sin(a + j) * radius * r))
                          for j, r in [(0, .17), (-.85, .89), (-.44, 1.05), (.2, 1.1), (.86, .86), (1, .5)]]
                d.polygon(points, fill=("#b0545a", "#a73c49", "#9b3043", "#772738")[layer],
                          outline="#d79283", width=2)
    else:
        for n in range(16):
            a = n * math.pi / 8
            points = [(164 + round(math.cos(a + j)*r), 54 + round(math.sin(a + j)*r))
                      for j, r in [(0, 3), (-.22, 30), (0, 49), (.23, 31)]]
            d.polygon(points, fill="#e9ad33", outline="#b8765d")
            d.line([points[0], points[2]], fill="#cc8231", width=1)
        d.ellipse((142, 32, 186, 76), fill="#75452d", outline="#814421", width=2)
        for n in range(25):
            x, y = 164 + math.sqrt(n)*3.8*math.cos(n*2.4), 54 + math.sqrt(n)*3.8*math.sin(n*2.4)
            d.ellipse((x-1, y-1, x+1, y+1), fill="#c99464")
    d.text((220, 126), name, font=font(21), fill="#764a38")
    tape(im, 118, 139, 88, "#e6a3a1")
    return im


@lru_cache(maxsize=1)
def wardrobe_layers():
    """Small original paper doll overlays, independent of the current wardrobe."""
    base = Path(__file__).with_name("wardrobe-v1")
    entries = json.loads(base.with_suffix(".json").read_bytes())
    tiles = {}
    with Image.open(base.with_suffix(".png")) as sheet:
        for i, (slot, key) in enumerate(entries):
            x, y = i % 6 * 96, i // 6 * 124
            tiles[slot, key] = sheet.crop((x, y, x + 96, y + 124)).convert("RGBA")
    return tiles


def travel_sticker(pair):
    if not pair or pair.get("version") != 1:
        return None
    tiles = wardrobe_layers()
    art = Image.new("RGBA", (192, 136))
    for who, x in (("me", 6), ("partner", 90)):
        p = pair[who]
        values = [p["avatar"], *p["items"]]
        if len(values) != 4:
            return None
        for slot, key in zip(("avatar", "wear", "hat", "scarf"), values):
            if (slot, key) not in tiles:
                return None  # Earlier text-only passes keep their original captions.
            art.alpha_composite(tiles[slot, key], (x, 6))
    sticker = Image.new("RGBA", art.size, "#fffef6")
    sticker.putalpha(art.getchannel("A").filter(ImageFilter.MaxFilter(9)))
    sticker.alpha_composite(art)
    return sticker.resize((155, 110), Image.Resampling.LANCZOS)


def sprite(row):
    if row["kind"] == "flower":
        return pressed_flower(row)
    if row["kind"] == "note":
        return slip(row)
    if row["kind"] == "photo":
        im = Image.new("RGBA", (310, 352))
        d = ImageDraw.Draw(im)
        d.rectangle((7, 24, 309, 351), fill="#25151022")
        d.rectangle((1, 17, 303, 343), fill="#fffef9", outline="#e7dfd4", width=2)
        with Image.open(io.BytesIO(row["photo"])) as original:
            photo = ImageOps.fit(original, (274, 266), method=Image.Resampling.LANCZOS)
            im.paste(photo, (15, 31))
        sticker = travel_sticker(row.get("outfits"))
        if sticker:
            im.alpha_composite(sticker, (149, 227))
        d.text((80 if sticker else 148, 316), row["day"].replace("-", "."), anchor="mm",
               font=font(20 if sticker else 25, 2), fill="#856d64")
        tape(im, 106, 1, 98, "#e6a3a1")
        return im
    im = decal(row["text"]).copy()
    im.thumbnail((196, 184), Image.Resampling.LANCZOS)
    return im


def clock(n):
    return f"{n // 60:02d}:{n % 60:02d}"


def page_base(day, events):
    items = []
    all_day = 0
    for e in events:
        if e["start"] < 0 or e["day"] != str(day):
            all_day += 1
        items.append(e)
    origin = 122 + all_day * 59
    height = origin + 24 * HOUR + 57
    im = Image.new("RGB", (WIDTH, height), PAPER)
    d = ImageDraw.Draw(im)
    for x in range(0, WIDTH, 26):
        d.line((x, origin - 17, x, height - 19), fill="#f2e6df")
    for y in range(origin, height - 18, 26):
        d.line((0, y, WIDTH, y), fill="#f2e6df")
    d.text((29, 41), day.strftime("%B %d"), font=font(58, 1), fill="#583d41", anchor="lm")
    d.text((712, 49), day.strftime("%A"), font=font(44, 2), fill="#b47177", anchor="rm")
    d.line((23, 86, WIDTH - 23, 86), fill="#d9afb2", width=2)
    for i in range(25):
        y = origin + i * HOUR
        d.rectangle((6, y - 14, 82, y + 14), fill=PAPER)
        d.text((13, y), clock(i * 60), font=font(20, 3), fill="#ac9392", anchor="lm")
        d.line((91, y, WIDTH - 15, y), fill="#e0c2bf", width=2)
    d.text(
        (WIDTH // 2, height - 27),
        "our days   ·   " + str(day.year),
        font=font(25, 2),
        fill="#a08277",
        anchor="mm",
    )
    boxes = []
    a = 0
    next_y = 0
    ordered = sorted(items, key=lambda e: e["start"] if e["day"] == str(day) else -1)
    for e in ordered:
        start = e["start"]
        end = e["finish"] if e["end"] == str(day) else 1440
        if start < 0 or e["day"] != str(day):
            y = 96 + 59 * a
            a += 1
            label = "全天" if start < 0 else "至 " + clock(end)
            span = 52
        else:
            y = max(next_y, origin + round(HOUR * start / 60))
            label = clock(start) + " – " + clock(end)
            span = max(64, min(250, int((end - start) * HOUR / 60) - 5))
            next_y = y + 70
        # Expand instead of clipping text when late appointments coincide.
        if y + span + 15 > im.height:
            extra = Image.new("RGB", (WIDTH, y + span + 32), PAPER)
            extra.paste(im)
            im = extra
            d = ImageDraw.Draw(im)
        color = INK[e["author"]]
        fill = {"user": "#f9e5e3", "ai": "#e0efee", "auto": "#f0eae0"}[e["author"]]
        x = 94 if start >= 0 and e["day"] == str(day) else 21
        d.rounded_rectangle((x, y, WIDTH - 18, y + span), radius=7, fill=fill)
        d.rectangle((x, y, x + 6, y + span), fill=color)
        d.text(
            (x + 21, y + span // 2 if span < 60 else y + 19),
            line(e["title"], 18),
            font=font(25),
            fill="#473737",
            anchor="lm",
        )
        d.text(
            (WIDTH - 34, y + 18 if span >= 60 else y + span // 2),
            LABEL[e["author"]],
            font=font(19),
            fill=color,
            anchor="rm",
        )
        if span >= 60:
            d.text((x + 21, y + 46), label, font=font(18, 3), fill=color, anchor="lm")
        if e["kind"] in ("birthday", "anniversary"):
            mark = decal("love").copy()
            mark.thumbnail((41, 42))
            im.paste(mark, (WIDTH - 142, y + 5), mark)
        boxes.append({"id": e["id"], "x": x, "y": y, "w": WIDTH - x - 18, "h": span})
    return im, origin, boxes


def render(day, events, rows, flat=False):
    check(PAINT.acquire(timeout=6), "busy", 409)
    try:
        base, origin, boxes = page_base(day, events)
        pieces = []
        for raw in rows:
            row = raw.copy()
            pic = sprite(row)
            row.pop("photo", None)
            factor = row["scale"] / 100
            w, h = round(pic.width * factor), round(pic.height * factor)
            radians = math.radians(row["angle"])
            sx, sy = abs(math.cos(radians)), abs(math.sin(radians))
            mx, my = min(WIDTH / 2, (w * sx + h * sy) / 2), (h * sx + w * sy) / 2
            x = round(min(WIDTH - mx, max(mx, row["x"] * WIDTH / 10000)))
            y = round(min(base.height - my, max(my, origin + row["y"] * HOUR / 60)))
            if flat:
                pic = pic.resize((w, h), Image.Resampling.LANCZOS).rotate(
                    -row["angle"], Image.Resampling.BICUBIC, expand=True
                )
                base.paste(pic, (x - pic.width // 2, y - pic.height // 2), pic)
            else:
                pieces.append(dict(row, cx=x, cy=y, w=w, h=h, image=encoded(pic)))
        if flat:
            return encoded(base, "JPEG", 78)
        return {
            "width": WIDTH,
            "height": base.height,
            "origin": origin,
            "hour": HOUR,
            "base": encoded(base, "JPEG", 89),
            "boxes": boxes,
            "pieces": pieces,
        }
    finally:
        PAINT.release()

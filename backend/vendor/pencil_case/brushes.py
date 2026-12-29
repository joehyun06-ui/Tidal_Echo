"""pencil-case brushes, adapted for one bounded, headless rendering job.

Copyright (c) 2026 Sienna Qi (戚盏). PolyForm Noncommercial 1.0.0, see LICENSE.
Required Notice: pencil-case — hand-built drawing skills by 盏 & North. https://github.com/Qizhan7/pencil-case

From crayon/crayon_lib.py and penwash/penwash_lib.py at 9bb75d1bdcd2b3f62edc804d751ac53f43c6c85d.
This port keeps the stroke, pressure, pigment, hatching and handwriting routines.
Uses Pillow masks and clipped tiles in place of full-page NumPy arrays, local
fonts, no recorder, subprocesses, dynamic font paths or filesystem discovery.
"""
import math
import random

from PIL import Image, ImageChops, ImageDraw, ImageFilter

INK = (58, 44, 36)
INK_SOFT = (96, 78, 66)


def paper(size, color, grain=9, fibers=900):
    w, h = size
    noise = Image.frombytes("L", size, random.randbytes(w * h))
    bands = [noise.point(lambda v: c + (v - 128) * grain / 80) for c in color]
    img = Image.merge("RGB", bands)
    d = ImageDraw.Draw(img, "RGBA")
    palette = [(255, 252, 244, 90), (222, 212, 192, 70), (235, 228, 210, 80)]
    for _ in range(fibers):
        x, y = random.uniform(0, w), random.uniform(0, h)
        ang, length = random.uniform(0, math.pi), random.uniform(3, 14)
        d.line([(x, y), (x + math.cos(ang) * length, y + math.sin(ang) * length)], fill=random.choice(palette))
    return img.convert("RGBA")


def catmull(points, per=16, closed=False):
    """Catmull-Rom 平滑，手画的线要弯。"""
    pts = list(points)
    if closed:
        pts = [pts[-1]] + pts + [pts[0], pts[1]]
    else:
        pts = [pts[0]] + pts + [pts[-1]]
    out = []
    for i in range(1, len(pts) - 2):
        p0, p1, p2, p3 = pts[i - 1], pts[i], pts[i + 1], pts[i + 2]
        for k in range(per):
            t = k / per
            t2, t3 = t * t, t * t * t
            x = 0.5 * ((2 * p1[0]) + (-p0[0] + p2[0]) * t + (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2 + (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3)
            y = 0.5 * ((2 * p1[1]) + (-p0[1] + p2[1]) * t + (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2 + (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3)
            out.append((x, y))
    out.append(tuple(pts[-2]))
    return out


def ellipse_pts(cx, cy, rx, ry, n=48, rough=0.0, rot=0.0, start=0.0, end=2 * math.pi):
    pts = []
    for i in range(n + 1):
        a = start + (end - start) * i / n
        r1 = 1 + random.uniform(-rough, rough)
        x = math.cos(a) * rx * r1
        y = math.sin(a) * ry * r1
        if rot:
            x, y = x * math.cos(rot) - y * math.sin(rot), x * math.sin(rot) + y * math.cos(rot)
        pts.append((cx + x, cy + y))
    return pts


def crayon(base, mask, color, *, direction=0, spread=18, n=2600, length=(18, 48),
           dot=(1.2, 2.6), alpha=(70, 150), jitter=14, coverage=1.0):
    """在 mask 内撒油画棒笔触：每笔一条短线，沿线撒带颗粒的小点。"""
    W, H = base.size
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    bbox = mask.getbbox()
    if not bbox:
        return base
    x0, y0, x1, y1 = bbox
    marr = mask.load()
    r, g, b = color
    count = int(n * coverage)
    tries = 0
    placed = 0
    while placed < count and tries < count * 6:
        tries += 1
        sx = random.uniform(x0, x1)
        sy = random.uniform(y0, y1)
        if marr[min(int(sx), W - 1), min(int(sy), H - 1)] < 64:
            continue
        placed += 1
        ang = math.radians(direction + random.uniform(-spread, spread))
        L = random.uniform(*length)
        dx, dy = math.cos(ang), math.sin(ang)
        cr = max(0, min(255, r + random.randint(-jitter, jitter)))
        cg = max(0, min(255, g + random.randint(-jitter, jitter)))
        cb = max(0, min(255, b + random.randint(-jitter, jitter)))
        a_base = random.randint(*alpha)
        step = 1.6
        t = 0.0
        while t < L:
            px = sx + dx * t + random.uniform(-0.8, 0.8)
            py = sy + dy * t + random.uniform(-0.8, 0.8)
            rr = random.uniform(*dot)
            a = int(a_base * random.uniform(0.35, 1.0))
            d.ellipse((px - rr, py - rr, px + rr, py + rr), fill=(cr, cg, cb, a))
            t += step
    # 用羽化 mask 裁 alpha（边缘自然毛，不硬切）
    layer.putalpha(ImageChops.multiply(layer.getchannel("A"), mask.point(lambda x: min(255, x * 1.15))))
    return Image.alpha_composite(base, layer)


def crayon_line(base, pts, color, *, width=(1.0, 2.0), alpha=(140, 230), wobble=0.9, step=1.4, jitter=10):
    """沿折线撒颗粒——画路线、轮廓、笔画。pts 是点列表。"""
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    r, g, b = color
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        L = math.hypot(bx - ax, by - ay)
        n = max(2, int(L / step))
        for i in range(n):
            t = i / (n - 1)
            px = ax + (bx - ax) * t + random.uniform(-wobble, wobble)
            py = ay + (by - ay) * t + random.uniform(-wobble, wobble)
            rr = random.uniform(*width)
            d.ellipse((px - rr, py - rr, px + rr, py + rr),
                      fill=(max(0, min(255, r + random.randint(-jitter, jitter))),
                            max(0, min(255, g + random.randint(-jitter, jitter))),
                            max(0, min(255, b + random.randint(-jitter, jitter))), random.randint(*alpha)))
    return Image.alpha_composite(base, layer)


def mask_to_crayon(base, mask_img, color, *, dot=(0.8, 1.5), density=0.25, alpha=(120, 210), solid_alpha=0.9):
    layer = Image.new("RGBA", base.size, color + (0,))
    layer.putalpha(mask_img.point(lambda v: v * solid_alpha).filter(ImageFilter.GaussianBlur(0.6)))
    d = ImageDraw.Draw(layer)
    pixels = mask_img.load()
    x0, y0, x1, y1 = mask_img.getbbox() or (0, 0, 0, 0)
    for y in range(y0, y1):
        for x in range(x0, x1):
            if pixels[x, y] > 90 and random.random() < density:
                px, py = x + random.uniform(-0.7, 0.7), y + random.uniform(-0.7, 0.7)
                rr = random.uniform(*dot)
                rgb = tuple(min(255, max(0, v + random.randint(-10, 10))) for v in color)
                d.ellipse((px - rr, py - rr, px + rr, py + rr), fill=rgb + (random.randint(*alpha),))
    return Image.alpha_composite(base, layer)


def wobbly_text(base, text, xy, font, color, *, rot=9, bounce=4, scale=(0.9, 1.12), kern=1.0, **kw):
    """一个字一个字写：每个字自己歪一点、上下跳一点、大小差一点。像手写不像排版。"""
    x, y = xy
    mask = Image.new("L", base.size, 0)
    size = font.size
    for ch in text:
        if ch == " ":
            x += size * 0.35 * kern
            continue
        s = random.uniform(*scale)
        f = font.font_variant(size=max(8, int(size * s)))
        pad = int(size * 1.2)
        tile = Image.new("L", (pad * 2, pad * 2), 0)
        ImageDraw.Draw(tile).text((pad * 0.5, pad * 0.35), ch, font=f, fill=255)
        tile = tile.rotate(random.uniform(-rot, rot), resample=Image.BICUBIC, expand=False)
        adv = f.getlength(ch)
        mask.paste(tile, (int(x - pad * 0.5), int(y + random.uniform(-bounce, bounce) - pad * 0.35)), tile)
        x += adv * kern + random.uniform(-1, 2)
    return mask_to_crayon(base, mask, color, **kw)


def _smooth_noise(n, scale=0.5, octaves=3):
    """Pressure and wobble from three interpolated octaves of noise."""
    values = [0.0] * n
    freq = max(2, n // 40)
    for _ in range(octaves):
        knots = [random.uniform(-1, 1) for _ in range(freq + 2)]
        for i in range(n):
            x = i * freq / max(1, n - 1)
            j = int(x)
            values[i] += scale * (knots[j] + (x - j) * (knots[j+1] - knots[j]))
        scale *= 0.5
        freq *= 2
    return values


def pen_path(base, pts, *, ink=INK, width=(0.8, 1.6), alpha=(150, 235), wobble=1.1,
             step=2.0, gaps=0.05, gap_len=(2, 6), smooth=True, per=12, overdraw=0,
             jitter=0.0, overshoot=0.0, nib=False, shift=(0, 0)):
    """钢笔线：沿路径每 step 像素画一小段，线宽随手压变化，偶尔断墨。
    overdraw>0 时再描 overdraw 遍（更淡、更抖、整体偏 1–3px）——手绘会重复描线。
    jitter: 高频小抖（每段 ±jitter px），让线"硬"一点像钢笔不像铅笔。
    overshoot: 折线（smooth=False）每段末尾画过头的像素数，角上出头。
    nib: 起笔加重（钢笔落纸那一点墨）。
    shift: 整条线平移。"""
    if len(pts) < 2:
        return base
    pts = [(x + shift[0], y + shift[1]) for x, y in pts]
    if overshoot and not smooth:
        ext = []
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]
            x1, y1 = pts[i + 1]
            L = math.hypot(x1 - x0, y1 - y0) or 1
            o = random.uniform(overshoot * 0.4, overshoot)
            ext.append((x0, y0))
            ext.append((x1 + (x1 - x0) / L * o, y1 + (y1 - y0) / L * o))
        pts = ext
    path = catmull(pts, per=per) if smooth and len(pts) > 2 else list(pts)
    # 等距重采样
    # 等距重采样：carry 是距上一个采样点已经走过的距离，跨小段累积。
    # （余量必须跨段累积：输入点比 step 还密时——闭合 blob、per 大的圆——否则一个采样点都放不下，整条线画成几根直线）
    seg = []
    carry = 0.0
    seg.append(path[0])
    for i in range(1, len(path)):
        x0, y0 = path[i - 1]
        x1, y1 = path[i]
        L = math.hypot(x1 - x0, y1 - y0)
        if L == 0:
            continue
        pos = 0.0
        while pos + (step - carry) <= L:
            pos += step - carry
            carry = 0.0
            t = pos / L
            seg.append((x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))
        carry += L - pos
    n = len(seg)
    if n < 2:
        return base
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    nx = _smooth_noise(n, wobble)
    ny = _smooth_noise(n, wobble)
    wn = _smooth_noise(n, 1.0)
    w_lo, w_hi = width
    a_lo, a_hi = alpha
    in_gap = 0
    for i in range(1, n):
        if in_gap:
            in_gap -= 1
            continue
        if random.random() < gaps:
            in_gap = random.randint(*gap_len)
            continue
        jx0 = random.uniform(-jitter, jitter) if jitter else 0.0
        jy0 = random.uniform(-jitter, jitter) if jitter else 0.0
        jx1 = random.uniform(-jitter, jitter) if jitter else 0.0
        jy1 = random.uniform(-jitter, jitter) if jitter else 0.0
        x0, y0 = seg[i - 1][0] + nx[i - 1] + jx0, seg[i - 1][1] + ny[i - 1] + jy0
        x1, y1 = seg[i][0] + nx[i] + jx1, seg[i][1] + ny[i] + jy1
        pressure = 0.5 + 0.5 * wn[i]
        wv = w_lo + (w_hi - w_lo) * pressure
        a = int(a_lo + (a_hi - a_lo) * pressure * random.uniform(0.85, 1.0))
        if nib and i <= 3:          # 起笔那一点墨
            wv *= 1.35
            a = min(255, int(a * 1.1))
        if nib and i >= n - 3:      # 收笔提起来，变细变淡
            wv *= 0.7
            a = int(a * 0.75)
        d.line([(x0, y0), (x1, y1)], fill=ink + (a,), width=max(1, int(round(wv))))
        if wv > 1.25 and random.random() < 0.5:  # 粗一点的地方补个圆头
            d.ellipse([x1 - wv / 2, y1 - wv / 2, x1 + wv / 2, y1 + wv / 2], fill=ink + (a,))
    out = Image.alpha_composite(base, layer)
    for _ in range(overdraw):
        sh = (random.uniform(-2.2, 2.2), random.uniform(-2.2, 2.2))
        out = pen_path(out, [(x - shift[0], y - shift[1]) for x, y in pts], ink=ink, width=(w_lo * 0.75, w_hi * 0.75), alpha=(a_lo // 2, a_hi // 2),
                       wobble=wobble * 1.5, step=step, gaps=gaps * 2.5, smooth=smooth, per=per, overdraw=0,
                       jitter=jitter, overshoot=0.0, nib=False, shift=(shift[0] + sh[0], shift[1] + sh[1]))
    return out


def hatch(base, mask, *, angle=90, spacing=4.0, ink=INK_SOFT, width=(0.6, 1.2), alpha=(90, 170),
          wobble=0.7, jitter=1.5, length=(0.6, 1.0), density=1.0, cross=False):
    """mask 内铺平行短线。angle 90 = 竖线，0 = 横线。length 是每条线相对可用长度的比例区间。
    density<1 随机漏掉一些线；cross=True 再铺一层 +60° 的交叉排线。"""
    bbox = mask.getbbox()
    if not bbox:
        return base
    x0, y0, x1, y1 = bbox
    W, H = base.size
    marr = mask.load()
    ang = math.radians(angle)
    dx, dy = math.cos(ang), math.sin(ang)          # 线方向
    px, py = -dy, dx                                # 垂直方向（排线推进方向）
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    diag = math.hypot(x1 - x0, y1 - y0)
    out = base
    k = -diag / 2
    while k <= diag / 2:
        k += spacing * random.uniform(0.75, 1.3)
        if random.random() > density:
            continue
        # 这条线的中心
        ox, oy = cx + px * k, cy + py * k
        # 沿线方向扫描找在 mask 内的段
        segs = []
        cur = None
        t = -diag / 2
        while t <= diag / 2:
            x, y = ox + dx * t, oy + dy * t
            inside = 0 <= x < W and 0 <= y < H and marr[int(x), int(y)] > 127
            if inside and cur is None:
                cur = t
            if (not inside or t + 2 > diag / 2) and cur is not None:
                segs.append((cur, t))
                cur = None
            t += 2
        for (ta, tb) in segs:
            Lfull = tb - ta
            if Lfull < 3:
                continue
            frac = random.uniform(*length)
            L = Lfull * frac
            ta2 = ta + random.uniform(0, Lfull - L)
            tb2 = ta2 + L
            j1 = random.uniform(-jitter, jitter)
            j2 = random.uniform(-jitter, jitter)
            p1 = (ox + dx * ta2 + px * j1, oy + dy * ta2 + py * j1)
            p2 = (ox + dx * tb2 + px * j2, oy + dy * tb2 + py * j2)
            mid = ((p1[0] + p2[0]) / 2 + random.uniform(-wobble * 2, wobble * 2),
                   (p1[1] + p2[1]) / 2 + random.uniform(-wobble * 2, wobble * 2))
            out = pen_path(out, [p1, mid, p2], ink=ink, width=width, alpha=alpha, wobble=wobble,
                           step=2.5, gaps=0.03, smooth=True, per=6)
    if cross:
        out = hatch(out, mask, angle=angle + 60, spacing=spacing * 1.4, ink=ink, width=width,
                    alpha=(alpha[0] // 2, alpha[1] // 2), wobble=wobble, jitter=jitter, length=length,
                    density=density * 0.8, cross=False)
    return out


def wash(base, polygon, color, *, alpha=105, offset=(3, 2), feather=2.5, edge=0.35):
    """Off-register transparent wash with mottled pigment and a darker tide line."""
    w, h = base.size
    def texture(step):
        size = (max(2, w // step), max(2, h // step))
        return Image.frombytes("L", size, random.randbytes(math.prod(size))).resize((w, h), Image.BICUBIC)
    grain = Image.blend(texture(36), texture(6), 0.3)
    mask = Image.new("L", base.size)
    ImageDraw.Draw(mask).polygon([(x + offset[0], y + offset[1]) for x, y in polygon], fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(feather))
    pigment = grain.point(lambda t: min(255, alpha * (0.55 + 0.72 * t / 255)))
    layer = Image.new("RGBA", base.size, color + (0,))
    layer.putalpha(ImageChops.multiply(mask, pigment))
    out = Image.alpha_composite(base, layer)
    if edge:
        ring = ImageChops.subtract(mask, mask.filter(ImageFilter.MinFilter(5)))
        dark = tuple(int(v * 0.82) for v in color)
        layer = Image.new("RGBA", base.size, dark + (0,))
        layer.putalpha(ring.filter(ImageFilter.GaussianBlur(1.2)).point(lambda x: x * alpha * edge / 255))
        out = Image.alpha_composite(out, layer)
    return out


def pen_text(base, text, xy, font, ink=INK, alpha=190, rot=2):
    size = font.size
    x, y = xy
    out = base
    for ch in text:
        w = font.getlength(ch)
        lay = Image.new("RGBA", (size * 2, size * 2), (0, 0, 0, 0))
        d = ImageDraw.Draw(lay)
        d.text((size // 2, size // 2), ch, font=font, fill=ink + (alpha,))
        lay = lay.rotate(random.uniform(-rot, rot), resample=Image.BICUBIC, center=(size, size))
        out.alpha_composite(lay, (int(x - size // 2), int(y - size // 2 + random.uniform(-1.5, 1.5))))
        x += w + 1
    return out

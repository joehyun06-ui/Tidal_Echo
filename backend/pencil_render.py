"""Render a validated drawing in a disposable process. Input is data, never Python."""
import io
import json
import math
from pathlib import Path
import random
import sys

from PIL import Image, ImageDraw, ImageFilter, ImageFont

if __name__ == "__main__":  # -I excludes the working directory and user site.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.pencil_scene import COLORS, PATHS, STYLES, validate
from backend.vendor.pencil_case import brushes as B

FONT = str(Path(__file__).parent / "journal_art" / "LXGWWenKai-Regular.ttf")
PAPER = (900, 1030)
INK = (64, 51, 47)
RED = (181, 61, 55)
GOLD = (231, 165, 52)
GREEN = (65, 114, 90)
BLUE = (62, 95, 131)
WHITE = (255, 253, 245)


def mix(a, b, f):
    return tuple(round(x*(1-f) + y*f) for x, y in zip(a, b))


def rgb(color):
    return tuple(bytes.fromhex(COLORS.get(color.lower(), color.lstrip("#"))))


def center(x, y):
    return 40 + 8.2*x, 40 + 8.2*y


def heart(x, y, r):
    return [(x+r*math.sin(t)**3, y-r*(13*math.cos(t)-5*math.cos(2*t)-
             2*math.cos(3*t)-math.cos(4*t))/17) for t in (k*math.pi/20 for k in range(40))]


class Page:
    def __init__(self, style):
        self.wax = style == "crayon"
        self.image = B.paper(PAPER, (252, 249, 240) if self.wax else (246, 239, 223),
                             grain=3 if self.wax else 7, fibers=350 if self.wax else 950)
        self.ink = (63, 69, 91) if self.wax else INK

    def paint(self, pts, *, fill=None, ink=None, width=1, closed=False, shade=False, opacity=1.0, base=False):
        # Keep the mask and all pigment layers local to this pen stroke.
        xs, ys = zip(*pts)
        x0, y0 = max(0, int(min(xs))-14), max(0, int(min(ys))-14)
        x1, y1 = min(PAPER[0], int(max(xs))+15), min(PAPER[1], int(max(ys))+15)
        if x1 <= x0 or y1 <= y0:
            return
        patch = self.image.crop((x0, y0, x1, y1))
        path = [(x-x0, y-y0) for x, y in pts]
        w, h = patch.size
        if fill or shade:
            mask = Image.new("L", patch.size)
            ImageDraw.Draw(mask).polygon(path, fill=255)
            if base:
                patch.paste(WHITE+(255,), (0, 0, w, h), mask.point(lambda v: v * 0.89))
            if shade:
                if self.wax:
                    patch = B.crayon(patch, mask.filter(ImageFilter.GaussianBlur(1.8)), fill or self.ink,
                                     direction=70, n=min(1050, int(w*h/57)+20), length=(6, 24),
                                     alpha=(45, 140), dot=(.6, 1.45))
                else:
                    patch = B.hatch(patch, mask, angle=74, spacing=max(4.2, max(w,h)/52),
                                    ink=fill or self.ink, alpha=(76, 148), density=.87)
            elif self.wax:
                area = mask.histogram()[255]
                pigment = mask.filter(ImageFilter.GaussianBlur(1.6 if area > 600 else .75))
                patch.paste(fill+(255,), (0, 0, w, h), pigment.point(lambda v: v*.22*opacity))
                angle = random.choice([14, 32, 82, 112, 158])
                n = int(min(10500, 26 + area/19))
                patch = B.crayon(patch, pigment, fill, n=n, direction=angle, spread=23,
                                 length=(7, 27), alpha=(int(121*opacity), int(233*opacity)), dot=(.8, 2.55))
                if area > 1500:
                    patch = B.crayon(patch, pigment, fill, n=n//3, direction=angle+100, length=(6, 23),
                                     alpha=(int(63*opacity), int(169*opacity)), dot=(.9, 2.2))
            else:
                shift = 1.7 if max(w,h) > 80 else .5
                patch = B.wash(patch, path, fill, offset=(shift, -shift), alpha=int(148*opacity),
                               feather=min(2.55, max(.5, min(w,h)/52)))
        if ink:
            stroke = path + [path[0]] if closed else path
            if self.wax:
                color = mix(ink, fill, .45) if fill else ink
                patch = B.crayon_line(patch, stroke, color, wobble=.9 if width > .7 else .55,
                                      width=(width*.55, width*1.7), step=1.15, alpha=(125, 246))
            else:
                patch = B.pen_path(patch, stroke, ink=ink, smooth=False, width=(width*.74, width*1.69),
                                   gaps=.03 if max(w, h)>90 else .006, gap_len=(1, 3), jitter=.25,
                                   wobble=.95 if max(w, h)>95 else .45, step=1.6, nib=True, alpha=(160, 245))
        self.image.paste(patch, (x0, y0))

    def lettering(self, text, x, y, size, color):
        font = ImageFont.truetype(FONT, size)
        avail = max(36, 2 * min(x-16, PAPER[0]-x-16))
        if font.getlength(text) + len(text) > avail:
            font = font.font_variant(size=max(12, int(size*avail/(font.getlength(text)+len(text)))))
        length = font.getlength(text)+len(text)
        x = max(12, min(x - length/2, PAPER[0]-length-15))
        if self.wax:
            self.image = B.wobbly_text(self.image, text, (x, y), font, color, rot=6, bounce=2.1,
                                       scale=(.97, 1.04), solid_alpha=.95, density=.16)
        else:
            self.image = B.pen_text(self.image, text, (x, y), font, color, alpha=218, rot=3)

    def layer(self, layer):
        kind = layer["kind"]
        color = rgb(layer["color"]) if "color" in layer else None
        if kind in PATHS:
            a = layer["points"]
            pts = [center(x, y) for x, y in zip(a[::2], a[1::2])]
            if kind == "curve":
                pts = B.catmull(pts, per=9)
            if kind in ("line", "curve"):
                self.paint(pts, ink=color or self.ink, width=layer.get("width", 1.25))
            else:
                self.paint(pts, fill=color or (self.ink if kind=="hatch" else BLUE), closed=True,
                           ink=self.ink if kind=="shape" else None, width=layer.get("width", 1),
                           shade=kind=="hatch", opacity=.82 if kind=="wash" else 1)
            return
        x, y = center(layer["x"], layer["y"])
        if kind == "label":
            self.lettering(layer["text"], x, y-13, min(48, max(17, round(layer.get("size", 4)*7))), color or self.ink)
            return
        Motif(self, layer).draw(kind, color)


class Motif:
    """Reusable details in a 100-unit local box. Free-form layers can surround or extend any detail."""
    def __init__(self, page, layer):
        self.p = page
        self.x, self.y = center(layer["x"], layer["y"])
        self.s = 8.2*layer.get("size", 22)/100
        self.h = 8.2*layer.get("height", layer.get("size", 22))/100
        self.flip = -1 if layer.get("flip") else 1
        a = math.radians(layer.get("angle", 0))
        self.sin, self.cos = math.sin(a), math.cos(a)
        self.ink = page.ink
        self.width = min(1.6, max(.75, math.sqrt(self.s)*.86))

    def pts(self, points):
        return [(self.x + self.flip*x*self.s*self.cos - y*self.h*self.sin,
                 self.y + self.flip*x*self.s*self.sin + y*self.h*self.cos) for x,y in points]

    def line(self, points, ink=None, weight=1, smooth=True):
        path = B.catmull(points, per=8) if smooth and len(points)>2 else points
        self.p.paint(self.pts(path), ink=ink or self.ink, width=weight*self.width)

    def shape(self, points, color, *, edge=True, smooth=False, alpha=1.0, base=False, weight=1):
        path = B.catmull(points, per=7, closed=True) if smooth else points
        self.p.paint(self.pts(path), fill=color, ink=self.ink if edge else None, closed=True,
                     opacity=alpha, width=self.width*weight, base=base)

    def oval(self, x, y, rx, ry, color=None, tilt=0, **kw):
        self.shape(B.ellipse_pts(x, y, rx, ry, n=36, rough=.022, rot=math.radians(tilt)), color, **kw)

    def shade(self, points, color=None):
        self.p.paint(self.pts(points), shade=True, fill=color or (105, 84, 73))

    def dot(self, x, y, r=1.2, ink=None):
        x, y = self.pts([(x, y)])[0]
        r = max(1.6, r * min(self.s, self.h))
        d = ImageDraw.Draw(self.p.image)
        d.ellipse((x-r,y-r*1.12,x+r,y+r*1.12),fill=ink or self.ink)

    def draw(self, kind, color):
        l, f, o, d = self.line, self.shape, self.oval, self.dot
        if kind == "oval":
            o(0,0,49,49,color or BLUE)
        elif kind == "heart":
            f(heart(0,-4,47),color or RED,edge=False)
            l([(-30,-9),(-30,-19),(-23,-24)], WHITE, 1.8)
        elif kind == "moon":
            f([(-4,-48),(-31,-30),(-38,-4),(-29,23),(-8,42),(19,45),(42,28),
               (24,29),(3,20),(-12,2),(-15,-22)],color or GOLD,smooth=True)
            self.shade([(-35,8),(-20,26),(-6,35),(23,41),(4,44),(-16,38),(-27,25)])
            for x,y,r in [(-27,-8,2.7),(-26,1,1.5),(-18,21,3.4)]:
                o(x,y,r,r,(198,132,61),edge=False)
        elif kind == "star":
            f([(0,-49),(10,-10),(42,1),(10,10),(0,48),(-9,10),(-40,0),(-10,-9)],color or GOLD,
              edge=not self.p.wax and self.s>.86, smooth=False)
        elif kind == "sun":
            for n in range(13):
                a = math.tau*n/13
                l([(math.sin(a)*r,math.cos(a)*r) for r in (33,random.uniform(38,49))],color or GOLD,2.2)
            o(0,0,27,27,color or GOLD,edge=False)
            d(-8,-3,1.8);d(8,-3,1.8)
            l([(-5,6),(0,9),(5,6)])
        elif kind == "cloud":
            f([(-45,15),(-48,3),(-38,-8),(-26,-7),(-18,-23),(2,-26),(17,-12),
               (27,-13),(38,-4),(37,0),(48,7),(41,16),(15,19),(-18,22)],
              color or (169,199,212),smooth=True,alpha=.6,weight=.75)
            l([(-29,14),(-18,11),(-5,11)],(109,143,165),.65)
        elif kind == "flower":
            c = color or (194,91,95)
            l([(0,46),(3,25),(-2,1),(-4,-18)],GREEN,1.35)
            f([(3,27),(-17,22),(-27,6),(-9,11)],GREEN,smooth=True)
            f([(2,35),(11,20),(28,15),(20,30)],(117,149,87),smooth=True)
            for i in range(6):
                a = 60*i
                o(-4+math.cos(math.radians(a))*14,-22+math.sin(math.radians(a))*14,
                  12,9,mix(c,WHITE,random.uniform(0,.26)),a,weight=.69)
            o(-4,-22,7,7,GOLD)
            for _ in range(7):
                d(random.uniform(-9,0),random.uniform(-25,-19),.66)
        elif kind == "tree":
            l([(-1,48),(1,7),(3,-26)],(110,77,55),2.5)
            for i in range(4):
                b = 12+i*8
                y = -48+i*16
                f([(1,y),(b*.62,y+17),(b,y+26),(2,y+30),(-b,y+25),(-b*.55,y+16)],
                  mix(color or GREEN,WHITE,(3-i)*.07),weight=.73)
                l([(-b*.68,y+22),(1,y+17),(b*.71,y+23)],self.ink,.55)
        elif kind == "bird":
            c = color or BLUE
            for x in (-4,8):
                l([(x,12),(x+1,27),(x+8,28)],weight=.9,smooth=False)
            f([(-20,-2),(-48,-12),(-39,6),(-20,12)],c)
            f([(-31,3),(-11,-6),(3,-21),(18,-25),(32,-14),(29,6),(17,17),
               (-4,17),(-22,11)],mix(c,WHITE,.27),smooth=True,base=True)
            f([(30,-13),(46,-10),(31,-6)],GOLD)
            o(16,-2,11,9,(208,112,61),edge=False)
            f([(-26,4),(-8,-5),(4,0),(-2,9),(-17,9)],c,smooth=True)
            d(21,-15,1.7)
            self.shade([(-20,4),(-1,1),(-6,8),(-17,8)])
        elif kind in ("rabbit", "cat"):
            rabbit = kind=="rabbit"
            fur = color or ((250,226,192) if rabbit else (181,132,88))
            shade = mix(fur,INK,.32)
            pink = (225,138,133)
            if rabbit:
                o(-26,29,8,8,WHITE,base=True)
            else:
                l([(-18,37),(-31,33),(-39,19),(-35,2),(-42,-3)],shade,4)
            f([(-18,4),(-25,18),(-22,37),(-11,42),(15,41),(22,30),(16,6)],
              fur,smooth=True,base=True)
            o(-12,40,10,4.5,fur,-5,base=True)
            o(12,40,10,4.5,fur,4,base=True)
            if rabbit:
                for x,t in [(-11,-15),(9,7)]:
                    o(x,-27,6,21,fur,t,base=True)
                    o(x,-28,2.8,15,pink,t,edge=False)
                o(1,-3,23,17,fur,base=True)
            else:
                f([(-23,-31),(-13,-23),(4,-25),(18,-22),(27,-32),(26,-13),(28,0),
                   (20,11),(0,15),(-17,12),(-25,0),(-23,-13)],fur,base=True)
                f([(-21,-27),(-13,-20),(-20,-15)],pink,edge=False)
                f([(23,-26),(16,-19),(23,-14)],pink,edge=False)
                for x in (-6,2,10):
                    l([(x,-22),(x+2,-16)],shade,1.8)
                for side in (-1,1):
                    for i in range(3):
                        l([(side*16,i*2),(side*32,i*4-2)],weight=.65)
            for x in (-10,11):
                o(x*1.32,1.2,4,2.2,pink,edge=False)
                d(x,-4,1.36)
                if self.s > 3:
                    d(x-.35,-4.5,.25,WHITE)
            d(1,0,.95)
            l([(-3,2.2),(-1,3.5),(1,1.6),(3,3.3),(5,2.2)],weight=.77)
            self.shade([(-23,17),(-16,15),(-16,27),(-9,33),(-15,36),(-22,31)],shade)
            f(heart(1,23,8),RED,edge=False)
            o(-10,21,4,8,fur,-47,base=True)
            o(11,21,4,8,fur,47,base=True)
        elif kind == "letter":
            f([(-45,-25),(44,-26),(46,28),(-46,28)],color or (228,196,143),base=True)
            l([(-45,26),(0,-5),(45,27)],weight=.8,smooth=False)
            f([(-45,-24),(44,-26),(3,7),(-2,8)],mix(color or (232,191,158),WHITE,.17),base=True)
            o(0,6,8,7,RED)
            f(heart(0,5,3.75),WHITE,edge=False)
            l([(-42,25),(-11,25)],weight=.6)
        elif kind == "cup":
            c = color or (104,151,178)
            l([(-17,-25),(-22,-34),(-15,-42),(-17,-50)],(130,119,103),.72)
            l([(4,-23),(7,-30),(3,-39)],(130,119,103),.72)
            o(0,37,48,8,(180,162,136),edge=False,alpha=.54)
            o(29,8,15,17,c,-10)
            o(30,8,9,11,WHITE,-10,base=True)
            f([(-37,-15),(26,-16),(24,26),(18,35),(-24,35),(-34,29)],c,base=True)
            o(-5,-15,32,7,WHITE,base=True)
            o(-5,-14,28,4,(110,62,32),edge=False)
            self.shade([(10,-6),(24,-10),(22,28),(14,34),(8,34)])
            l([(-30,-4),(-29,10),(-28,19)],WHITE,1.9)
            f(heart(-9,11,7),RED,edge=False)
        elif kind == "book":
            c = color or GREEN
            f([(-46,-21),(-2,-15),(44,-26),(49,25),(2,34),(-47,26)],c,base=True)
            for side in (-1,1):
                f([(1,-18),(side*18,-28),(side*39,-26),(side*43,18),
                   (side*24,19),(1,28)],(237,214,172),base=True)
                for y in range(-12,15,5):
                    l([(side*7,y+2),(side*23,y-3),(side*random.uniform(27,36),y-4)],(113,100,84),.55)
                l([(side*5,27),(side*24,22),(side*43,21)],weight=.55)
            f([(8,-20),(14,-23),(17,33),(13,29),(10,35)],RED,edge=False)
        elif kind == "boat":
            c = color or (77,127,161)
            l([(0,21),(-1,-44)],weight=1.55)
            f([(-3,-38),(-9,9),(-39,10)],WHITE,base=True)
            f([(1,-33),(34,8),(3,9)],mix(c,WHITE,.40),base=True)
            f([(0,-44),(18,-40),(0,-35)],RED,edge=False)
            f([(-47,15),(46,13),(33,28),(-30,30)],c,base=True)
            l([(-40,20),(-4,21),(40,18)],WHITE,1.35)
            for x,y,w in [(-45,35,67),(-17,40,57),(-38,44,32)]:
                l([(x,y),(x+w*.45,y+1),(x+w,y-1)],c,.91)
        elif kind == "house":
            c = color or (183,80,58)
            f([(16,-25),(16,-42),(25,-41),(25,-18)],mix(c,INK,.2))
            f([(-36,-8),(-2,-39),(37,-11),(35,38),(-36,40)],mix(c,WHITE,.70),base=True)
            f([(-45,-7),(-4,-46),(42,-12),(41,-5),(-4,-34),(-40,-2)],c,base=True)
            for x in (-23,21):
                f([(x-7,1),(x+7,0),(x+7,17),(x-7,18)],GOLD,base=True)
                l([(x,1),(x,17)],weight=.7)
                l([(x-7,9),(x+7,8)],weight=.72)
                l([(x-9,19),(x+9,18)],weight=1.4)
            f([(-8,39),(-9,10),(6,9),(7,38)],GREEN)
            d(3,26,.94,GOLD)
            o(-3,-14,5,5,GOLD)
            self.shade([(28,-11),(36,-9),(34,37),(28,36)])
            l([(-48,41),(-16,40),(13,41),(47,38)],weight=.81)
        elif kind == "lamp":
            c = color or GOLD
            o(0,37,24,5,(167,136,88))
            l([(0,34),(1,-9)],weight=2.2)
            l([(3,36),(4,-7)],weight=.85)
            o(1,-5,9,9,GOLD,edge=False)
            f([(-17,-40),(17,-40),(33,-9),(24,-5),(-25,-5),(-33,-10)],c,base=True)
            for x in (-14,-7,0,7,14):
                l([(x,-38),(x*1.7,-9)],weight=.55)
            l([(21,-5),(20,14)],weight=.65)
            d(20,15,1.4)


def render(scene, style, seed):
    random.seed(seed)
    page = Page(style)
    for layer in scene["layers"]:
        page.layer(layer)
    if scene.get("caption"):
        page.lettering(scene["caption"], 450, 911, 34, page.ink if not page.wax else BLUE)
    # A little drawn sprig in the margin; no account or device identifiers.
    page.paint([(792,972),(802,961),(818,955)], ink=GREEN, width=1.05)
    for x,y,r in [(801,956,-1),(812,963,.32),(820,955,-.2)]:
        page.paint(B.ellipse_pts(x,y,6.5,2.6,rot=r), fill=GREEN, closed=True)
    result = io.BytesIO()
    page.image.convert("RGB").save(result, "JPEG", quality=94, subsampling=0)
    return result.getvalue()


if __name__ == "__main__":
    if sys.platform == "linux":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (100 << 20, 100 << 20))
        resource.setrlimit(resource.RLIMIT_CPU, (10, 11))
    doc = json.loads(sys.stdin.buffer.read(14400))
    validate(doc["scene"])
    if doc["style"] not in STYLES:
        raise ValueError("style")
    sys.stdout.buffer.write(render(doc["scene"], doc["style"], doc["seed"]))

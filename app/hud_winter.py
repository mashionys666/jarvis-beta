"""A small seasonal layer for the pinned particle orb. No timer or window of its own."""
from __future__ import annotations

from functools import lru_cache
import math
import random
import time


def in_season(local=None):
    local = local or time.localtime()
    return local.tm_mon == 12 and 18 <= local.tm_mday <= 26


def _curve(start, *arcs):
    points = [start]
    for a, b, end in arcs:
        x, y = points[-1]
        for step in range(1, 25):
            t = step / 24
            r = 1 - t
            points.append((r**3*x + 3*r*r*t*a[0] + 3*r*t*t*b[0] + t**3*end[0],
                           r**3*y + 3*r*r*t*a[1] + 3*r*t*t*b[1] + t**3*end[1]))
    return points


@lru_cache(maxsize=1)
def _velvet():
    from PIL import Image, ImageDraw, ImageFilter

    k = 3
    art = Image.new("RGBA", (214*k, 132*k))
    d = ImageDraw.Draw(art)
    rng = random.Random(2412)

    def scaled(path):
        return [(round(x*k), round(y*k)) for x, y in path]

    def fill(color, *args):
        d.polygon(scaled(_curve(*args)), color)

    def stroke(color, width, *args):
        d.line(scaled(_curve(*args)), color, width=round(k*width), joint="curve")

    def bead(x, y, radius, color):
        d.ellipse(scaled([(x-radius,y-radius), (x+radius,y+radius)]), color)

    # Fold the tip over the left edge, clear of the live badge on the right.
    fill("#7c102b", (39,87), ((41,47),(70,9),(113,8)), ((149,6),(169,30),(190,50)),
         ((136,50),(96,85),(68,104)), ((68,89),(72,67),(79,54)), ((65,60),(54,73),(49,91)))
    fill("#b41936", (43,83), ((47,37),(85,8),(115,9)), ((145,8),(162,29),(182,43)),
         ((134,40),(94,76),(70,95)), ((73,79),(75,54),(90,38)), ((70,47),(53,62),(46,83)))
    fill("#e62d40", (45,72), ((62,7),(117,3),(146,19)), ((107,7),(70,33),(45,72)))
    fill("#ee3441", (77,75), ((91,12),(114,-3),(163,31)), ((171,36),(174,43),(179,46)),
         ((136,44),(105,55),(77,85)))
    fill("#ff6260", (86,55), ((101,6),(123,8),(145,20)), ((123,13),(106,22),(86,55)))
    fill("#c11935", (99,71), ((132,30),(146,50),(160,37)), ((145,54),(124,46),(99,71)))
    stroke("#ff9a78", 1.3, (63,40), ((77,20),(99,11),(117,11)))
    stroke("#f19b54", 1.5, (69,91), ((100,51),(140,37),(182,43)))
    # A tiny gold, six-point embroidered crystal.
    for i in range(6):
        a = i*math.pi/3 + .23
        for length, radius in ((4, 1.0), (7, .85)):
            bead(116+math.cos(a)*length, 36+math.sin(a)*length, radius, "#ffdf92")
        stroke("#ffd880", 1, (116,36), ((116,36),(116,36),(116+math.cos(a)*7,36+math.sin(a)*7)))
    bead(116,36,2,"#fff8db")

    # The cuff curves over the same sphere as the particle shell.
    upper = _curve((60,98), ((85,59),(135,35),(184,43)))
    lower = _curve((76,115), ((101,83),(148,58),(193,65)))
    d.polygon(scaled(upper + lower[::-1]), "#e3e7f0")
    for i in range(25):
        x,y = upper[i]
        u,v = lower[i]
        bead(u,v-3,5+rng.random()*1.6,"#aab6cd")
        bead(u-1,v-5,6+rng.random()*2,"#dfe3ef")
        bead((x+u)/2,(y+v)/2-2,10+rng.random()*2.5,"#fff6e7")
        bead(x+4,y+3,5+rng.random()*2,"#fffdf5")
    for _ in range(190):
        i = rng.randrange(25)
        x,y = upper[i]
        u,v = lower[i]
        t = rng.random()
        bead(x+(u-x)*t+rng.uniform(-3,3),y+(v-y)*t, rng.uniform(.3,1.35),
             "#fffefd" if t < .7 else "#fff0db")
    for i in range(40):
        a = i*math.pi/20
        bead(44+13*math.cos(a),86+13*math.sin(a),rng.uniform(3,6),
             "#d9dfef" if math.sin(a)>.1 else "#fff7e8")
    bead(44,86,15,"#f3eced")
    bead(42,82,13,"#fffbef")
    bead(38,78,6,"#ffffff")
    shadow = Image.new("RGBA", art.size, "#351831")
    shadow.putalpha(art.getchannel("A").filter(ImageFilter.GaussianBlur(k*2)).point(lambda a: a*.36))
    base = Image.new("RGBA",art.size)
    base.alpha_composite(shadow,(0,k*3))
    base.alpha_composite(art)
    return base.crop((16*k,0,208*k,132*k))


def _sprite(image):
    import numpy as np
    a = np.asarray(image,dtype=np.uint16)
    alpha = a[...,3:4]
    bgra = a[..., [2,1,0,3]].copy()
    bgra[...,:3] = (bgra[...,:3]*alpha + 127)//255
    return bgra, 255-alpha


@lru_cache(maxsize=4)
def _hat(size):
    from PIL import Image
    return _sprite(_velvet().resize((round(.6*size),round(132*size/320)), Image.Resampling.LANCZOS))


@lru_cache(maxsize=96)
def _flake(radius, phase_x, phase_y):
    import numpy as np
    y,x = np.ogrid[-radius:radius+2, -radius:radius+2]
    r2 = (x-phase_x/4)**2 + (y-phase_y/4)**2
    width = radius/2.75
    a = np.rint(205*np.exp(-r2/(width*width))+46*np.exp(-r2/(width*width*4))).astype(np.uint16)[...,None]
    return (a*np.array([255,247,232,255],dtype=np.uint16)+127)//255, 255-a


def _over(frame, image, x, y, opacity):
    pixels, inverse = image
    if opacity < 1:
        gain = round(255*opacity)
        pixels = (pixels*gain+127)//255
        inverse = 255-pixels[...,3:4]
    h,w = pixels.shape[:2]
    dst = frame[y:y+h,x:x+w]
    dst[:] = pixels + (dst*inverse+127)//255


def _field():
    rng = random.Random(571)
    for i in range(30):
        z = rng.random()
        yield ((i+rng.random())/30, rng.random(), (.056+.089*z), 1.7+4.3*z, rng.random()*math.tau)


_FLAKES = tuple(_field())


def paint(frame, elapsed, strength=1.0, *, cue=None):
    """Blend small premultiplied BGRA sprites, using the orb's existing clock."""
    size = len(frame)
    if size < 96 or strength <= 0:
        return
    swing = cue.swing if cue else 0.
    charge = cue.charge if cue else 0.
    blend = cue.blend if cue else 0.
    # The cap bobs on landing, then makes room for the constellation.
    _over(frame, _hat(size), round(size*(.05 + .045*swing)), round(size*(.05*charge + .026*abs(swing))),
          strength * (1 - .92*blend))
    for x0,y0,speed,radius,phase in _FLAKES:
        v = (y0+elapsed*speed) % 1
        x = .09 + .82*x0 + .04*math.sin(phase+elapsed*.84) + .018*math.sin(elapsed*.46)
        x = min(.96, max(.04, x - .08*swing*(1-v)))
        y = .04+.92*v
        distance = math.hypot(x-.5, y-.5)
        # Fade on entry/exit and keep the bright neural core legible.
        alpha = strength*min(1,v*9,(1-v)*8)*min(1,max(.09,(distance-.14)*5))
        alpha *= .8+.19*math.sin(phase+elapsed*1.35)
        if alpha < .08:
            continue
        r = max(2, min(7,round(radius*size/320)))
        px,fx = divmod(round(x*size*4),4)
        py,fy = divmod(round(y*size*4),4)
        _over(frame, _flake(r,fx,fy), px-r, py-r, alpha)

"""Small, DPI-aware line icons and the editor's primary action."""
from __future__ import annotations

import tkinter as tk

from app.composer_actions import COMPOSER_ACTIONS


def _symbol(master, name, color, size):
    from PIL import Image, ImageDraw, ImageTk

    # Draw once on theme change. Keep the vector paths independent of emoji fonts.
    image = Image.new("RGBA", (96, 96))
    pen = ImageDraw.Draw(image)
    def line(*points):
        pen.line([v * 4 for v in points], fill=color, width=7, joint="curve")

    if name == "snip":
        for x, y, dx, dy in ((3, 3, 1, 1), (21, 3, -1, 1), (3, 21, 1, -1), (21, 21, -1, -1)):
            line(x+5*dx, y, x, y, x, y+5*dy)
        pen.rounded_rectangle((26, 30, 70, 66), radius=5, width=6, outline=color)
    elif name == "file":
        pen.rounded_rectangle((8, 24, 88, 80), radius=10, width=7, outline=color)
        line(3, 12, 20, 12)
        line(3, 7, 3, 5, 4, 4, 10, 4, 13, 7)
    elif name == "voice":
        pen.rounded_rectangle((34, 6, 62, 57), radius=14, width=7, outline=color)
        pen.arc((17, 18, 79, 75), 0, 180, fill=color, width=7)
        line(12, 18, 12, 22)
        line(8, 22, 16, 22)
    elif name == "fold":
        pen.rounded_rectangle((7, 12, 89, 84), radius=12, width=7, outline=color)
        line(9, 4, 9, 20)
        line(17, 9, 14, 12, 17, 15)
    return ImageTk.PhotoImage(image.resize((size, size), Image.Resampling.LANCZOS), master=master)


def style_tools(hud):
    """Leave room for the meter and translated labels on small displays."""
    theme = hud.THEME
    wide = hud._dock_width >= 500
    size = max(16, min(23, round(hud.root.winfo_fpixels("1i") * .16)))
    inputs = [(getattr(hud, f"btn_{action.control}"), action.icon) for action in COMPOSER_ACTIONS]
    for button, name in (*inputs, (hud.btn_voice, "voice"), (hud._conversation.fold, "fold")):
        show = bool(name) and (wide or name == "fold")
        icon = _symbol(button, name, theme["primary"], size) if show else ""
        button.configure(image=icon, compound="left", padx=7 if show else 4)
        button._tool_icon = icon
    hud._send_cap.configure(bg=theme["INPUT"])
    draw_send_cap(hud)


def _gradient(colors, width, height):
    from PIL import Image, ImageColor

    strip = Image.new("RGB", (len(colors), 1))
    strip.putdata([ImageColor.getrgb(c) for c in colors])
    return strip.resize((width, height), Image.Resampling.BILINEAR)


def spectrum(t):
    return t["primary"], t.get("sunset", t["accent"]), t.get("prism", t["voice"])


def light_rail(canvas, theme, width, x, y, tag, *, active):
    """Cache one horizontal texture per surface, independent of panel height."""
    from PIL import Image, ImageTk

    colors = spectrum(theme)
    base = theme["bubble_bd"] if tag == "dock_bg" else theme["dim"]
    key = (width, colors, base, active)
    if getattr(canvas, "_rail_key", None) != key:
        size = max(1, width), 2 if active else 1
        strip = _gradient([base, *colors, base], *size)
        strip = Image.blend(Image.new("RGB", size, base), strip, .89 if active else .54)
        canvas._rail = ImageTk.PhotoImage(strip, master=canvas)
        canvas._rail_key = key
    canvas.create_image(x, y, image=canvas._rail, anchor="nw", tags=tag)


def draw_send_cap(hud):
    """Native label, keyboard focus and command over a cached antialiased capsule."""
    from PIL import Image, ImageDraw, ImageTk

    cap, btn = hud._send_cap, hud.btn_send
    t = hud.THEME
    btn.configure(image="", compound="center", padx=0, pady=0, highlightthickness=0)
    width, height = btn.winfo_reqwidth() + 36, btn.winfo_reqheight() + 14
    cap.configure(width=width, height=height)
    cap.delete("all")
    mask = Image.new("L", (4 * width, 4 * height))
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, width*4-1, height*4-1), radius=height*2, fill=255)
    mask = mask.resize((width, height), Image.Resampling.LANCZOS)
    cap._fills = []
    for hover in (False, True):
        if t.get("sunset") and t["prism"] != t["accent"]:
            colors = t["primary"], t["send_bg"], t["sunset"]
        else:
            # Keep the label on its contrast-checked color even if the two
            # user swatches are far apart in luminance.
            colors = t["primary"], t["send_bg"], t["send_bg"], t["send_bg"]
        img = _gradient(colors, width, height)
        if hover:
            shade = t["send_hover"] if t["send_text"] != "#FFFFFF" else "#000000"
            img = Image.blend(img, Image.new("RGB", img.size, shade), .25)
        bg = Image.new("RGB", img.size, t["INPUT"])
        bg.paste(img, mask=mask)
        cap._fills.append(ImageTk.PhotoImage(bg, master=cap))
    btn.configure(image=cap._fills[0])
    cap.create_window(width//2, height//2, width=width, height=height, window=btn)
    if not getattr(btn, "_has_glint", False):
        btn.bind("<Enter>", lambda _: btn.configure(image=cap._fills[1]), add="+")
        btn.bind("<Leave>", lambda _: btn.configure(image=cap._fills[0]), add="+")
        btn._has_glint = True
    cap.bind("<ButtonRelease-1>", lambda _: btn.invoke())

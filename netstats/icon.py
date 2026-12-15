"""Pure-Pillow Mono Rose Peak icon generator with zero heavy runtime imports."""

from __future__ import annotations

from functools import lru_cache
import io

from PIL import Image, ImageDraw


@lru_cache(maxsize=4)
def create_app_icon_image(size: int = 64) -> Image.Image:
    """Create the NetStats 'Mono Rose Peak' app icon (supersampled for crisp scaling)."""
    canvas_size = 512
    img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = 24
    radius = 116
    draw.rounded_rectangle(
        (pad, pad, canvas_size - pad, canvas_size - pad),
        radius=radius,
        fill=(20, 20, 25, 255),
        outline=(63, 63, 70, 255),
        width=12,
    )

    bar_w = 54
    gap = 24
    x0 = 112
    y_bot = 404
    bars = [
        (84, (203, 213, 225, 255)),
        (136, (248, 250, 252, 255)),
        (192, (248, 250, 252, 255)),
        (250, (244, 63, 94, 255)),
    ]
    for idx, (height, color) in enumerate(bars):
        bx0 = x0 + idx * (bar_w + gap)
        draw.rounded_rectangle(
            (bx0, y_bot - height, bx0 + bar_w, y_bot),
            radius=bar_w // 2,
            fill=color,
        )

    cx = 365.0
    top_y = 88.0
    half_w = 48.0
    ch_h = 36.0
    thick = 20.0
    pts = [
        (cx, top_y),
        (cx + half_w, top_y + ch_h),
        (cx + half_w - thick * 0.72, top_y + ch_h + thick * 0.72),
        (cx, top_y + thick * 1.12),
        (cx - half_w + thick * 0.72, top_y + ch_h + thick * 0.72),
        (cx - half_w, top_y + ch_h),
    ]
    draw.polygon(pts, fill=(244, 63, 94, 255))

    return img.resize((size, size), Image.Resampling.LANCZOS)


def create_tk_png_bytes(size: int = 32) -> bytes:
    """Return PNG bytes suitable for tk.PhotoImage(data=...)."""
    buf = io.BytesIO()
    create_app_icon_image(size=size).save(buf, format="PNG")
    return buf.getvalue()

"""tandem's two rings on the shape every Mac app icon has, as an .icns: make_icon.py <file>"""

from __future__ import annotations

import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter

FULL = 1024
SCALE = 2  # drawn larger, then scaled down
# Apple's template: a rounded square of 824 in the middle of 1024, with a soft shadow.
EDGE, RADIUS = 100, 185
PAPER_TOP, PAPER_BOTTOM = (255, 253, 250), (241, 233, 221)
UNIT = 10  # the rings are drawn on the 64 by 64 of packaging/windows/msi/make_icon.py


def draw() -> Image.Image:
    size = FULL * SCALE
    shape = Image.new("L", (size, size))
    box = [EDGE * SCALE, EDGE * SCALE, (FULL - EDGE) * SCALE - 1, (FULL - EDGE) * SCALE - 1]
    ImageDraw.Draw(shape).rounded_rectangle(box, RADIUS * SCALE, fill=255)

    shadow = ImageChops.offset(shape, 0, 10 * SCALE).filter(ImageFilter.GaussianBlur(10 * SCALE))
    picture = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    picture.putalpha(shadow.point(lambda a: a * 3 // 10))

    down = Image.linear_gradient("L").resize((size, size))
    paper = Image.composite(Image.new("RGB", (size, size), PAPER_BOTTOM),
                            Image.new("RGB", (size, size), PAPER_TOP), down).convert("RGBA")
    pen = ImageDraw.Draw(paper)
    middle = FULL / 2
    for left, colour in ((6, "#C2573A"), (24, "#3B3632")):
        # Both rings together are 58 wide and 40 high; their middle is at (32, 31).
        x, y = middle + (left - 3 - 32) * UNIT, middle + (11 - 31) * UNIT
        pen.ellipse([round(v * SCALE) for v in (x, y, x + 40 * UNIT, y + 40 * UNIT)],
                    outline=colour, width=6 * UNIT * SCALE)
    paper.putalpha(shape)
    return Image.alpha_composite(picture, paper).resize((FULL, FULL), Image.Resampling.LANCZOS)


def write(path: str) -> None:
    icon = draw()
    smaller = [icon.resize((s, s), Image.Resampling.LANCZOS) for s in (512, 256, 128, 64, 32)]
    icon.save(path, "ICNS", append_images=[icon, *smaller])


if __name__ == "__main__":
    write(sys.argv[1])

"""The two rings of tandem's tray icon (app.tray_icon) as an .ico. Run by the bundled Python."""

import sys

from PIL import Image, ImageDraw

SCALE = 16  # of the 64 by 64 the tray icon is drawn on

picture = Image.new("RGBA", (64 * SCALE, 64 * SCALE))
draw = ImageDraw.Draw(picture)
for left, colour in ((6, "#C2573A"), (24, "#3B3632")):
    # Qt centres a 6 wide line on the circle; Pillow draws it inwards from the box.
    box = [(left - 3) * SCALE, 11 * SCALE, (left + 37) * SCALE, 51 * SCALE]
    draw.ellipse(box, outline=colour, width=6 * SCALE)
picture.resize((256, 256), Image.Resampling.LANCZOS).save(
    sys.argv[1], sizes=[(s, s) for s in (16, 20, 24, 32, 40, 48, 64, 256)])

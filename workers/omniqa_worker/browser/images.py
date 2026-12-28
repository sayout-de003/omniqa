"""Pixel comparison."""

import io

from PIL import Image, ImageChops, ImageFilter

CHANGED_SHARE = 0.001  # of the pixels


def compare_images(before: bytes, after: bytes) -> tuple[float, list[list[int]], bytes]:
    """(changed share, changed boxes, picture with the changes in red). Isolated pixels, which font smoothing
    causes, are ignored."""
    a, b = (Image.open(io.BytesIO(x)).convert("RGB") for x in (before, after))
    size = (max(a.width, b.width), max(a.height, b.height))
    pads = [Image.new("RGB", size, "white") for _ in range(2)]
    pads[0].paste(a)
    pads[1].paste(b)
    channels = ImageChops.difference(*pads).split()
    strongest = ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2])
    changed = strongest.point(lambda v: 255 if v > 32 else 0)
    # Keep a pixel when at least 3 of the 9 around it changed. Eroding instead would erase thin text strokes.
    crowded = changed.filter(ImageFilter.Kernel((3, 3), [1] * 9, scale=9)).point(lambda v: 255 if v >= 84 else 0)
    mask = ImageChops.darker(changed, crowded)
    share = mask.histogram()[255] / (size[0] * size[1])
    step, boxes = 100, []
    for top in range(0, size[1], step):
        band = mask.crop((0, top, size[0], min(top + step, size[1]))).getbbox()
        if not band:
            continue
        box = [band[0], top + band[1], band[2], top + band[3]]
        if boxes and box[1] - boxes[-1][3] <= 10:
            last = boxes[-1]
            boxes[-1] = [min(last[0], box[0]), last[1], max(last[2], box[2]), box[3]]
        else:
            boxes.append(box)
    faded = Image.blend(pads[1], Image.new("RGB", size, "white"), 0.6)
    faded.paste(Image.new("RGB", size, (220, 30, 30)), mask=mask)
    out = io.BytesIO()
    faded.save(out, "PNG", optimize=True)
    return share, boxes[:20], out.getvalue()

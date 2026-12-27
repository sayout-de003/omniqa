import io

from omniqa_worker.browser.audit import CHANGED_SHARE, compare_images
from PIL import Image, ImageDraw


def png(draw=None) -> bytes:
    image = Image.new("RGB", (400, 300), "white")
    if draw:
        draw(ImageDraw.Draw(image))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def test_thin_strokes_such_as_text_count_as_a_change():
    share, boxes, _ = compare_images(png(), png(lambda d: [d.line((20, y, 380, y), "black") for y in (20, 24, 28)]))
    assert share > CHANGED_SHARE and boxes


def test_equal_pages_and_isolated_pixels_do_not():
    assert compare_images(png(), png())[0] == 0
    assert compare_images(png(), png(lambda d: d.point([(x, y) for x in range(10, 390, 10) for y in range(10, 290, 10)], "black")))[0] == 0

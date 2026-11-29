import io

import pytest
from PIL import Image

from app.app import InputError, parse_rects_payload, parse_words_payload
from app.imaging import (
    MAX_SIDE,
    ImageValidationError,
    render_masked,
    validate_png_bytes,
)
from tests.conftest import png_bytes


def _pixel(png, x, y):
    with Image.open(io.BytesIO(png)) as im:
        return im.convert("RGB").getpixel((x, y))


def test_validate_accepts_max_side_boundary():
    w, h, sha = validate_png_bytes(png_bytes(width=MAX_SIDE, height=1))
    assert (w, h) == (MAX_SIDE, 1)
    assert len(sha) == 64


@pytest.mark.parametrize(
    "blob",
    [
        b"",
        b"GIF89a",
        b"\x89PNG\r\n\x1a\n" + b"junk",
    ],
)
def test_validate_rejects_non_png(blob):
    with pytest.raises(ImageValidationError):
        validate_png_bytes(blob)


def test_validate_rejects_rgba_and_oversize():
    buf = io.BytesIO()
    Image.new("RGBA", (10, 10), (255, 255, 255, 255)).save(buf, "PNG")
    with pytest.raises(ImageValidationError):
        validate_png_bytes(buf.getvalue())
    with pytest.raises(ImageValidationError):
        validate_png_bytes(png_bytes(width=MAX_SIDE, height=MAX_SIDE + 1))


def test_render_paints_exact_half_open_box():
    png = render_masked(
        png_bytes(width=20, height=20), [{"x0": 5, "y0": 5, "x1": 10, "y1": 10}]
    )
    assert _pixel(png, 4, 4) == (255, 255, 255)
    assert _pixel(png, 5, 5) == (0, 0, 0)
    assert _pixel(png, 9, 9) == (0, 0, 0)
    assert _pixel(png, 10, 10) == (255, 255, 255)


def test_render_clips_and_ignores_empty_boxes():
    png = render_masked(
        png_bytes(width=10, height=10),
        [
            {"x0": -50, "y0": -50, "x1": 4, "y1": 4},
            {"x0": 5, "y0": 5, "x1": 5, "y1": 9},  # zero width
            {"x0": 100, "y0": 100, "x1": 200, "y1": 200},  # outside
        ],
    )
    assert _pixel(png, 0, 0) == (0, 0, 0)
    assert _pixel(png, 3, 3) == (0, 0, 0)
    assert _pixel(png, 4, 4) == (255, 255, 255)


def test_render_output_is_rgb_png():
    png = render_masked(png_bytes(), [])
    with Image.open(io.BytesIO(png)) as im:
        assert im.format == "PNG"
        assert im.mode == "RGB"


def test_parse_words_accepts_box_and_bbox_and_xy_fields():
    words, page = parse_words_payload(
        {
            "page_no": 3,
            "words": [
                {"text": "a", "box": [0, 0, 10, 10]},
                {"text": "b", "bbox": [10, 10, 20, 20]},
                {"text": "c", "x0": 20, "y0": 20, "x1": 30, "y1": 30},
            ],
        },
        100,
        100,
    )
    assert page == 3
    assert [w["seq"] for w in words] == [1, 2, 3]
    assert words[1]["x0"] == 10


@pytest.mark.parametrize(
    "word",
    [
        {"text": "x", "box": [0, 0, 0, 10]},
        {"text": "x", "box": [0, 0, 101, 10]},
        {"text": "x", "box": [-1, 0, 5, 10]},
        {"text": "x", "box": [0, 0, 10]},
        {"text": "", "box": [0, 0, 10, 10]},
        {"text": "x"},
    ],
)
def test_parse_words_rejects_bad_boxes(word):
    with pytest.raises(InputError):
        parse_words_payload({"words": [word]}, 100, 100)


def test_parse_rects_accepts_lists_and_objects():
    rects = parse_rects_payload(
        {"rects": [[1, 2, 3, 4], {"x0": 5, "y0": 6, "x1": 7, "y1": 8}]},
        10,
        10,
    )
    assert rects == [
        {"x0": 1.0, "y0": 2.0, "x1": 3.0, "y1": 4.0},
        {"x0": 5.0, "y0": 6.0, "x1": 7.0, "y1": 8.0},
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"rects": []},
        {"rects": [[0, 0, 0, 1]]},
        {"rects": [[0, 0, 11, 1]]},
        {"rects": [["a", 0, 1, 1]]},
        {"rects": [[0, 0, 1]]},
    ],
)
def test_parse_rects_rejects_bad_input(payload):
    with pytest.raises(InputError):
        parse_rects_payload(payload, 10, 10)

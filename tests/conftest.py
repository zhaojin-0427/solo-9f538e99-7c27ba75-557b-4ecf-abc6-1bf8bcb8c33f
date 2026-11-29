import io
import json

import pytest
from PIL import Image

from app import create_app


def png_bytes(width=200, height=120, color=None, mode="RGB"):
    buf = io.BytesIO()
    if color is None:
        color = 128 if mode == "L" else (255, 255, 255)
    Image.new(mode, (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def words_payload(words, page_no=None):
    body = {"words": words}
    if page_no is not None:
        body["page_no"] = page_no
    return json.dumps(body).encode("utf-8")


def simple_words():
    # three words in a row
    return [
        {"text": "Alpha", "box": [10, 10, 60, 40]},
        {"text": "Beta", "box": [70, 10, 120, 40]},
        {"text": "Gamma", "box": [130, 10, 190, 40]},
        {"text": "Delta", "box": [10, 60, 70, 90]},
    ]


@pytest.fixture()
def app_and_worker(tmp_path):
    app = create_app(
        {
            "DATA_DIR": str(tmp_path / "data"),
            "ADMIN_PASSWORD": "secret",
            "SECRET_KEY": "test-secret",
            "START_WORKER": False,
            "TESTING": True,
        }
    )
    ext = app.extensions["archive"]
    yield app, ext["db"], ext["store"], ext["worker"]
    ext["db"].close()


@pytest.fixture()
def client(app_and_worker):
    app, *_ = app_and_worker
    with app.test_client() as c:
        yield c

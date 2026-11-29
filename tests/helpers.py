import io
import json
import re

from tests.conftest import png_bytes, simple_words, words_payload


def login(client):
    resp = client.post("/admin/login", data={"password": "secret"})
    assert resp.status_code == 302


def csrf(client):
    with client.session_transaction() as s:
        return s["csrf_token"]


def upload(
    client,
    page_no=1,
    words=None,
    image=None,
    publish=False,
    page_in_json=None,
    replace_failed_flag=False,
):
    words = simple_words() if words is None else words
    data = {
        "page_no": str(page_no),
        "image": (io.BytesIO(image or png_bytes()), "page.png"),
        "words": (io.BytesIO(words_payload(words, page_in_json)), "words.json"),
        "csrf_token": csrf(client),
    }
    if publish:
        data["publish"] = "1"
    if replace_failed_flag:
        data["replace_failed"] = "1"
    return client.post(
        "/admin/upload", data=data, content_type="multipart/form-data"
    )


def add_redactions(client, page_no, rects):
    return client.post(
        f"/admin/pages/{page_no}/redactions",
        data=json.dumps({"rects": rects}),
        content_type="application/json",
        headers={"X-CSRF-Token": csrf(client)},
    )


def render_once(worker):
    return worker.tick()


def search_hits(client, term):
    """Return the set of page numbers in the search results table."""
    html = client.get("/search", query_string={"q": term}).data.decode()
    return set(re.findall(r'href="/pages/(\d+)\?seq=', html))

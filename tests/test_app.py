import io
import os

from PIL import Image

from app.imaging import MAX_SIDE
from tests.conftest import png_bytes
from tests.helpers import add_redactions, csrf, login, render_once, search_hits, upload


def _pixel(png_bytes_data, x, y):
    with Image.open(io.BytesIO(png_bytes_data)) as im:
        return im.convert("RGB").getpixel((x, y))


def test_upload_validates_rgb_png(client):
    login(client)
    # greyscale is rejected
    resp = upload(client, image=png_bytes(mode="L"))
    assert resp.status_code == 400
    # palette is rejected
    buf = io.BytesIO()
    Image.new("RGB", (20, 20), "red").convert("P").save(buf, "PNG")
    resp = upload(client, image=buf.getvalue())
    assert resp.status_code == 400
    # oversized is rejected
    resp = upload(client, image=png_bytes(width=MAX_SIDE + 1, height=4))
    assert resp.status_code == 400


def test_upload_rejects_bad_words_json(client):
    login(client)
    resp = upload(client, words=[{"text": "x", "box": [10, 10, 9999, 40]}])
    assert resp.status_code == 400
    resp = upload(client, words=[{"text": "", "box": [1, 1, 5, 5]}])
    assert resp.status_code == 400
    resp = client.post(
        "/admin/upload",
        data={
            "page_no": "1",
            "image": (io.BytesIO(png_bytes()), "a.png"),
            "words": (io.BytesIO(b"{not json"), "w.json"),
            "csrf_token": csrf(client),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400


def test_draft_is_not_reader_visible(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    resp = upload(client, publish=False)
    assert resp.status_code == 302
    assert client.get("/pages/1").status_code == 404
    assert client.get("/search?q=Alpha").status_code == 200
    assert search_hits(client, "Alpha") == set()
    assert db.get_page_by_no(1)["status"] == "draft"


def test_publish_renders_and_masks(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    upload(client)
    assert add_redactions(client, 1, [[5, 5, 65, 45]]).status_code == 200
    # add_redactions on a draft does not trigger a render
    prepared = db.prepare_publish(1)
    assert prepared["version"] == 1
    assert render_once(worker) == 1

    page = db.get_page_by_no(1)
    assert page["status"] == "published"
    assert page["published_render_version"] == 1

    resp = client.get("/pages/1/1.png")
    assert resp.status_code == 200
    assert _pixel(resp.data, 20, 20) == (0, 0, 0)
    assert _pixel(resp.data, 150, 20) == (255, 255, 255)

    # Alpha is covered, Beta/Gamma are not
    assert b"Alpha" not in client.get("/pages/1").data
    assert b"Beta" in client.get("/pages/1").data
    assert search_hits(client, "Alpha") == set()
    assert search_hits(client, "Beta") == {"1"}


def test_redaction_partial_overlap_removes_whole_word(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    upload(client)
    # touches only the right 2px of Alpha's box (Alpha is 10..60)
    add_redactions(client, 1, [[58, 0, 100, 50]])
    db.prepare_publish(1)
    render_once(worker)
    words = {w["text"]: w for w in db.get_words(1)}
    assert words["Alpha"]["removed"] == 1
    assert words["Beta"]["removed"] == 1  # 70..120 also touched by 58..100
    assert words["Gamma"]["removed"] == 0
    assert words["Delta"]["removed"] == 0


def test_supplementary_redaction_kills_old_link_immediately(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    upload(client)
    db.prepare_publish(1)
    render_once(worker)
    old = client.get("/pages/1/1.png")
    assert old.status_code == 200

    resp = add_redactions(client, 1, [[100, 100, 150, 115]])
    assert resp.status_code == 200
    # accepted but not yet re-rendered: page off the shelf at once
    assert client.get("/pages/1").status_code == 404
    assert client.get("/pages/1/1.png").status_code == 404
    assert search_hits(client, "Alpha") == set()

    render_once(worker)
    page = db.get_page_by_no(1)
    assert page["status"] == "published"
    assert page["published_render_version"] == 2
    # old URL still dead permanently
    assert client.get("/pages/1/1.png").status_code == 404
    assert client.get("/pages/1/2.png").status_code == 200


def test_render_failure_keeps_page_off_and_other_pages_work(client, app_and_worker):
    app, db, store, worker = app_and_worker
    login(client)
    upload(client, page_no=1)
    upload(client, page_no=2)
    db.prepare_publish(1)
    db.prepare_publish(2)

    original = worker.renderer
    calls = {"n": 0}

    def flaky(image, redactions):
        calls["n"] += 1
        if calls["n"] == 1:  # page 1
            raise RuntimeError("boom")
        return original(image, redactions)

    worker.renderer = flaky
    render_once(worker)

    assert db.get_page_by_no(1)["status"] == "failed"
    assert db.get_page_by_no(2)["status"] == "published"
    assert client.get("/pages/1").status_code == 404
    assert client.get("/pages/2").status_code == 200
    assert search_hits(client, "Alpha") == {"2"}

    # retry succeeds once the renderer is healthy again
    worker.renderer = original
    resp = client.post(
        "/admin/pages/1/retry",
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert resp.status_code == 302
    render_once(worker)
    assert db.get_page_by_no(1)["status"] == "published"
    assert client.get("/pages/1/1.png").status_code == 200


def test_restart_resumes_pending_render(client, app_and_worker, tmp_path):
    app, db, store, worker = app_and_worker
    login(client)
    upload(client)
    db.prepare_publish(1)
    # simulate crash before worker ran
    app.config["START_WORKER"] = False
    # mark the job 'running' as if interrupted
    db._conn.execute("UPDATE render_jobs SET state = 'running'")
    db.close()

    from app import create_app

    app2 = create_app(
        {
            "DATA_DIR": app.config["DATA_DIR"],
            "ADMIN_PASSWORD": "secret",
            "SECRET_KEY": "test-secret",
            "START_WORKER": False,
            "TESTING": True,
        }
    )
    ext2 = app2.extensions["archive"]
    try:
        assert ext2["db"].get_job(1)["state"] == "pending"
        ext2["worker"].tick()
        assert ext2["db"].get_page_by_no(1)["status"] == "published"
        with app2.test_client() as c2:
            assert c2.get("/pages/1").status_code == 200
    finally:
        ext2["db"].close()


def test_single_persistent_image_per_page(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    upload(client)
    db.prepare_publish(1)
    render_once(worker)
    add_redactions(client, 1, [[1, 1, 5, 5]])
    render_once(worker)

    page = db.get_page_by_no(1)
    page_dir = os.path.dirname(store.path(page["image_path"]))
    files = [
        f for f in os.listdir(page_dir)
        if os.path.isfile(os.path.join(page_dir, f))
    ]
    assert files == [os.path.basename(page["image_path"])]
    # No scratch copies survive a successful render.
    assert os.listdir(store.tmp) == []


def test_failed_upload_does_not_replace_published_image(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    upload(client)
    db.prepare_publish(1)
    render_once(worker)
    original_sha = db.get_page_by_no(1)["image_sha256"]
    resp = upload(client, image=b"not a png")
    assert resp.status_code == 400
    assert db.get_page_by_no(1)["image_sha256"] == original_sha
    assert db.get_page_by_no(1)["status"] == "published"

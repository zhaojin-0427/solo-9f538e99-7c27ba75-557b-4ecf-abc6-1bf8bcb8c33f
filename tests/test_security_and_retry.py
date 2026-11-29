"""Focused tests for the reader/librarian security boundary and retry path."""

import io
import json

from PIL import Image

from tests.helpers import add_redactions, csrf, login, render_once, search_hits, upload


def test_admin_requires_login(client):
    assert client.get("/admin").status_code == 302
    assert client.get("/admin/pages/1").status_code == 302
    assert client.get("/admin/api/pages/1/status").status_code == 401
    resp = client.post(
        "/admin/upload",
        data={"page_no": "1"},
        content_type="multipart/form-data",
    )
    assert resp.status_code in (302, 401)


def test_wrong_password_rejected(client):
    resp = client.post("/admin/login", data={"password": "nope"})
    assert resp.status_code == 401
    with client.session_transaction() as s:
        assert not s.get("admin")


def test_csrf_required_for_mutations(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    resp = client.post(
        "/admin/pages/1/redactions",
        data=json.dumps({"rects": [[1, 1, 5, 5]]}),
        content_type="application/json",
    )
    assert resp.status_code == 403


def test_reader_never_receives_original_image(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    upload(client, publish=True)
    render_once(worker)
    # Only the masked public URL exists; the stored file is not directly
    # reachable through any reader route.
    assert client.get("/pages/1/1.png").status_code == 200
    assert client.get("/pages/1/0.png").status_code == 404
    assert client.get("/pages/1/999.png").status_code == 404
    assert client.get("/data/images/pages/000001.png").status_code == 404
    page = db.get_page_by_no(1)
    on_disk = store.read(page["image_path"])
    public = client.get("/pages/1/1.png").data
    assert on_disk == public


def test_supplementary_redaction_render_failure_then_retry(client, app_and_worker):
    """The scenario the brief asks to exercise explicitly."""
    _, db, store, worker = app_and_worker
    login(client)
    upload(client)
    db.prepare_publish(1)
    render_once(worker)
    assert db.get_page_by_no(1)["status"] == "published"
    old_image = client.get("/pages/1/1.png").data
    assert client.get("/pages/1/1.png").status_code == 200

    original = worker.renderer

    def broken(image, redactions):
        raise RuntimeError("disk full")

    # Accept a supplementary redaction, then fail its render.
    assert add_redactions(client, 1, [[100, 100, 150, 118]]).status_code == 200
    worker.renderer = broken
    render_once(worker)

    page = db.get_page_by_no(1)
    assert page["status"] == "failed"
    assert "disk full" in page["render_error"]
    # Page stays off the shelf; old link is dead; search excludes it.
    assert client.get("/pages/1").status_code == 404
    assert client.get("/pages/1/1.png").status_code == 404
    assert search_hits(client, "Alpha") == set()
    # Nothing was written: the stored bytes are still edition 1.
    assert store.read(page["image_path"]) == old_image

    # Retry with a healthy renderer.
    worker.renderer = original
    resp = client.post(
        "/admin/pages/1/retry", headers={"X-CSRF-Token": csrf(client)}
    )
    assert resp.status_code == 302
    assert render_once(worker) == 1

    page = db.get_page_by_no(1)
    assert page["status"] == "published"
    assert page["published_render_version"] == 2
    resp = client.get("/pages/1/2.png")
    assert resp.status_code == 200
    with Image.open(io.BytesIO(resp.data)) as im:
        assert im.getpixel((120, 110)) == (0, 0, 0)
    # Old URL stays dead after the new edition is published.
    assert client.get("/pages/1/1.png").status_code == 404
    assert search_hits(client, "Alpha") == {"1"}


def test_failed_render_does_not_block_other_pages_after_restart(
    client, app_and_worker
):
    app, db, store, worker = app_and_worker
    login(client)
    upload(client, page_no=1)
    upload(client, page_no=2)

    original = worker.renderer
    calls = {"n": 0}

    def flaky(image, redactions):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return original(image, redactions)

    db.prepare_publish(1)
    db.prepare_publish(2)
    worker.renderer = flaky
    render_once(worker)
    assert db.get_page_by_no(1)["status"] == "failed"
    assert db.get_page_by_no(2)["status"] == "published"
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
    ext = app2.extensions["archive"]
    try:
        # Page 1 remains failed (worker isn't retrying failed jobs on its own);
        # page 2 remains readable.  Explicit retry works.
        assert ext["db"].get_page_by_no(1)["status"] == "failed"
        ext["db"].retry_job(1)
        ext["worker"].tick()
        assert ext["db"].get_page_by_no(1)["status"] == "published"
        with app2.test_client() as c2:
            assert c2.get("/pages/1").status_code == 200
            assert c2.get("/pages/2").status_code == 200
    finally:
        ext["db"].close()


def test_upload_to_published_page_is_refused(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    upload(client)
    db.prepare_publish(1)
    render_once(worker)
    before = db.get_page_by_no(1)
    resp = upload(client, words=[{"text": "New", "box": [1, 1, 50, 50]}])
    assert resp.status_code == 409
    after = db.get_page_by_no(1)
    assert after["image_sha256"] == before["image_sha256"]
    assert after["status"] == "published"


def test_publish_requires_words(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    # A JSON with no words is rejected at upload; simulate a page that lost
    # its words by inserting directly and confirm publish refuses.
    upload(client)
    db._conn.execute("DELETE FROM words WHERE page_id = 1")
    assert db.prepare_publish(1) is None
    assert db.get_page_by_no(1)["status"] == "draft"


def test_search_is_literal_not_sql_like(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    upload(
        client,
        words=[
            {"text": "100%", "box": [10, 10, 60, 40]},
            {"text": "a_b", "box": [70, 10, 120, 40]},
        ],
    )
    db.prepare_publish(1)
    render_once(worker)
    assert search_hits(client, "100%") == {"1"}
    assert search_hits(client, "a_b") == {"1"}
    assert search_hits(client, "%") == {"1"}


def test_reupload_after_failed_render_keeps_versions_monotonic(
    client, app_and_worker
):
    import os

    _, db, store, worker = app_and_worker
    login(client)
    upload(client)
    db.prepare_publish(1)
    render_once(worker)
    old_version = db.get_page_by_no(1)["published_render_version"]

    # Simulate a lost image and the startup guard that takes the page off.
    os.unlink(store.path(db.get_page_by_no(1)["image_path"]))
    db.mark_unavailable(1, "lost image")

    # Without the explicit flag a published-then-failed page is protected.
    assert upload(client, words=[{"text": "X", "box": [1, 1, 9, 9]}]).status_code == 409
    # With the flag the librarian may restore content.
    resp = upload(
        client,
        words=[{"text": "Replacement", "box": [10, 10, 60, 40]}],
        replace_failed_flag=True,
    )
    assert resp.status_code == 302
    db.prepare_publish(1)
    render_once(worker)
    page = db.get_page_by_no(1)
    assert page["status"] == "published"
    assert page["published_render_version"] > old_version
    assert client.get(f"/pages/1/{old_version}.png").status_code == 404
    assert search_hits(client, "Replacement") == {"1"}


def test_image_route_rechecks_version_after_read(client, app_and_worker):
    """A redaction accepted during the file read must suppress the image."""
    _, db, store, worker = app_and_worker
    login(client)
    upload(client)
    db.prepare_publish(1)
    render_once(worker)
    assert client.get("/pages/1/1.png").status_code == 200

    original_read = store.read
    flipped = {"done": False}

    def read_then_redact(path):
        data = original_read(path)
        if not flipped["done"]:
            flipped["done"] = True
            # Another request accepts a supplementary redaction mid-read.
            db.add_redactions(1, [{"x0": 1, "y0": 1, "x1": 5, "y1": 5}])
        return data

    store.read = read_then_redact
    try:
        assert client.get("/pages/1/1.png").status_code == 404
    finally:
        store.read = original_read


def test_worker_does_not_spin_on_a_page_taken_offline(client, app_and_worker):
    _, db, store, worker = app_and_worker
    login(client)
    upload(client)
    db.prepare_publish(1)
    # Someone takes the page offline while its job is in flight.
    db.mark_unavailable(1, "manual hold")
    assert render_once(worker) == 1
    job = db.get_job(1)
    assert job["state"] == "failed"
    assert db.get_page_by_no(1)["status"] == "failed"
    # A second tick does not pick it up again.
    assert render_once(worker) == 0

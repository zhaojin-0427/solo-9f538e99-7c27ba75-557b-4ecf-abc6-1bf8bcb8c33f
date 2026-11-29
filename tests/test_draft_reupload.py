"""Draft re-upload, interrupted saves and stale review pages.

Covers the brief's core scenarios:

* re-uploading an unpublished draft, then restarting, must review and publish
  the *new* manuscript;
* a re-upload interrupted before the save commits must leave the original
  image, words and redactions reviewable and publishable;
* opening from a review page whose manuscript has been replaced (even when
  only the word boxes changed) must refuse and ask for a fresh review;
* the first edition and the reader page must use the reviewed manuscript;
* old data volumes keep working; restart only resumes unfinished work.
"""

import io
import json
import os
import sqlite3

import pytest
from PIL import Image

from app import create_app
from app.db import SCHEMA
from app.imaging import rel_path_for_page
from tests.conftest import png_bytes, simple_words, words_payload
from tests.helpers import csrf, login, render_once, search_hits, upload


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def reopen(app, **overrides):
    config = {
        "DATA_DIR": app.config["DATA_DIR"],
        "ADMIN_PASSWORD": "secret",
        "SECRET_KEY": "test-secret",
        "START_WORKER": False,
        "TESTING": True,
    }
    config.update(overrides)
    return create_app(config)


def publish(client, page_no, revision=None):
    body = {} if revision is None else {"revision": revision}
    return client.post(
        f"/admin/pages/{page_no}/publish",
        data=json.dumps(body),
        content_type="application/json",
        headers={"X-CSRF-Token": csrf(client)},
    )


def revision_of(db, page_no=1):
    return db.get_page_by_no(page_no)["draft_revision"]


def image_files(store, page_no):
    page_dir = os.path.join(store.images, "pages")
    return sorted(
        f for f in os.listdir(page_dir)
        if f.startswith("%06d." % page_no) or f == "%06d.png" % page_no
    )


def pixel(data, x, y):
    with Image.open(io.BytesIO(data)) as im:
        return im.convert("RGB").getpixel((x, y))


def new_words(text):
    return [{"text": text, "box": [10, 10, 90, 40]}]


# ---------------------------------------------------------------------------
# successful draft re-upload
# ---------------------------------------------------------------------------

def test_draft_reupload_and_restart_use_new_manuscript(client, app_and_worker):
    app, db, store, worker = app_and_worker
    login(client)
    upload(client, image=png_bytes(color=(255, 0, 0)), words=simple_words())
    first = db.get_page_by_no(1)
    assert client.get("/admin/pages/1").status_code == 200

    # Re-upload the unpublished draft with a different image and words.
    resp = upload(client, image=png_bytes(color=(0, 128, 255)), words=new_words("第二稿"))
    assert resp.status_code == 302
    page = db.get_page_by_no(1)
    assert page["status"] == "draft"
    assert page["draft_revision"] == first["draft_revision"] + 1
    assert [w["text"] for w in db.get_words(1)] == ["第二稿"]
    # Only the new image remains.
    assert len(image_files(store, 1)) == 1

    db.close()
    app2 = reopen(app)
    ext = app2.extensions["archive"]
    try:
        db2, store2, worker2 = ext["db"], ext["store"], ext["worker"]
        page = db2.get_page_by_no(1)
        assert page["status"] == "draft"
        assert [w["text"] for w in db2.get_words(1)] == ["第二稿"]
        assert pixel(store2.read(page["image_path"]), 0, 0) == (0, 128, 255)

        with app2.test_client() as c2:
            c2.post("/admin/login", data={"password": "secret"})
            assert publish(c2, 1, page["draft_revision"]).status_code == 200
        render_once(worker2)
        page = db2.get_page_by_no(1)
        assert page["status"] == "published"
        with app2.test_client() as c2:
            body = c2.get("/pages/1").data
            assert "第二稿".encode() in body
            assert b"Alpha" not in body
            assert search_hits(c2, "Alpha") == set()
            assert search_hits(c2, "第二稿") == {"1"}
            img = c2.get(f"/pages/1/{page['published_render_version']}.png").data
            assert pixel(img, 0, 0) == (0, 128, 255)
    finally:
        ext["db"].close()


def test_successful_reupload_leaves_exactly_one_image(client, app_and_worker):
    app, db, store, worker = app_and_worker
    login(client)
    upload(client, image=png_bytes(color=(255, 0, 0)))
    upload(client, image=png_bytes(color=(0, 255, 0)))
    assert len(image_files(store, 1)) == 1
    assert os.listdir(store.tmp) == []
    # Publishing still yields one file, not the upload plus an edition.
    publish(client, 1, revision_of(db))
    render_once(worker)
    assert db.get_page_by_no(1)["status"] == "published"
    assert len(image_files(store, 1)) == 1
    assert os.listdir(store.tmp) == []


# ---------------------------------------------------------------------------
# interrupted re-upload before the save commits
# ---------------------------------------------------------------------------

def _leave_orphan_upload(app, db, store, page_no=1):
    """Model a process killed after writing the new image, before COMMIT.

    This is exactly the on-disk trace: the new bytes sit at their fresh
    copy-on-write name while every database row still describes the old
    manuscript.
    """
    page = db.get_page_by_no(page_no)
    before = {
        "image_path": page["image_path"],
        "image_sha256": page["image_sha256"],
        "words": [dict(w) for w in db.get_words(page["id"], include_removed=True)],
        "redactions": [dict(r) for r in db.get_redactions(page["id"])],
    }
    from app.imaging import versioned_rel_path_for_page

    new_bytes = png_bytes(color=(0, 255, 0))
    new_sha = __import__("hashlib").sha256(new_bytes).hexdigest()
    rel = versioned_rel_path_for_page(page_no, new_sha)
    store.store_upload(rel, new_bytes)
    db.close()
    return before, rel


def test_interrupted_reupload_restores_original_for_review_and_publish(
    client, app_and_worker
):
    app, db, store, worker = app_and_worker
    login(client)
    upload(client, image=png_bytes(color=(255, 0, 0)), words=simple_words())
    # Give the draft a redaction too: it must survive the interruption.
    from tests.helpers import add_redactions
    add_redactions(client, 1, [[100, 100, 150, 118]])

    before, orphan = _leave_orphan_upload(app, db, store)
    assert os.path.exists(store.path(orphan))

    app2 = reopen(app, START_WORKER=False)
    ext = app2.extensions["archive"]
    try:
        db2, store2, worker2 = ext["db"], ext["store"], ext["worker"]
        page = db2.get_page_by_no(1)
        # The unreferenced upload was removed; the original is authoritative.
        assert not store2.exists(orphan)
        assert page["image_path"] == before["image_path"]
        assert page["image_sha256"] == before["image_sha256"]
        assert [dict(w) for w in db2.get_words(1, include_removed=True)] == before["words"]
        assert [dict(r) for r in db2.get_redactions(1)] == before["redactions"]

        with app2.test_client() as c2:
            c2.post("/admin/login", data={"password": "secret"})
            # Review shows the original image and words.
            assert c2.get("/admin/pages/1").status_code == 200
            assert "Alpha".encode() in c2.get("/admin/pages/1").data
            assert pixel(c2.get("/admin/pages/1/image.png").data, 0, 0) == (255, 0, 0)
            # First opening uses the original manuscript, not the orphan.
            assert publish(c2, 1, page["draft_revision"]).status_code == 200
        render_once(worker2)
        page = db2.get_page_by_no(1)
        assert page["status"] == "published"
        with app2.test_client() as c2:
            assert search_hits(c2, "Alpha") == {"1"}
            img = c2.get(f"/pages/1/{page['published_render_version']}.png").data
            assert pixel(img, 0, 0) == (255, 0, 0)
            assert pixel(img, 10, 10) != (0, 255, 0)
            # The redaction recorded before the interruption still applies.
            assert pixel(img, 120, 110) == (0, 0, 0)
            assert db2.get_redactions(1)
    finally:
        ext["db"].close()


def test_failed_image_write_rolls_back_words_and_leaves_one_orphan_at_most(
    client, app_and_worker
):
    app, db, store, worker = app_and_worker
    login(client)
    upload(client, image=png_bytes(color=(255, 0, 0)), words=simple_words())
    before = db.get_page_by_no(1)

    real_promote = store.promote

    def promote_then_die(staged, rel_path):
        real_promote(staged, rel_path)  # bytes land on disk ...
        raise OSError("power loss before commit")  # ... but the save never commits

    store.promote = promote_then_die
    try:
        with pytest.raises(OSError):
            upload(client, image=png_bytes(color=(0, 255, 0)), words=new_words("未提交"))
    finally:
        store.promote = real_promote

    page = db.get_page_by_no(1)
    # Database still describes the original manuscript.
    assert page["image_path"] == before["image_path"]
    assert page["image_sha256"] == before["image_sha256"]
    assert [w["text"] for w in db.get_words(1)] == ["Alpha", "Beta", "Gamma", "Delta"]
    # At most one extra image existed while the write was in flight.
    assert len(image_files(store, 1)) == 2
    db.collect_unreferenced_images(store)
    assert len(image_files(store, 1)) == 1


def test_interrupted_save_after_promote_rolls_back_on_restart(
    client, app_and_worker
):
    """A hard stop (not just an OSError) right after the image lands.

    ``SystemExit`` can stand in for the process dying: the transaction never
    reaches COMMIT, so SQLite discards it when the connection closes.  The
    promoted file is then an orphan and startup removes it.
    """
    app, db, store, worker = app_and_worker
    login(client)
    upload(client, image=png_bytes(color=(255, 0, 0)), words=simple_words())
    before = db.get_page_by_no(1)
    before_words = [dict(w) for w in db.get_words(1)]

    real_promote = store.promote

    def promote_then_die(staged, rel_path):
        real_promote(staged, rel_path)
        raise SystemExit("process killed before COMMIT")

    store.promote = promote_then_die
    try:
        with pytest.raises(SystemExit):
            upload(
                client,
                image=png_bytes(color=(0, 255, 0)),
                words=new_words("未提交"),
            )
    finally:
        store.promote = real_promote

    db.close()
    app2 = reopen(app)
    ext = app2.extensions["archive"]
    try:
        db2, store2, worker2 = ext["db"], ext["store"], ext["worker"]
        page = db2.get_page_by_no(1)
        assert page["image_path"] == before["image_path"]
        assert page["image_sha256"] == before["image_sha256"]
        assert [dict(w) for w in db2.get_words(1)] == before_words
        assert len(image_files(store2, 1)) == 1
        with app2.test_client() as c2:
            c2.post("/admin/login", data={"password": "secret"})
            assert pixel(c2.get("/admin/pages/1/image.png").data, 0, 0) == (255, 0, 0)
            assert publish(c2, 1, page["draft_revision"]).status_code == 200
        render_once(worker2)
        assert db2.get_page_by_no(1)["status"] == "published"
        with app2.test_client() as c2:
            assert search_hits(c2, "Alpha") == {"1"}
    finally:
        ext["db"].close()


def test_orphan_upload_is_never_paired_with_old_words_on_reader_page(
    client, app_and_worker
):
    """The original bug: publishing adopted new bytes with the old word set."""
    app, db, store, worker = app_and_worker
    login(client)
    upload(client, image=png_bytes(color=(255, 0, 0)), words=simple_words())
    before, orphan = _leave_orphan_upload(app, db, store)

    app2 = reopen(app)
    ext = app2.extensions["archive"]
    try:
        db2, worker2 = ext["db"], ext["worker"]
        with app2.test_client() as c2:
            c2.post("/admin/login", data={"password": "secret"})
            page = db2.get_page_by_no(1)
            assert page["status"] == "draft"
            assert publish(c2, 1, page["draft_revision"]).status_code == 200
            render_once(worker2)
            page = db2.get_page_by_no(1)
            assert page["status"] == "published"
            img = c2.get(f"/pages/1/{page['published_render_version']}.png").data
            # Old manuscript image and old words go together.
            assert pixel(img, 0, 0) == (255, 0, 0)
            assert search_hits(c2, "Alpha") == {"1"}
            assert not store.exists(orphan)
    finally:
        ext["db"].close()


# ---------------------------------------------------------------------------
# stale review page
# ---------------------------------------------------------------------------

def test_stale_review_cannot_publish_after_words_only_reupload(client, app_and_worker):
    app, db, store, worker = app_and_worker
    login(client)
    image = png_bytes(color=(255, 0, 0))
    upload(client, image=image, words=simple_words())
    stale_revision = revision_of(db)
    reviewed_image_path = db.get_page_by_no(1)["image_path"]

    # Same image bytes, different word boxes: only the words changed.
    upload(client, image=image, words=new_words("改过词框"))
    page = db.get_page_by_no(1)
    assert page["draft_revision"] != stale_revision
    assert page["image_sha256"] == __import__("hashlib").sha256(image).hexdigest()
    assert page["image_path"] == reviewed_image_path  # same content-addressed name

    resp = publish(client, 1, stale_revision)
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "stale_review"
    assert "重新校阅" in body["error"]
    # No render was arranged and nothing was published.
    assert db.get_page_by_no(1)["status"] == "draft"
    assert db.get_job(1) is None
    assert render_once(worker) == 0
    assert client.get("/pages/1").status_code == 404

    # After re-review the fresh revision publishes normally.
    assert publish(client, 1, revision_of(db)).status_code == 200
    assert render_once(worker) == 1
    assert db.get_page_by_no(1)["status"] == "published"
    assert search_hits(client, "改过词框") == {"1"}
    assert search_hits(client, "Alpha") == set()


def test_review_page_exposes_revision_and_button_sends_it(client, app_and_worker):
    app, db, store, worker = app_and_worker
    login(client)
    upload(client)
    html = client.get("/admin/pages/1").data.decode()
    assert 'data-draft-revision="%d"' % revision_of(db) in html
    # The client script names the reviewed revision when publishing.
    script = client.get("/static/admin_page.js").data.decode()
    assert "revision: Number(reviewRevision)" in script


def test_stale_review_rejected_even_if_newer_draft_already_published(
    client, app_and_worker
):
    app, db, store, worker = app_and_worker
    login(client)
    upload(client, words=simple_words())
    stale_revision = revision_of(db)
    upload(client, words=new_words("新稿"))
    page = db.get_page_by_no(1)
    assert publish(client, 1, page["draft_revision"]).status_code == 200
    render_once(worker)
    # The stale tab now clicks "open": it must say re-review, not "已开放".
    resp = publish(client, 1, stale_revision)
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "stale_review"
    assert search_hits(client, "新稿") == {"1"}


# ---------------------------------------------------------------------------
# restart scope, migration, storage
# ---------------------------------------------------------------------------

def test_restart_serves_published_pages_without_waiting_for_recovery(
    client, app_and_worker
):
    app, db, store, worker = app_and_worker
    login(client)
    upload(client, page_no=1, publish=True)
    render_once(worker)
    assert db.get_page_by_no(1)["status"] == "published"
    # A second page is mid-render when the process dies.
    upload(client, page_no=2)
    db.prepare_publish(2)
    db._conn.execute(
        "UPDATE render_jobs SET state = 'running' WHERE page_id = 2"
    )
    # And page 1 has an interrupted re-upload artifact on disk.
    _leave_orphan_upload(app, db, store, page_no=1)

    app2 = reopen(app, START_WORKER=False)
    ext = app2.extensions["archive"]
    try:
        db2, worker2 = ext["db"], ext["worker"]
        with app2.test_client() as c2:
            # Reader access and search work immediately, before any recovery
            # render is attempted.
            assert c2.get("/pages/1").status_code == 200
            assert c2.get("/pages/1/1.png").status_code == 200
            assert search_hits(c2, "Alpha") == {"1"}
            # The interrupted publication is the only work left to resume.
            assert [j["page_no"] for j in db2.pending_render_jobs()] == [2]
            render_once(worker2)
            assert db2.get_page_by_no(2)["status"] == "published"
            assert c2.get("/pages/2/1.png").status_code == 200
    finally:
        ext["db"].close()


def _write_legacy_volume(data_dir):
    """A data directory in the shape the previous release wrote."""
    os.makedirs(os.path.join(data_dir, "images", "pages"), exist_ok=True)
    os.makedirs(os.path.join(data_dir, "tmp"), exist_ok=True)
    image = png_bytes(color=(10, 200, 30))
    with open(os.path.join(data_dir, "images", "pages", "000001.png"), "wb") as fh:
        fh.write(image)
    sha = __import__("hashlib").sha256(image).hexdigest()
    legacy_schema = SCHEMA.replace(
        "\n    draft_revision  INTEGER NOT NULL DEFAULT 0,", ""
    )
    conn = sqlite3.connect(os.path.join(data_dir, "archive.db"))
    conn.executescript(legacy_schema)
    conn.execute(
        """INSERT INTO pages
               (page_no, image_path, image_sha256, width, height, status,
                render_version, published_render_version)
           VALUES (1, 'pages/000001.png', ?, 200, 120, 'published', 1, 1)""",
        (sha,),
    )
    conn.execute(
        "INSERT INTO words (page_id, seq, text, x0, y0, x1, y1) "
        "VALUES (1, 1, 'Legacy', 10, 10, 60, 40)"
    )
    conn.commit()
    conn.close()


def test_legacy_data_volume_works_and_migrates(tmp_path):
    data_dir = str(tmp_path / "data")
    _write_legacy_volume(data_dir)
    app = create_app(
        {
            "DATA_DIR": data_dir,
            "ADMIN_PASSWORD": "secret",
            "SECRET_KEY": "test-secret",
            "START_WORKER": False,
            "TESTING": True,
        }
    )
    ext = app.extensions["archive"]
    try:
        db, store, worker = ext["db"], ext["store"], ext["worker"]
        page = db.get_page_by_no(1)
        assert page["draft_revision"] == 0
        with app.test_client() as c:
            assert c.get("/pages/1").status_code == 200
            assert c.get("/pages/1/1.png").status_code == 200
            assert search_hits(c, "Legacy") == {"1"}
            c.post("/admin/login", data={"password": "secret"})
            # A supplementary redaction moves the page to the new naming.
            from tests.helpers import add_redactions
            assert add_redactions(c, 1, [[100, 100, 150, 118]]).status_code == 200
        render_once(worker)
        page = db.get_page_by_no(1)
        assert page["status"] == "published"
        assert page["image_path"] != rel_path_for_page(1)
        assert not store.exists(rel_path_for_page(1))
        assert len(image_files(store, 1)) == 1
        with app.test_client() as c:
            assert c.get("/pages/1/2.png").status_code == 200
    finally:
        ext["db"].close()


def test_legacy_volume_draft_can_be_reuploaded_and_published(tmp_path):
    data_dir = str(tmp_path / "data")
    _write_legacy_volume(data_dir)
    conn = sqlite3.connect(os.path.join(data_dir, "archive.db"))
    conn.execute("UPDATE pages SET status = 'draft', published_render_version = NULL")
    conn.commit()
    conn.close()
    app = create_app(
        {
            "DATA_DIR": data_dir,
            "ADMIN_PASSWORD": "secret",
            "SECRET_KEY": "test-secret",
            "START_WORKER": False,
            "TESTING": True,
        }
    )
    ext = app.extensions["archive"]
    try:
        db, store, worker = ext["db"], ext["store"], ext["worker"]
        with app.test_client() as c:
            c.post("/admin/login", data={"password": "secret"})
            assert upload(c, image=png_bytes(color=(1, 2, 3)), words=new_words("新稿")).status_code == 302
            page = db.get_page_by_no(1)
            assert page["image_path"] != rel_path_for_page(1)
            assert not store.exists(rel_path_for_page(1))
            assert len(image_files(store, 1)) == 1
            assert publish(c, 1, page["draft_revision"]).status_code == 200
        render_once(worker)
        assert db.get_page_by_no(1)["status"] == "published"
        with app.test_client() as c:
            assert search_hits(c, "新稿") == {"1"}
            assert search_hits(c, "Legacy") == set()
    finally:
        ext["db"].close()

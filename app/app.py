"""Flask reading room for scanned correspondence.

Two audiences:

* readers -- browse published pages, search visible words, jump from a word
  to its position on the page.  They only ever receive the masked image.
* librarians -- authenticate with a shared password, upload one page at a time
  (RGB PNG + words/boxes JSON), draw redactions, publish, and retry failed
  renders.

The public surface is deliberately small: ``/``, ``/search``,
``/pages/<no>`` and ``/pages/<no>/<version>.png``.  Every reader route filters
on ``pages.status = 'published'`` and the versioned image URL dies as soon as
a supplementary redaction is accepted.
"""

from __future__ import annotations

import hmac
import json
import math
import os
import re
import secrets
from datetime import timedelta
from functools import wraps
from typing import Any, Callable, Optional

from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from .db import Database, PageConflictError
from .imaging import (
    ImageStore,
    ImageValidationError,
    MAX_SIDE,
    render_masked,
    validate_png_bytes,
    versioned_rel_path_for_page,
)
from .worker import RenderWorker

MAX_WORDS_PER_PAGE = 20000
MAX_WORD_LENGTH = 500
MAX_REDACTION_RECTS = 5000
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_UPLOAD_BYTES = 64 * 1024 * 1024


def _bool(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _load_or_create_secret(data_dir: str) -> str:
    env = os.environ.get("SECRET_KEY")
    if env:
        return env
    path = os.path.join(data_dir, ".secret_key")
    try:
        with open(path, "rb") as fh:
            existing = fh.read()
            if len(existing) >= 32:
                return existing.decode("utf-8")
    except OSError:
        pass
    key = secrets.token_urlsafe(48)
    os.makedirs(data_dir, exist_ok=True)
    # O_EXCL avoids two racing gunicorn workers clobbering each other's key.
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        with open(path, "rb") as fh:
            existing = fh.read().decode("utf-8")
        if len(existing) >= 32:
            return existing
        raise
    with os.fdopen(fd, "w") as fh:
        fh.write(key)
    return key


class InputError(ValueError):
    pass


# ---------------------------------------------------------------------------
# words JSON parsing
# ---------------------------------------------------------------------------

def parse_words_payload(
    payload: Any, width: int, height: int
) -> tuple[list[dict], Optional[int]]:
    """Normalise the librarian's words JSON into rows with 1-based ``seq``.

    Accepted shapes::

        {"words": [{"text": "Anna", "box": [10, 20, 60, 48]}, ...]}
        {"words": [{"text": "Anna", "x0": 10, "y0": 20, "x1": 60, "y1": 48}]}
        [{"text": "Anna", "bbox": [10, 20, 60, 48]}, ...]

    Boxes are in pixels of the uploaded image, ``[x0, y0, x1, y1]`` with the
    lower/upper edges exclusive at x1/y1.  Every box must lie inside the
    image and have positive area.
    """
    if isinstance(payload, dict):
        if "words" not in payload:
            raise InputError('words JSON must contain a "words" array')
        words = payload["words"]
        declared_page = payload.get("page_no")
        if declared_page is not None:
            try:
                declared_page = int(declared_page)
            except (TypeError, ValueError):
                raise InputError("page_no in words JSON must be an integer")
    elif isinstance(payload, list):
        words = payload
        declared_page = None
    else:
        raise InputError("words JSON must be an object or array")

    if not isinstance(words, list) or not words:
        raise InputError("words array must not be empty")
    if len(words) > MAX_WORDS_PER_PAGE:
        raise InputError("too many words (max %d)" % MAX_WORDS_PER_PAGE)

    normalised: list[dict] = []
    for index, item in enumerate(words):
        if not isinstance(item, dict):
            raise InputError("word #%d is not an object" % (index + 1))
        text = item.get("text", item.get("word"))
        if not isinstance(text, str) or not text.strip():
            raise InputError("word #%d has no text" % (index + 1))
        text = text.strip()
        if len(text) > MAX_WORD_LENGTH:
            raise InputError("word #%d is too long" % (index + 1))

        box = item.get("box", item.get("bbox"))
        if box is None:
            if all(k in item for k in ("x0", "y0", "x1", "y1")):
                box = [item["x0"], item["y0"], item["x1"], item["y1"]]
            else:
                raise InputError("word #%d has no box" % (index + 1))
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            raise InputError("word #%d box must be [x0, y0, x1, y1]" % (index + 1))
        try:
            x0, y0, x1, y1 = (float(v) for v in box)
        except (TypeError, ValueError):
            raise InputError("word #%d box has non-numeric values" % (index + 1))
        if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
            raise InputError("word #%d box has non-finite values" % (index + 1))
        if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
            raise InputError(
                "word #%d box is outside the %dx%d image or empty: %s"
                % (index + 1, width, height, [x0, y0, x1, y1])
            )
        normalised.append(
            {
                "seq": index + 1,
                "text": text,
                "x0": x0,
                "y0": y0,
                "x1": x1,
                "y1": y1,
            }
        )
    return normalised, declared_page


def parse_rects_payload(payload: Any, width: int, height: int) -> list[dict]:
    if isinstance(payload, dict):
        rects = payload.get("rects")
    else:
        rects = payload
    if not isinstance(rects, list) or not rects:
        raise InputError("redactions must be a non-empty list")
    if len(rects) > MAX_REDACTION_RECTS:
        raise InputError("too many redaction rectangles")
    out = []
    for index, item in enumerate(rects):
        if isinstance(item, dict):
            try:
                vals = [item["x0"], item["y0"], item["x1"], item["y1"]]
            except KeyError:
                raise InputError("redaction #%d needs x0,y0,x1,y1" % (index + 1))
        elif isinstance(item, (list, tuple)) and len(item) == 4:
            vals = list(item)
        else:
            raise InputError("redaction #%d must be 4 numbers" % (index + 1))
        try:
            x0, y0, x1, y1 = (float(v) for v in vals)
        except (TypeError, ValueError):
            raise InputError("redaction #%d has non-numeric values" % (index + 1))
        if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
            raise InputError("redaction #%d has non-finite values" % (index + 1))
        if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
            raise InputError(
                "redaction #%d is outside the %dx%d image or empty: %s"
                % (index + 1, width, height, [x0, y0, x1, y1])
            )
        out.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1})
    return out


# ---------------------------------------------------------------------------
# app factory
# ---------------------------------------------------------------------------

def create_app(test_config: Optional[dict] = None) -> Flask:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    default_data = os.environ.get(
        "DATA_DIR", os.path.join(os.path.dirname(base_dir), "data")
    )
    app = Flask(__name__)
    app.config.from_mapping(
        DATA_DIR=default_data,
        ADMIN_PASSWORD=os.environ.get("ADMIN_PASSWORD", "librarian"),
        SECRET_KEY=None,
        START_WORKER=True,
        RENDERER=render_masked,
        POLL_INTERVAL=0.5,
        MAX_CONTENT_LENGTH=96 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=_bool(os.environ.get("SESSION_COOKIE_SECURE", "0")),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    )
    if test_config:
        app.config.update(test_config)

    data_dir = os.path.abspath(app.config["DATA_DIR"])
    os.makedirs(data_dir, exist_ok=True)
    if not app.config.get("SECRET_KEY"):
        app.config["SECRET_KEY"] = _load_or_create_secret(data_dir)
    if not app.config.get("ADMIN_PASSWORD"):
        raise RuntimeError("ADMIN_PASSWORD must be configured")

    db = Database(os.path.join(data_dir, "archive.db"))
    store = ImageStore(data_dir)
    worker = RenderWorker(
        db,
        store,
        renderer=app.config["RENDERER"],
        poll_interval=float(app.config["POLL_INTERVAL"]),
    )

    app.extensions["archive"] = {"db": db, "store": store, "worker": worker}

    # Recover after a crash/restart.  Only unfinished work is repaired here:
    # scratch files and unreferenced images (a re-upload that never committed)
    # are removed, and interrupted renders go back on the queue.  Published
    # pages are not reprocessed, so reading and search work at once.  Image
    # promotion happens under the database lock, so this garbage collection
    # cannot race a live upload's commit; scratch-file cleanup can only spoil
    # an upload that was mid-flight in another process (that request fails
    # cleanly and leaves the old manuscript intact).
    store.cleanup_tmp()
    db.collect_unreferenced_images(store)
    db.reset_running_jobs()
    _mark_missing_public_images(db, store)

    # -- helpers ------------------------------------------------------
    def current_csrf() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    app.jinja_env.globals["csrf_token"] = current_csrf

    def _word_gap(text: str) -> str:
        """Insert a space after Latin words so running text stays legible."""
        if text and all(ord(ch) < 0x2E80 for ch in text):
            return " "
        return ""

    app.jinja_env.filters["word_gap"] = _word_gap

    def wants_json() -> bool:
        return (
            request.path.startswith("/admin/api/")
            or request.is_json
            or "application/json" in (request.headers.get("Accept") or "")
        )

    def login_required(view: Callable):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("admin"):
                if wants_json():
                    return jsonify({"error": "login required"}), 401
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)

        return wrapped

    def csrf_protected(view: Callable):
        @wraps(view)
        def wrapped(*args, **kwargs):
            sent = (
                request.headers.get("X-CSRF-Token")
                or request.form.get("csrf_token")
                or ""
            )
            expected = session.get("csrf_token", "")
            if not expected or not hmac.compare_digest(sent, expected):
                if wants_json():
                    return jsonify({"error": "invalid CSRF token"}), 403
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    def get_page_or_404(page_no: int) -> dict:
        page = db.get_page_by_no(page_no)
        if page is None:
            abort(404)
        return page

    # -- reader -------------------------------------------------------
    def _available(pages: list[dict]) -> list[dict]:
        """Only pages whose masked image is actually on disk.

        The database status is the primary gate; this guards against a file
        having vanished while the process kept running (e.g. volume trouble).
        """
        return [p for p in pages if store.exists(p["image_path"])]

    @app.get("/")
    def index():
        pages = _available(db.list_published_pages())
        return render_template("index.html", pages=pages, query="", results=None)

    @app.get("/search")
    def search():
        query = (request.args.get("q") or "").strip()
        results = db.search(query) if query else None
        if results is not None:
            results = [row for row in results if store.exists(row["image_path"])]
        pages = _available(db.list_published_pages())
        return render_template(
            "index.html", pages=pages, query=query, results=results
        )

    @app.get("/pages/<int:page_no>")
    def read_page(page_no: int):
        page = get_page_or_404(page_no)
        if page["status"] != "published" or not store.exists(page["image_path"]):
            # A page is readable only when both its masked image and text are
            # ready.  Failed/rendering pages simply stay off the shelf.
            abort(404)
        words = db.get_words(page["id"], include_removed=False)
        highlight = None
        seq = request.args.get("seq", type=int)
        if seq is not None:
            for word in words:
                if word["seq"] == seq:
                    highlight = word
                    break
        return render_template(
            "page.html",
            page=page,
            words=words,
            highlight=highlight,
            image_version=page["published_render_version"],
        )

    @app.get("/pages/<int:page_no>/<int:version>.png")
    def page_image(page_no: int, version: int):
        result = db.read_public_image(page_no, version, store)
        if result is None:
            abort(404)
        resp = Response(result["data"], mimetype="image/png")
        # Never let a browser or proxy keep serving an image after a
        # supplementary redaction invalidates this URL.
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        return resp

    # -- authentication ----------------------------------------------
    @app.route("/admin/login", methods=["GET", "POST"])
    def login():
        error = None
        if request.method == "POST":
            supplied = request.form.get("password", "")
            expected = str(app.config["ADMIN_PASSWORD"])
            if hmac.compare_digest(
                supplied.encode("utf-8"), expected.encode("utf-8")
            ):
                session.clear()
                session["admin"] = True
                session.permanent = True
                current_csrf()
                nxt = request.form.get("next") or ""
                if not re.fullmatch(r"/admin(?:/[^/\\]+)*/?", nxt):
                    nxt = url_for("admin_dashboard")
                return redirect(nxt)
            error = "口令不正确"
        return render_template("login.html", error=error), (401 if error else 200)

    @app.post("/admin/logout")
    @login_required
    @csrf_protected
    def logout():
        session.clear()
        return redirect(url_for("index"))

    # -- librarian dashboard -----------------------------------------
    @app.get("/admin")
    @login_required
    def admin_dashboard():
        pages = []
        for page in db.list_pages():
            counts = db.counters(page["id"])
            pages.append({**page, **counts})
        return render_template("admin_dashboard.html", pages=pages, max_side=MAX_SIDE)

    @app.post("/admin/upload")
    @login_required
    @csrf_protected
    def admin_upload():
        try:
            page_no = int(request.form.get("page_no", ""))
        except (TypeError, ValueError):
            return _upload_error("页码必须是整数", 400)
        if page_no < 1:
            return _upload_error("页码必须为正整数", 400)

        image_file = request.files.get("image")
        words_file = request.files.get("words")
        if image_file is None:
            return _upload_error("缺少页图 PNG", 400)
        if words_file is None:
            return _upload_error("缺少词框 JSON", 400)

        raw = image_file.read()
        if len(raw) > MAX_UPLOAD_BYTES:
            return _upload_error("页图过大", 413)

        try:
            width, height, sha = validate_png_bytes(raw)
        except ImageValidationError as exc:
            return _upload_error("页图无效：%s" % exc, 400)

        words_raw = words_file.read(MAX_JSON_BYTES + 1)
        if len(words_raw) > MAX_JSON_BYTES:
            return _upload_error("词框 JSON 过大", 413)
        try:
            payload = json.loads(words_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _upload_error("词框 JSON 无法解析：%s" % exc, 400)
        try:
            words, declared_page = parse_words_payload(payload, width, height)
        except InputError as exc:
            return _upload_error("词框 JSON 无效：%s" % exc, 400)
        if declared_page is not None and declared_page != page_no:
            return _upload_error(
                "词框 JSON 中的 page_no 与表单页码不一致", 400
            )

        # Copy-on-write: the new manuscript goes to a fresh file name.  The
        # old file, its words and redactions stay authoritative until the
        # transaction commits, so an interrupted re-upload is fully undone by
        # startup garbage collection (and nothing can pair new bytes with the
        # old words).
        rel_path = versioned_rel_path_for_page(page_no, sha)
        staged = store.stage(raw)
        replace_failed = _bool(request.form.get("replace_failed"))
        try:
            page = db.upsert_draft(
                page_no=page_no,
                image_path=rel_path,
                image_sha256=sha,
                width=width,
                height=height,
                words=words,
                writer=lambda: store.promote(staged, rel_path),
                replace_failed=replace_failed,
            )
        except PageConflictError as exc:
            return _upload_error(str(exc), 409)
        finally:
            store.discard_staged(staged)
        # The new row is authoritative; any prior image of this page and any
        # upload that failed before committing are now unreferenced.
        db.collect_unreferenced_images(store)
        if _bool(request.form.get("publish")):
            prepared = db.prepare_publish(page["id"])
            if prepared is not None:
                worker.notify()
                flash("第 %d 页已上传，正在出图并开放。" % page_no, "ok")
            else:
                flash("第 %d 页已上传；图和文字未齐，暂未开放。" % page_no, "warn")
        else:
            flash("第 %d 页已保存为草稿，尚未开放。" % page_no, "ok")

        if wants_json():
            page = db.get_page(page["id"])
            return jsonify({"page": _page_json(page)})
        return redirect(url_for("admin_page", page_no=page_no))

    def _upload_error(message: str, status: int):
        if wants_json():
            return jsonify({"error": message}), status
        flash(message, "error")
        return (
            render_template(
                "error.html",
                code=status,
                message=message,
                back_to_admin=True,
            ),
            status,
        )

    @app.get("/admin/pages/<int:page_no>")
    @login_required
    def admin_page(page_no: int):
        page = get_page_or_404(page_no)
        words = db.get_words(page["id"], include_removed=True)
        redactions = db.get_redactions(page["id"])
        counts = db.counters(page["id"])
        return render_template(
            "admin_page.html",
            page={**page, **counts},
            words=[dict(w) for w in words],
            redactions=[dict(r) for r in redactions],
            max_side=MAX_SIDE,
        )

    @app.get("/admin/pages/<int:page_no>/image.png")
    @login_required
    def admin_page_image(page_no: int):
        # The librarian sees the stored (current) image, which is unmasked
        # only for a never-published draft.  Published pages show the masked
        # edition, matching what readers see plus the drawn overlay.
        page = get_page_or_404(page_no)
        try:
            data = store.read(page["image_path"])
        except OSError:
            abort(404)
        resp = Response(data, mimetype="image/png")
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp

    @app.get("/admin/api/pages/<int:page_no>/status")
    @login_required
    def admin_page_status(page_no: int):
        page = get_page_or_404(page_no)
        job = db.get_job(page["id"])
        return jsonify(
            {
                "page": _page_json(page),
                "job": dict(job) if job else None,
                "counts": db.counters(page["id"]),
            }
        )

    @app.post("/admin/pages/<int:page_no>/redactions")
    @login_required
    @csrf_protected
    def admin_add_redactions(page_no: int):
        page = get_page_or_404(page_no)
        payload = request.get_json(silent=True)
        if payload is None:
            return jsonify({"error": "expected JSON body"}), 400
        try:
            rects = parse_rects_payload(payload, page["width"], page["height"])
        except InputError as exc:
            return jsonify({"error": str(exc)}), 400
        try:
            result = db.add_redactions(page["id"], rects)
        except KeyError:
            abort(404)
        page = db.get_page(page["id"])
        if result["needs_render"]:
            worker.notify()
        return jsonify(
            {
                "page": _page_json(page),
                "counts": db.counters(page["id"]),
                "needs_render": result["needs_render"],
            }
        )

    @app.post("/admin/pages/<int:page_no>/publish")
    @login_required
    @csrf_protected
    def admin_publish(page_no: int):
        page = get_page_or_404(page_no)
        payload = request.get_json(silent=True)
        expected_revision = None
        if isinstance(payload, dict) and payload.get("revision") is not None:
            try:
                expected_revision = int(payload["revision"])
            except (TypeError, ValueError):
                return jsonify({"error": "invalid revision"}), 400
        prepared = db.prepare_publish(page["id"], expected_revision=expected_revision)
        if prepared is not None:
            worker.notify()
            flash("已开始出图；成功后开放第 %d 页。" % page_no, "ok")
            if wants_json():
                return jsonify({"page": _page_json(db.get_page(page["id"]))})
            return redirect(url_for("admin_page", page_no=page_no))

        page = db.get_page(page["id"])
        if (
            expected_revision is not None
            and page["draft_revision"] != expected_revision
        ):
            message = "稿件已更换，请重新校阅后再开放。"
            stale = True
        elif not store.exists(page["image_path"]):
            message = "页图尚未备齐，无法开放。"
            stale = False
        elif page["status"] == "published":
            message = "这一页已经开放。"
            stale = False
        elif page["status"] == "rendering":
            message = "这一页正在出图。"
            stale = False
        else:
            message = "页图或文字尚未备齐，无法开放。"
            stale = False
        flash(message, "warn")
        if wants_json():
            body = {"page": _page_json(page)}
            if stale:
                body["error"] = message
                body["code"] = "stale_review"
            return jsonify(body), 409
        return redirect(url_for("admin_page", page_no=page_no))

    @app.post("/admin/pages/<int:page_no>/retry")
    @login_required
    @csrf_protected
    def admin_retry(page_no: int):
        page = get_page_or_404(page_no)
        version = db.retry_job(page["id"])
        if version is None:
            flash("只有出图失败的页可以重试。", "warn")
        else:
            worker.notify()
            flash("已重新排队出图第 %d 页。" % page_no, "ok")
        if wants_json():
            return jsonify({"page": _page_json(db.get_page(page["id"]))})
        return redirect(url_for("admin_page", page_no=page_no))

    # -- response hygiene --------------------------------------------
    @app.after_request
    def security_headers(resp: Response) -> Response:
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        if request.path.startswith("/admin"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    @app.errorhandler(404)
    def not_found(_exc):
        if wants_json():
            return jsonify({"error": "not found"}), 404
        return render_template("error.html", code=404,
                               message="找不到这页，或这一页尚未开放。"), 404

    @app.errorhandler(403)
    def forbidden(_exc):
        if wants_json():
            return jsonify({"error": "forbidden"}), 403
        return render_template(
            "error.html", code=403, message="请求被拒绝（可能缺少或过期的校验令牌）。"
        ), 403

    @app.errorhandler(413)
    def too_large(_exc):
        if wants_json():
            return jsonify({"error": "request too large"}), 413
        return render_template("error.html", code=413,
                               message="上传内容过大。"), 413

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True})

    if app.config["START_WORKER"]:
        worker.start()

    return app


def _page_json(page: dict) -> dict:
    return {
        "id": page.get("id"),
        "page_no": page["page_no"],
        "status": page["status"],
        "width": page["width"],
        "height": page["height"],
        "render_version": page["render_version"],
        "published_render_version": page["published_render_version"],
        "draft_revision": page["draft_revision"],
        "render_error": page["render_error"],
        "image_sha256": page["image_sha256"],
    }


def _mark_missing_public_images(db: Database, store: ImageStore) -> None:
    """Published pages whose stored image vanished must not stay searchable."""
    for page in db.list_published_pages():
        if not store.exists(page["image_path"]):
            db.mark_unavailable(
                page["id"], "stored image is missing on startup"
            )

"""SQLite persistence for the reading room.

Publication state machine
-------------------------
``draft`` --(publish)--> ``rendering`` --(render ok)--> ``published``
                              |                              |
                              |--(render error)--> ``failed``<--(supplementary
                                                          redaction accepted)

A page is readable and searchable *only* in ``published``.  Accepting a
supplementary redaction on a published page moves it to ``rendering`` in the
same transaction that stores the rectangle, so search and the image endpoint
stop serving the old material immediately.

Words are removed wholesale when a redaction touches any part of their
bounding box (a shared edge counts).  The flag is recomputed from the
redaction geometry on every change.

Render jobs live in the database, so a crash/restart can resume them.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    page_no         INTEGER NOT NULL UNIQUE,
    -- Relative path of the page's ONE persistent image.  On first successful
    -- publication it is atomically overwritten by the masked render.
    image_path      TEXT NOT NULL,
    -- sha256 of the image currently stored at image_path.
    image_sha256    TEXT NOT NULL,
    width           INTEGER NOT NULL,
    height          INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'draft'
                    CHECK (status IN ('draft', 'rendering', 'failed', 'published')),
    render_error    TEXT,
    render_version  INTEGER NOT NULL DEFAULT 0,
    published_render_version INTEGER,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS words (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id     INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    text        TEXT NOT NULL,
    x0          REAL NOT NULL,
    y0          REAL NOT NULL,
    x1          REAL NOT NULL,
    y1          REAL NOT NULL,
    removed     INTEGER NOT NULL DEFAULT 0,
    UNIQUE (page_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_words_page ON words(page_id);
CREATE INDEX IF NOT EXISTS idx_words_removed ON words(page_id, removed);

CREATE TABLE IF NOT EXISTS redactions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id     INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    x0          REAL NOT NULL,
    y0          REAL NOT NULL,
    x1          REAL NOT NULL,
    y1          REAL NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_redactions_page ON redactions(page_id);

CREATE TABLE IF NOT EXISTS render_jobs (
    page_id           INTEGER PRIMARY KEY REFERENCES pages(id) ON DELETE CASCADE,
    requested_version INTEGER NOT NULL,
    state             TEXT NOT NULL DEFAULT 'pending'
                      CHECK (state IN ('pending', 'running', 'done', 'failed')),
    error             TEXT,
    updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


class PageConflictError(RuntimeError):
    """Raised when an upload targets a page that is public or mid-render."""


def _dict_factory(cursor: sqlite3.Cursor, row: tuple) -> dict:
    return {col[0]: row[idx] for idx, col in enumerate(cursor.description)}


class Database:
    """Serialised SQLite access.

    The reading-room workload is small; one connection guarded by a re-entrant
    lock keeps transitions simple and race-free.  ``BEGIN IMMEDIATE`` makes
    multi-statement state changes atomic against the render worker and web
    requests.
    """

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None, timeout=30
        )
        self._conn.row_factory = _dict_factory
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)

    # -- plumbing -----------------------------------------------------
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> Optional[dict]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchone()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- pages --------------------------------------------------------
    def upsert_draft(
        self,
        page_no: int,
        image_path: str,
        image_sha256: str,
        width: int,
        height: int,
        words: list[dict],
        writer: Optional[Callable[[], None]] = None,
        replace_failed: bool = False,
    ) -> dict:
        """Create a page or replace an unpublished page's content.

        The public-state guard and the image write happen under the same lock
        as reader requests, so a rejected upload can never clobber the public
        image.  A page that was once public may be re-uploaded only when it is
        ``failed`` and the caller explicitly opts in (recovery from a lost or
        corrupt image); its render version keeps counting upward so old image
        URLs stay dead.

        Any previous words, redactions and queued renders are discarded.
        """
        with self.tx() as conn:
            row = conn.execute(
                "SELECT * FROM pages WHERE page_no = ?", (page_no,)
            ).fetchone()
            if row is not None:
                if row["status"] in ("published", "rendering"):
                    raise PageConflictError(
                        "page %d is public or mid-render; append redactions instead"
                        % page_no
                    )
                if (
                    row["published_render_version"] is not None
                    and not (replace_failed and row["status"] == "failed")
                ):
                    raise PageConflictError(
                        "page %d was published and now needs an explicit "
                        "re-upload" % page_no
                    )
            if row is None:
                cur = conn.execute(
                    """INSERT INTO pages
                           (page_no, image_path, image_sha256, width, height,
                            status)
                       VALUES (?, ?, ?, ?, ?, 'draft')""",
                    (page_no, image_path, image_sha256, width, height),
                )
                page_id = cur.lastrowid
            else:
                page_id = row["id"]
                conn.execute(
                    """UPDATE pages
                          SET image_path = ?, image_sha256 = ?,
                              width = ?, height = ?, status = 'draft',
                              render_error = NULL,
                              published_render_version = NULL,
                              updated_at = datetime('now')
                        WHERE id = ?""",
                    (image_path, image_sha256, width, height, page_id),
                )
                conn.execute("DELETE FROM words WHERE page_id = ?", (page_id,))
                conn.execute(
                    "DELETE FROM redactions WHERE page_id = ?", (page_id,)
                )
                conn.execute(
                    "DELETE FROM render_jobs WHERE page_id = ?", (page_id,)
                )
            conn.executemany(
                """INSERT INTO words (page_id, seq, text, x0, y0, x1, y1)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [
                    (page_id, w["seq"], w["text"], w["x0"], w["y0"],
                     w["x1"], w["y1"])
                    for w in words
                ],
            )
            self._recompute_removed(conn, page_id)
            # Write the image last: if it fails, the transaction rolls back
            # and the page keeps its previous (unpublished or public) state.
            if writer is not None:
                writer()
            return conn.execute(
                "SELECT * FROM pages WHERE id = ?", (page_id,)
            ).fetchone()

    def get_page(self, page_id: int) -> Optional[dict]:
        return self.query_one("SELECT * FROM pages WHERE id = ?", (page_id,))

    def get_page_by_no(self, page_no: int) -> Optional[dict]:
        return self.query_one("SELECT * FROM pages WHERE page_no = ?", (page_no,))

    def list_pages(self) -> list[dict]:
        return self.query("SELECT * FROM pages ORDER BY page_no ASC")

    def list_published_pages(self) -> list[dict]:
        return self.query(
            "SELECT * FROM pages WHERE status = 'published' ORDER BY page_no ASC"
        )

    def get_words(self, page_id: int, include_removed: bool = True) -> list[dict]:
        if include_removed:
            return self.query(
                "SELECT * FROM words WHERE page_id = ? ORDER BY seq", (page_id,)
            )
        return self.query(
            "SELECT * FROM words WHERE page_id = ? AND removed = 0 ORDER BY seq",
            (page_id,),
        )

    def counters(self, page_id: int) -> dict:
        return self.query_one(
            """SELECT
                 (SELECT COUNT(*) FROM words WHERE page_id = ?) AS words,
                 (SELECT COUNT(*) FROM words WHERE page_id = ? AND removed = 1)
                   AS removed_words,
                 (SELECT COUNT(*) FROM redactions WHERE page_id = ?)
                   AS redactions""",
            (page_id, page_id, page_id),
        )

    # -- redactions ---------------------------------------------------
    def add_redactions(self, page_id: int, rects: list[dict]) -> dict:
        """Store rectangles and recompute affected words atomically.

        For a page that has ever been public, the transition to ``rendering``
        happens in this same transaction: search excludes it and image URLs
        stop resolving before the response returns.
        """
        with self.tx() as conn:
            page = conn.execute(
                "SELECT * FROM pages WHERE id = ?", (page_id,)
            ).fetchone()
            if page is None:
                raise KeyError(page_id)
            conn.executemany(
                """INSERT INTO redactions (page_id, x0, y0, x1, y1)
                   VALUES (?, ?, ?, ?, ?)""",
                [(page_id, r["x0"], r["y0"], r["x1"], r["y1"]) for r in rects],
            )
            self._recompute_removed(conn, page_id)
            # A page that is public or currently rendering must be taken off
            # the shelf at once; a render already in flight must be superseded
            # so it cannot publish an image that predates this rectangle.
            # A never-published draft simply carries the rectangle into its
            # first render.  A ``failed`` page stays failed until the librarian
            # explicitly retries, per "a failed page stays unavailable".
            needs_render = page["status"] in ("published", "rendering")
            version = page["render_version"]
            if needs_render:
                version += 1
                conn.execute(
                    """UPDATE pages
                          SET render_version = ?, status = 'rendering',
                              render_error = NULL, updated_at = datetime('now')
                        WHERE id = ?""",
                    (version, page_id),
                )
                self._enqueue(conn, page_id, version)
            result = self._counters(conn, page_id)
            result.update({"needs_render": needs_render, "render_version": version})
            return result

    @staticmethod
    def _counters(conn: sqlite3.Connection, page_id: int) -> dict:
        return conn.execute(
            """SELECT
                 (SELECT COUNT(*) FROM words WHERE page_id = ?) AS words,
                 (SELECT COUNT(*) FROM words WHERE page_id = ? AND removed = 1)
                   AS removed_words,
                 (SELECT COUNT(*) FROM redactions WHERE page_id = ?)
                   AS redactions""",
            (page_id, page_id, page_id),
        ).fetchone()

    @staticmethod
    def _enqueue(conn: sqlite3.Connection, page_id: int, version: int) -> None:
        conn.execute(
            """INSERT INTO render_jobs
                   (page_id, requested_version, state, error)
               VALUES (?, ?, 'pending', NULL)
               ON CONFLICT(page_id) DO UPDATE
                 SET requested_version = excluded.requested_version,
                     state = 'pending', error = NULL,
                     updated_at = datetime('now')""",
            (page_id, version),
        )

    @staticmethod
    def _recompute_removed(conn: sqlite3.Connection, page_id: int) -> None:
        """Any redaction touching the word box hides the whole word.

        Intersection is inclusive of a shared edge.  That is deliberately
        conservative: over-hiding costs a missing word, whereas under-hiding
        would leave a covered word searchable.  The librarian sees the effect
        immediately in the word table and can adjust the rectangle.
        """
        conn.execute("UPDATE words SET removed = 0 WHERE page_id = ?", (page_id,))
        conn.execute(
            """UPDATE words SET removed = 1
                WHERE page_id = ? AND EXISTS (
                    SELECT 1 FROM redactions r
                     WHERE r.page_id = words.page_id
                       AND r.x0 <= words.x1 AND r.x1 >= words.x0
                       AND r.y0 <= words.y1 AND r.y1 >= words.y0
                )""",
            (page_id,),
        )

    def get_redactions(self, page_id: int) -> list[dict]:
        return self.query(
            "SELECT * FROM redactions WHERE page_id = ? ORDER BY id", (page_id,)
        )

    def get_job(self, page_id: int) -> Optional[dict]:
        return self.query_one(
            "SELECT * FROM render_jobs WHERE page_id = ?", (page_id,)
        )

    # -- publication / render state ----------------------------------
    def prepare_publish(self, page_id: int) -> Optional[int]:
        """Queue a publication render.

        Returns the new version, or ``None`` when the page is already public,
        already rendering, or missing its text.
        """
        with self.tx() as conn:
            page = conn.execute(
                "SELECT * FROM pages WHERE id = ?", (page_id,)
            ).fetchone()
            if page is None:
                raise KeyError(page_id)
            if page["status"] in ("published", "rendering"):
                return None
            words = conn.execute(
                "SELECT COUNT(*) AS n FROM words WHERE page_id = ?", (page_id,)
            ).fetchone()["n"]
            if not words:
                return None
            version = page["render_version"] + 1
            conn.execute(
                """UPDATE pages
                      SET render_version = ?, status = 'rendering',
                          render_error = NULL, updated_at = datetime('now')
                    WHERE id = ?""",
                (version, page_id),
            )
            self._enqueue(conn, page_id, version)
            return version

    def snapshot_for_render(self, page_id: int, version: int, store) -> Optional[dict]:
        """Read the page's single image and hash it under the DB lock.

        Returns ``None`` when the job was superseded.  When the job is still
        current but its stored image is missing, returns an ``error`` entry so
        the worker fails this page rather than looping forever.
        """
        with self._lock:
            page = self._conn.execute(
                "SELECT * FROM pages WHERE id = ?", (page_id,)
            ).fetchone()
            if (
                page is None
                or page["render_version"] != version
                or page["status"] != "rendering"
            ):
                return None
            try:
                data = store.read(page["image_path"])
            except OSError:
                return {"error": "stored image for page %d is missing"
                                 % page["page_no"]}
            actual_sha = hashlib.sha256(data).hexdigest()
            if actual_sha != page["image_sha256"]:
                # A crash between the atomic image swap and the database
                # commit leaves the newer bytes on disk with the older hash.
                # For a published page those bytes are a strictly more-masked
                # render, so adopt them; for a draft it is the uploaded image
                # itself.  Either way painting is monotonic, so re-rendering
                # from what is on disk is correct.  Record the actual hash and
                # continue rather than publish bytes the DB did not know.
                self._conn.execute(
                    """UPDATE pages SET image_sha256 = ?,
                              updated_at = datetime('now')
                        WHERE id = ?""",
                    (actual_sha, page_id),
                )
            redactions = self._conn.execute(
                "SELECT x0, y0, x1, y1 FROM redactions WHERE page_id = ? "
                "ORDER BY id",
                (page_id,),
            ).fetchall()
            return {
                "page": page,
                "image": data,
                "redactions": redactions,
            }

    def release_job(self, page_id: int, version: int) -> None:
        """Finish a claimed job that could not be rendered.

        A job whose version is still current and whose page is still
        ``rendering`` goes back to ``pending`` (the next tick retries it).
        A job whose page has been taken off the shelf by some other means is
        marked ``failed`` instead, so the worker cannot spin on it forever.
        A superseded job row has already been overwritten by the newer
        enqueue and matches neither clause.
        """
        with self.tx() as conn:
            cur = conn.execute(
                """UPDATE render_jobs
                      SET state = 'pending', updated_at = datetime('now')
                    WHERE page_id = ? AND requested_version = ?
                      AND state = 'running'
                      AND EXISTS (
                          SELECT 1 FROM pages p
                           WHERE p.id = render_jobs.page_id
                             AND p.render_version = render_jobs.requested_version
                             AND p.status = 'rendering'
                      )""",
                (page_id, version),
            )
            if cur.rowcount:
                return
            conn.execute(
                """UPDATE render_jobs
                      SET state = 'failed',
                          error = COALESCE(error, 'page left the render state'),
                          updated_at = datetime('now')
                    WHERE page_id = ? AND requested_version = ?
                      AND state = 'running'""",
                (page_id, version),
            )

    def claim_job(self, page_id: int, version: int) -> bool:
        with self.tx() as conn:
            cur = conn.execute(
                """UPDATE render_jobs
                      SET state = 'running', error = NULL,
                          updated_at = datetime('now')
                    WHERE page_id = ? AND requested_version = ?
                      AND state = 'pending'""",
                (page_id, version),
            )
            return bool(cur.rowcount)

    def commit_render(
        self,
        page_id: int,
        version: int,
        rendered_sha: str,
        writer: Callable[[bytes], None],
        rendered_bytes: bytes,
        restore: Optional[Callable[[], None]] = None,
    ) -> bool:
        """Write the rendered image and publish, if the version is current.

        The file write and the state change happen under the database lock.
        The version guard rejects a render that a newer redaction or upload
        superseded.  If the database write fails after the image was swapped
        in, ``restore`` puts the previous image back so the stored file and
        the recorded hash stay consistent.
        """
        try:
            with self.tx() as conn:
                page = conn.execute(
                    "SELECT * FROM pages WHERE id = ?", (page_id,)
                ).fetchone()
                if (
                    page is None
                    or page["render_version"] != version
                    or page["status"] != "rendering"
                ):
                    return False
                writer(rendered_bytes)
                conn.execute(
                    """UPDATE pages
                          SET status = 'published',
                              published_render_version = ?,
                              image_sha256 = ?,
                              render_error = NULL,
                              updated_at = datetime('now')
                        WHERE id = ?""",
                    (version, rendered_sha, page_id),
                )
                conn.execute(
                    """UPDATE render_jobs
                          SET state = 'done', error = NULL,
                              updated_at = datetime('now')
                        WHERE page_id = ? AND requested_version = ?""",
                    (page_id, version),
                )
                return True
        except Exception:
            if restore is not None:
                try:
                    restore()
                except OSError:
                    pass
            raise

    def fail_render(self, page_id: int, version: int, error: str) -> None:
        with self.tx() as conn:
            conn.execute(
                """UPDATE pages
                      SET status = 'failed', render_error = ?,
                          updated_at = datetime('now')
                    WHERE id = ? AND render_version = ?
                      AND status != 'published'""",
                (error[:2000], page_id, version),
            )
            conn.execute(
                """UPDATE render_jobs
                      SET state = 'failed', error = ?,
                          updated_at = datetime('now')
                    WHERE page_id = ? AND requested_version = ?""",
                (error[:2000], page_id, version),
            )

    def retry_job(self, page_id: int) -> Optional[int]:
        """Requeue a failed page using its current version."""
        with self.tx() as conn:
            page = conn.execute(
                "SELECT * FROM pages WHERE id = ?", (page_id,)
            ).fetchone()
            if page is None:
                raise KeyError(page_id)
            if page["status"] != "failed":
                return None
            version = page["render_version"]
            conn.execute(
                """UPDATE pages
                      SET status = 'rendering', render_error = NULL,
                          updated_at = datetime('now')
                    WHERE id = ?""",
                (page_id,),
            )
            self._enqueue(conn, page_id, version)
            return version
    def reset_running_jobs(self) -> None:
        """On startup, return interrupted jobs to the queue."""
        with self.tx() as conn:
            conn.execute(
                "UPDATE render_jobs SET state = 'pending' WHERE state = 'running'"
            )
            # Repair a page left in ``rendering`` without a job row (e.g. the
            # process died between a state change and the enqueue).  Re-rendering
            # from the stored (already masked) image with every recorded
            # rectangle is safe because blackening is monotonic.
            conn.execute(
                """INSERT INTO render_jobs
                       (page_id, requested_version, state, error)
                   SELECT id, render_version, 'pending', NULL
                     FROM pages p
                    WHERE status = 'rendering'
                      AND NOT EXISTS (
                          SELECT 1 FROM render_jobs j WHERE j.page_id = p.id
                      )"""
            )

    def mark_unavailable(self, page_id: int, reason: str) -> None:
        """Take a page off the shelf when its stored image is missing."""
        with self.tx() as conn:
            conn.execute(
                """UPDATE pages
                      SET status = 'failed', render_error = ?,
                          updated_at = datetime('now')
                    WHERE id = ?""",
                (reason[:2000], page_id),
            )

    def pending_render_jobs(self) -> list[dict]:
        return self.query(
            """SELECT j.*, p.page_no
                 FROM render_jobs j JOIN pages p ON p.id = j.page_id
                WHERE j.state = 'pending'
                ORDER BY p.page_no ASC"""
        )

    # -- reader-facing ------------------------------------------------
    def read_public_image(
        self, page_no: int, version: int, store
    ) -> Optional[dict]:
        """Return the published image bytes for an exact render version.

        The status and version are checked before and after reading the file.
        If a supplementary redaction is committed while the bytes are being
        read, the second check fails and no image is returned, so a reader can
        never receive an image that was already invalidated when the response
        was produced.  Once a page is re-published the version number has
        moved on, so old URLs never resolve again.
        """
        with self._lock:
            page = self._conn.execute(
                "SELECT * FROM pages WHERE page_no = ?", (page_no,)
            ).fetchone()
            if (
                page is None
                or page["status"] != "published"
                or page["published_render_version"] != version
            ):
                return None
            try:
                data = store.read(page["image_path"])
            except OSError:
                return None
            latest = self._conn.execute(
                "SELECT status, published_render_version, image_path "
                "FROM pages WHERE id = ?",
                (page["id"],),
            ).fetchone()
            if (
                latest is None
                or latest["status"] != "published"
                or latest["published_render_version"] != version
                or latest["image_path"] != page["image_path"]
            ):
                return None
            return {"page": page, "data": data}

    def search(self, q: str) -> list[dict]:
        q = (q or "").strip()
        if not q:
            return []
        return self.query(
            """SELECT p.page_no, p.published_render_version,
                      p.image_path,
                      w.seq, w.text, w.x0, w.y0, w.x1, w.y1
                 FROM words w JOIN pages p ON p.id = w.page_id
                WHERE p.status = 'published'
                  AND w.removed = 0
                  AND w.text LIKE ? ESCAPE '\\'
                ORDER BY p.page_no ASC, w.seq ASC
                LIMIT 200""",
            ("%" + escape_like(q) + "%",),
        )


def escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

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

Image revisions are copy-on-write: every upload and every render is written
to a fresh file name, and the database transaction that records the new
``image_path``/``image_sha256``/words is the single point at which that file
becomes current.  A process that dies before the commit leaves an
unreferenced file, which startup garbage collection removes; the previously
committed image, words and redactions remain exactly as they were.

``draft_revision`` increments on every uploaded manuscript.  Publishing takes
the revision the librarian reviewed, so a review page left open across a
re-upload cannot start a render of the newer, unreviewed manuscript.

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
    -- Relative path of the page's ONE current image.  Uploads and renders
    -- write a fresh file; the row update that changes this path is the
    -- commit point.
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
    -- Bumped whenever the uploaded image/words are replaced.  A publish
    -- request names the revision its review page showed.
    draft_revision  INTEGER NOT NULL DEFAULT 0,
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
        self._migrate()

    def _migrate(self) -> None:
        """Bring a database written by an older release up to date.

        Data volumes started before ``draft_revision`` existed keep working;
        their page rows start at revision 0, which is a valid review token.
        """
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(pages)").fetchall()
        }
        if "draft_revision" not in columns:
            self._conn.execute(
                "ALTER TABLE pages ADD COLUMN draft_revision "
                "INTEGER NOT NULL DEFAULT 0"
            )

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

        The image write (``writer``) and the row update happen inside one
        ``BEGIN IMMEDIATE`` transaction, after which the new ``image_path``,
        hash, words and bumped ``draft_revision`` are all-or-nothing.  The
        caller is expected to point ``image_path`` at a *fresh* file, so a
        crash before commit leaves the old file, words and redactions intact.

        The public-state guard runs before the image write, so a rejected
        upload can never clobber the current manuscript.  A page that was
        once public may be re-uploaded only when it is ``failed`` and the
        caller explicitly opts in (recovery from a lost or corrupt image);
        its render version keeps counting upward so old image URLs stay dead.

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
                            status, draft_revision)
                       VALUES (?, ?, ?, ?, ?, 'draft', 1)""",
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
                              draft_revision = draft_revision + 1,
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
            # Write the image last inside the transaction: if it fails, the
            # transaction rolls back and the page keeps its previous state.
            if writer is not None:
                writer()
            page = conn.execute(
                "SELECT * FROM pages WHERE id = ?", (page_id,)
            ).fetchone()
        return page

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

    def image_paths_by_page(self) -> dict[int, set[str]]:
        """Every image file name (basename) currently referenced by a row."""
        keep: dict[int, set[str]] = {}
        for row in self.query("SELECT page_no, image_path FROM pages"):
            keep.setdefault(row["page_no"], set()).add(
                os.path.basename(row["image_path"])
            )
        return keep

    def collect_unreferenced_images(self, store) -> None:
        """Delete page images no row references, under the DB lock.

        Holding the same lock as writers means a file being promoted or
        rendered (both happen inside a transaction) cannot be mistaken for
        garbage.  Safe to run on every upload and at startup.
        """
        with self._lock:
            store.collect_garbage(self.image_paths_by_page())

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
    def prepare_publish(
        self, page_id: int, expected_revision: Optional[int] = None
    ) -> Optional[dict]:
        """Queue a publication render.

        ``expected_revision`` is the ``draft_revision`` the librarian's review
        page was built from.  When it no longer matches, the manuscript has
        been re-uploaded since (even if only the words changed) and the stale
        page is refused rather than publishing material nobody reviewed.

        Returns ``{"version", "revision"}``, or ``None`` when the page is
        already public/rendering, missing its text, or the revision is stale.
        """
        with self.tx() as conn:
            page = conn.execute(
                "SELECT * FROM pages WHERE id = ?", (page_id,)
            ).fetchone()
            if page is None:
                raise KeyError(page_id)
            if (
                expected_revision is not None
                and page["draft_revision"] != expected_revision
            ):
                # Checked before status: if newer material has already gone
                # public, a stale review page must still be told to re-review
                # rather than be told "already open".
                return None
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
            return {"version": version, "revision": page["draft_revision"]}

    def snapshot_for_render(self, page_id: int, version: int, store) -> Optional[dict]:
        """Read the page's current image and hash it under the DB lock.

        Returns ``None`` when the job was superseded.  When the job is still
        current but its stored image is missing or does not match the
        committed hash, returns an ``error`` entry so the worker fails this
        page rather than rendering bytes nobody verified.  Successful uploads
        are gated by the same check, so silent disk corruption cannot turn a
        stale file into a published edition.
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
                return {
                    "error": "stored image for page %d does not match the "
                             "committed upload" % page["page_no"]
                }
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
        new_image_path: str,
        rendered_sha: str,
        writer: Callable[[bytes], None],
        rendered_bytes: bytes,
        old_image_path: Optional[str] = None,
    ) -> bool:
        """Write the rendered image to a fresh file and publish atomically.

        The new file name is recorded in the same transaction that flips the
        page to ``published``.  A crash after the write but before the commit
        leaves an orphan file that startup garbage collection removes; the
        old committed image and its words stay exactly as they were.  After a
        successful commit the superseded file is deleted, so the page keeps a
        single persistent image at rest.

        The version guard rejects a render that a newer redaction or upload
        superseded.  ``new_image_path`` is a fresh name, so a failed commit
        only ever removes bytes this attempt wrote.
        """
        committed = False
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
                              image_path = ?,
                              image_sha256 = ?,
                              render_error = NULL,
                              updated_at = datetime('now')
                        WHERE id = ?""",
                    (version, new_image_path, rendered_sha, page_id),
                )
                conn.execute(
                    """UPDATE render_jobs
                          SET state = 'done', error = NULL,
                              updated_at = datetime('now')
                        WHERE page_id = ? AND requested_version = ?""",
                    (page_id, version),
                )
                committed = True
        except Exception:
            # The transaction rolled back: the fresh file is unreferenced.
            # Never delete a file that was already referenced by the row.
            try:
                os.unlink(new_image_path)
            except OSError:
                pass
            raise
        if committed and old_image_path and old_image_path != new_image_path:
            # The new row is authoritative; the superseded edition can go.
            try:
                os.unlink(old_image_path)
            except OSError:
                pass
        return True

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
        """On startup, return interrupted jobs to the queue.

        Only unfinished work is touched: ``running`` jobs go back to
        ``pending``, and a page left in ``rendering`` without a job row gets
        one.  Published pages are not rescanned here, so their reading and
        search paths are available immediately after a restart.
        """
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

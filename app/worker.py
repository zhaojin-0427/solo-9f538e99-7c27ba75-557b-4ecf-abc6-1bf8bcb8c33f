"""Background renderer for page images.

Jobs are persisted in SQLite, so a crash or restart resumes them: on startup
``Database.reset_running_jobs`` returns interrupted jobs to ``pending`` and the
worker's poll loop picks them up.

A job claims the page, reads the current committed image, paints every stored
redaction onto it, and commits the result under a fresh file name together
with the ``published`` state.  The stored image is the already-masked one for
a published page, which is exactly the base a supplementary redaction should
paint onto (blackening is monotonic).  If the process dies after writing the
new file but before committing, the old image and words remain authoritative
and the orphan file is removed at startup.

A failure marks only that page ``failed``: the page leaves the public state,
other pages are untouched, and ``retry_job`` can requeue the same version.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from typing import Callable, Optional

from .db import Database
from .imaging import ImageStore, RenderError, render_masked
from .imaging import render_rel_path_for_page

log = logging.getLogger(__name__)


class RenderWorker:
    def __init__(
        self,
        db: Database,
        store: ImageStore,
        renderer: Callable[[bytes, list[dict]], bytes] = render_masked,
        poll_interval: float = 0.5,
    ):
        self.db = db
        self.store = store
        self.renderer = renderer
        self.poll_interval = poll_interval
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle ----------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="render-worker", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=timeout)
            self._thread = None

    def notify(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # pragma: no cover - defensive
                log.exception("render worker tick failed")
            self._wake.wait(self.poll_interval)
            self._wake.clear()

    # -- work ---------------------------------------------------------
    def tick(self) -> int:
        """Process every pending job once; returns the number attempted."""
        handled = 0
        for job in self.db.pending_render_jobs():
            if self._stop.is_set():
                break
            if self.db.claim_job(job["page_id"], job["requested_version"]):
                handled += 1
                self._render_job(job["page_id"], job["requested_version"])
        return handled

    def _render_job(self, page_id: int, version: int) -> None:
        snapshot = self.db.snapshot_for_render(page_id, version, self.store)
        if snapshot is None:
            # Superseded; the newer request is already queued.
            self.db.release_job(page_id, version)
            return
        if "error" in snapshot:
            self.db.fail_render(page_id, version, snapshot["error"])
            return

        try:
            rendered = self.renderer(snapshot["image"], snapshot["redactions"])
            if not rendered:
                raise RenderError("renderer produced no image")
        except Exception as exc:
            log.warning("page %s render v%s failed: %s", page_id, version, exc)
            self.db.fail_render(page_id, version, str(exc) or exc.__class__.__name__)
            return

        rendered_sha = hashlib.sha256(rendered).hexdigest()
        page = snapshot["page"]
        old_image_path = page["image_path"]
        new_image_path = render_rel_path_for_page(
            page["page_no"], version, rendered_sha
        )

        def writer(data: bytes) -> None:
            self.store.write_render(new_image_path, data)

        try:
            committed = self.db.commit_render(
                page_id=page_id,
                version=version,
                new_image_path=new_image_path,
                rendered_sha=rendered_sha,
                writer=writer,
                rendered_bytes=rendered,
                old_image_path=old_image_path,
            )
        except Exception as exc:
            # A write/DB failure must leave this page off the shelf without
            # affecting any other page.  The old committed image is untouched
            # because renders never overwrite it in place.
            log.exception("page %s render v%s commit failed", page_id, version)
            self.db.fail_render(
                page_id, version,
                "commit failed: %s" % (exc or exc.__class__.__name__),
            )
            return
        if not committed:
            # A newer upload/redaction won the race; that job is already queued.
            self.db.release_job(page_id, version)
            return
        # The publish row now points at the fresh edition.  Drop every other
        # file of this page (the upload it replaced, older editions) so the
        # page keeps exactly one persistent image at rest.
        self.db.collect_unreferenced_images(self.store)

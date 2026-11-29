"""Background renderer for page images.

Jobs are persisted in SQLite, so a crash or restart resumes them: on startup
``Database.reset_running_jobs`` returns interrupted jobs to ``pending`` and the
worker's poll loop picks them up.

A job claims the page, reads the one stored image, paints every stored
redaction onto it, and swaps the result in place atomically.  The stored image
is the already-masked one for a published page, which is exactly the base a
supplementary redaction should paint onto (blackening is monotonic).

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
        image_path = snapshot["page"]["image_path"]
        previous = snapshot["image"]

        def writer(data: bytes) -> None:
            self.store.write_render(image_path, data)

        def restore() -> None:
            self.store.write_render(image_path, previous)

        try:
            committed = self.db.commit_render(
                page_id=page_id,
                version=version,
                rendered_sha=rendered_sha,
                writer=writer,
                rendered_bytes=rendered,
                restore=restore,
            )
        except Exception as exc:
            # A write/DB failure must leave this page off the shelf without
            # affecting any other page.  The previous persistent image is
            # untouched (or restored) because the swap is atomic.
            log.exception("page %s render v%s commit failed", page_id, version)
            self.db.fail_render(
                page_id, version,
                "commit failed: %s" % (exc or exc.__class__.__name__),
            )
            return
        if not committed:
            # A newer upload/redaction won the race; that job is already queued.
            self.db.release_job(page_id, version)

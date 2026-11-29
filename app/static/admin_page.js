/* Admin page: draw redaction rectangles and drive publish/retry.
 *
 * Coordinates are kept in source-image pixels, independent of CSS scaling,
 * so what the librarian drags maps exactly to the stored rectangle.
 */
(function () {
  "use strict";

  var panel = document.getElementById("status-panel");
  if (!panel) return;

  var pageNo = panel.dataset.pageNo;
  var csrf = panel.dataset.csrf;
  // The manuscript this page was reviewed against.  Publishing names it, so
  // a re-upload opened in another tab cannot slip unreviewed content out.
  var reviewRevision = panel.dataset.draftRevision;
  var img = document.getElementById("redact-image");
  var wrap = document.getElementById("redact-wrap");
  var layer = document.getElementById("redaction-layer");
  var drawBox = document.getElementById("draw-box");
  var applyBtn = document.getElementById("apply-btn");
  var pendingNote = document.getElementById("pending-note");
  var publishBtn = document.getElementById("publish-btn");
  var retryBtn = document.getElementById("retry-btn");

  var pending = [];  // [{x0,y0,x1,y1}] in image pixels
  var drag = null;

  function api(path, options) {
    options = options || {};
    options.headers = Object.assign(
      { "X-CSRF-Token": csrf, "Accept": "application/json" },
      options.headers || {}
    );
    return fetch(path, options).then(function (resp) {
      return resp.json().then(function (body) {
        if (!resp.ok) {
          throw new Error(body && body.error ? body.error : "请求失败");
        }
        return body;
      });
    });
  }

  function scale() {
    var rect = img.getBoundingClientRect();
    return {
      x: img.naturalWidth ? img.naturalWidth / rect.width : 1,
      y: img.naturalHeight ? img.naturalHeight / rect.height : 1,
      rect: rect
    };
  }

  function clamp(v, lo, hi) { return Math.min(Math.max(v, lo), hi); }

  function pointerToImage(evt) {
    var s = scale();
    var rect = s.rect;
    var px = (evt.clientX - rect.left) * s.x;
    var py = (evt.clientY - rect.top) * s.y;
    return {
      x: clamp(px, 0, img.naturalWidth || rect.width),
      y: clamp(py, 0, img.naturalHeight || rect.height)
    };
  }

  // Draw the server-recorded rectangles (their positions come from markup).
  // The template already rendered them; nothing to do here.

  function renderPending() {
    // Drop old pending rectangles, keep server ones (rendered by template
    // if you later choose to draw them; currently pending only).
    Array.prototype.forEach.call(
      layer.querySelectorAll(".rect.pending"),
      function (node) { node.remove(); }
    );
    var nw = img.naturalWidth || img.clientWidth;
    var nh = img.naturalHeight || img.clientHeight;
    pending.forEach(function (r) {
      var el = document.createElement("div");
      el.className = "rect pending";
      el.style.left = (r.x0 / nw * 100) + "%";
      el.style.top = (r.y0 / nh * 100) + "%";
      el.style.width = ((r.x1 - r.x0) / nw * 100) + "%";
      el.style.height = ((r.y1 - r.y0) / nh * 100) + "%";
      layer.appendChild(el);
    });
    applyBtn.disabled = pending.length === 0;
    pendingNote.textContent = pending.length
      ? "待提交 " + pending.length + " 个遮挡框。"
      : "尚未框选新的遮挡。";
  }

  wrap.addEventListener("pointerdown", function (evt) {
    if (evt.button !== 0) return;
    evt.preventDefault();
    drag = { start: pointerToImage(evt), current: pointerToImage(evt) };
    drawBox.hidden = false;
    wrap.setPointerCapture(evt.pointerId);
    updateDrawBox();
  });

  wrap.addEventListener("pointermove", function (evt) {
    if (!drag) return;
    drag.current = pointerToImage(evt);
    updateDrawBox();
  });

  function updateDrawBox() {
    if (!drag) return;
    var s = scale();
    var nw = img.naturalWidth || s.rect.width;
    var nh = img.naturalHeight || s.rect.height;
    var x0 = Math.min(drag.start.x, drag.current.x);
    var y0 = Math.min(drag.start.y, drag.current.y);
    var x1 = Math.max(drag.start.x, drag.current.x);
    var y1 = Math.max(drag.start.y, drag.current.y);
    drawBox.style.left = (x0 / nw * s.rect.width) + "px";
    drawBox.style.top = (y0 / nh * s.rect.height) + "px";
    drawBox.style.width = ((x1 - x0) / nw * s.rect.width) + "px";
    drawBox.style.height = ((y1 - y0) / nh * s.rect.height) + "px";
  }

  function endDrag(evt) {
    if (!drag) return;
    var start = drag.start;
    var end = pointerToImage(evt);
    drag = null;
    drawBox.hidden = true;
    var x0 = Math.min(start.x, end.x);
    var y0 = Math.min(start.y, end.y);
    var x1 = Math.max(start.x, end.x);
    var y1 = Math.max(start.y, end.y);
    // Ignore accidental clicks and degenerate drags.
    if (x1 - x0 < 2 || y1 - y0 < 2) { renderPending(); return; }
    pending.push({
      x0: Math.round(x0 * 10) / 10,
      y0: Math.round(y0 * 10) / 10,
      x1: Math.round(x1 * 10) / 10,
      y1: Math.round(y1 * 10) / 10
    });
    renderPending();
  }

  wrap.addEventListener("pointerup", endDrag);
  wrap.addEventListener("pointercancel", function () {
    drag = null;
    drawBox.hidden = true;
  });

  applyBtn.addEventListener("click", function () {
    if (!pending.length) return;
    applyBtn.disabled = true;
    api("/admin/pages/" + pageNo + "/redactions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rects: pending })
    }).then(function (body) {
      pending = [];
      renderPending();
      updateStatus(body.page, body.counts);
      // Reload to show the recorded rectangles and update word flags.
      window.location.reload();
    }).catch(function (err) {
      applyBtn.disabled = false;
      window.alert(err.message);
    });
  });

  function updateStatus(page, counts) {
    var statusEl = document.getElementById("status-value");
    statusEl.textContent = page.status;
    statusEl.className = "status " + page.status;
    document.getElementById("published-version").textContent =
      page.published_render_version == null ? "—" : page.published_render_version;
    document.getElementById("render-error").textContent = page.render_error || "";
    if (counts) {
      document.getElementById("word-count").textContent = counts.words;
      document.getElementById("removed-count").textContent = counts.removed_words;
      document.getElementById("redaction-count").textContent = counts.redactions;
    }
  }

  publishBtn.addEventListener("click", function () {
    publishBtn.disabled = true;
    api("/admin/pages/" + pageNo + "/publish", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ revision: Number(reviewRevision) })
    })
      .then(function (body) {
        updateStatus(body.page);
        // A re-upload may have landed since this page was rendered; show the
        // fresh review instead of the stale markup.
        if (body.page.draft_revision != null &&
            String(body.page.draft_revision) !== String(reviewRevision)) {
          window.location.reload();
          return;
        }
        pollUntilSettled();
      })
      .catch(function (err) {
        window.alert(err.message);
        // The review is stale (the manuscript was replaced); show the current
        // page instead of leaving a misleading "open" button in place.
        window.location.reload();
      })
      .finally(function () { publishBtn.disabled = false; });
  });

  retryBtn.addEventListener("click", function () {
    retryBtn.disabled = true;
    api("/admin/pages/" + pageNo + "/retry", { method: "POST" })
      .then(function (body) { updateStatus(body.page); pollUntilSettled(); })
      .catch(function (err) { window.alert(err.message); })
      .finally(function () { retryBtn.disabled = false; });
  });

  var polling = null;
  function pollUntilSettled() {
    if (polling) return;
    var attempts = 0;
    polling = window.setInterval(function () {
      attempts += 1;
      fetch("/admin/api/pages/" + pageNo + "/status", {
        headers: { "Accept": "application/json" }
      }).then(function (resp) { return resp.json(); }).then(function (body) {
        updateStatus(body.page, body.counts);
        if (body.page.status === "published" || body.page.status === "failed") {
          window.clearInterval(polling);
          polling = null;
          window.location.reload();
        }
      }).catch(function () {
        window.clearInterval(polling);
        polling = null;
      });
      if (attempts > 120) {
        window.clearInterval(polling);
        polling = null;
      }
    }, 1000);
  }

  renderPending();
  if (panel.dataset.pageStatus === "rendering") { pollUntilSettled(); }
})();

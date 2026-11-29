/* Reader page: show where a word sits in the scanned image on hover. */
(function () {
  "use strict";

  var canvas = document.querySelector(".page-canvas");
  if (!canvas) return;

  var locator = canvas.querySelector(".locator");
  var img = canvas.querySelector("img");
  if (!img) return;

  function ensureLocator() {
    if (!locator) {
      locator = document.createElement("div");
      locator.className = "locator";
      canvas.appendChild(locator);
    }
    return locator;
  }

  function show(box) {
    var parts = box.split(",").map(Number);
    if (parts.length !== 4 || parts.some(isNaN)) return;
    var w = img.naturalWidth || img.clientWidth;
    var h = img.naturalHeight || img.clientHeight;
    if (!w || !h) return;
    var el = ensureLocator();
    el.style.display = "block";
    el.style.left = (parts[0] / w * 100) + "%";
    el.style.top = (parts[1] / h * 100) + "%";
    el.style.width = ((parts[2] - parts[0]) / w * 100) + "%";
    el.style.height = ((parts[3] - parts[1]) / h * 100) + "%";
  }

  function hide() {
    if (locator) locator.style.display = "none";
  }

  Array.prototype.forEach.call(
    document.querySelectorAll(".page-text .word[data-box]"),
    function (word) {
      word.addEventListener("mouseenter", function () {
        show(word.dataset.box);
      });
      word.addEventListener("focus", function () { show(word.dataset.box); });
      word.addEventListener("mouseleave", hide);
      word.addEventListener("blur", hide);
      word.tabIndex = 0;
    }
  );
})();

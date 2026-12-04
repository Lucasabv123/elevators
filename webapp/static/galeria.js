// Galería: the ticked photos are remembered in this browser (window.lcaPicked, in app.js)
// and "Generar factura" adds them to the next Word document.
(function () {
  "use strict";
  var picked = window.lcaPicked;
  var boxes = Array.prototype.slice.call(document.querySelectorAll("#gallery input[type=checkbox]"));

  function paint() {
    var list = picked.read();
    var ids = list.map(function (p) { return p.id; });
    boxes.forEach(function (box) { box.checked = ids.indexOf(+box.value) !== -1; });
    var n = list.length;
    document.getElementById("pick-count").textContent =
      n === 0 ? "Ninguna imagen marcada" : (n === 1 ? "1 imagen marcada" : n + " imágenes marcadas") + " para el próximo Word";
    document.getElementById("pick-use").hidden = n === 0;
    document.getElementById("pick-clear").hidden = n === 0;
  }

  boxes.forEach(function (box) {
    box.addEventListener("change", function () {
      var list = picked.read().filter(function (p) { return p.id !== +box.value; });
      if (box.checked) {
        list.push({ id: +box.value, titulo: box.getAttribute("data-title") || "",
          desc: box.getAttribute("data-desc") || "", categoria: box.getAttribute("data-category") || "normal" });
      }
      picked.write(list);
      paint();
    });
  });

  document.getElementById("pick-clear").addEventListener("click", function () { picked.write([]); paint(); });
  window.addEventListener("pageshow", paint);
  window.addEventListener("storage", paint);          // ticked in another tab
  paint();
})();

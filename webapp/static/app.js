// Ask before anything that cannot be undone: <form data-confirm="...">
document.addEventListener("submit", function (event) {
  var message = event.target.getAttribute("data-confirm");
  if (message && !window.confirm(message)) {
    event.preventDefault();
  }
});

// ── Filtering table rows ─────────────────────────────────────────────────────
// Text:  <input data-filter="selector of the rows">
// Price: <fieldset class="price-range" data-rows="selector of the rows">, rows carry data-price
// Count: <p data-filter-count="selector of the rows"> says how many rows are showing
function fold(text) {
  return text.toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g, "");
}

function money0(value) {
  return "$" + Number(value).toLocaleString("en-US", { maximumFractionDigits: 2 });
}

function each(selector, fn) {
  Array.prototype.forEach.call(document.querySelectorAll(selector), fn);
}

function applyFilters(selector) {
  var needles = [], ranges = [];
  each("input[data-filter]", function (input) {
    if (input.getAttribute("data-filter") === selector && input.value.trim()) { needles.push(fold(input.value.trim())); }
  });
  each(".price-range[data-rows]", function (box) {
    if (box.getAttribute("data-rows") !== selector || box.hidden) { return; }
    var lo = box.querySelector(".range-lo"), hi = box.querySelector(".range-hi");
    if (+lo.value > +lo.min || +hi.value < +hi.max) { ranges.push([+lo.value, +hi.value]); }
  });
  var total = 0, shown = 0;
  each(selector, function (row) {
    var text = needles.length ? fold(row.textContent) : "";
    var price = parseFloat(row.getAttribute("data-price"));
    var keep = needles.every(function (n) { return text.indexOf(n) !== -1; }) &&
      ranges.every(function (r) { return !isNaN(price) && price >= r[0] && price <= r[1]; });
    row.hidden = !keep;
    total += 1;
    shown += keep ? 1 : 0;
  });
  each("[data-filter-count]", function (note) {
    if (note.getAttribute("data-filter-count") !== selector) { return; }
    note.hidden = shown === total;
    note.textContent = "Mostrando " + shown + " de " + total + ". Las demás siguen ahí, solo están ocultas.";
  });
}

// Keep the two handles in order, paint the bar between them and say the range in words.
function paintRange(box, moved) {
  var lo = box.querySelector(".range-lo"), hi = box.querySelector(".range-hi");
  if (+lo.value > +hi.value) {
    if (moved === hi) { lo.value = hi.value; } else { hi.value = lo.value; }
  }
  var span = (+lo.max - +lo.min) || 1;
  var track = box.querySelector(".range-track");
  track.style.setProperty("--from", ((+lo.value - +lo.min) / span * 100) + "%");
  track.style.setProperty("--to", ((+hi.value - +lo.min) / span * 100) + "%");
  // when both handles sit at the right end, the left one must stay reachable
  lo.style.zIndex = +lo.value >= +lo.max ? 3 : "";
  var all = +lo.value <= +lo.min && +hi.value >= +hi.max;
  box.querySelector(".range-text").textContent = all ? "(todos)" : money0(lo.value) + " – " + money0(hi.value);
  box.classList.toggle("is-active", !all);
}

// For tables built in the browser: give a slider new ends (handles go back to the ends).
function setPriceRange(box, low, high) {
  var span = high - low;
  var step = span > 0 ? Math.max(1, Math.pow(10, Math.floor(Math.log10(span / 100)))) : 1;
  low = Math.floor(low / step) * step;
  high = Math.ceil(high / step) * step;
  [box.querySelector(".range-lo"), box.querySelector(".range-hi")].forEach(function (input, i) {
    input.min = low; input.max = high; input.step = step;
    input.value = i ? high : low;
  });
  box.hidden = !(high > low);
  paintRange(box);
  if (box.getAttribute("data-rows")) { applyFilters(box.getAttribute("data-rows")); }
}
window.lcaFilters = { apply: applyFilters, setPriceRange: setPriceRange };

document.addEventListener("input", function (event) {
  var target = event.target;
  if (!target.getAttribute) { return; }
  var selector = target.getAttribute("data-filter");
  var box = target.closest ? target.closest(".price-range") : null;
  if (box) {
    paintRange(box, target);
    selector = box.getAttribute("data-rows");
  }
  if (selector) { applyFilters(selector); }
});

// A handle left at its end is not a filter: keep it out of the address.
document.addEventListener("submit", function (event) {
  Array.prototype.forEach.call(event.target.querySelectorAll(".price-range input[name]"), function (input) {
    var atEnd = input.classList.contains("range-lo") ? +input.value <= +input.min : +input.value >= +input.max;
    if (atEnd) { input.disabled = true; }
  });
  if (event.target.getAttribute("role") === "search") {          // and empty boxes too
    Array.prototype.forEach.call(event.target.querySelectorAll("input[name]"), function (input) {
      if (input.value === "") { input.disabled = true; }
    });
  }
});

function startRanges() {
  each(".price-range", function (box) {
    if (!box.querySelector(".range-lo").hasAttribute("min")) { return; }      // filled in later by its page
    paintRange(box);
    if (box.getAttribute("data-rows")) { applyFilters(box.getAttribute("data-rows")); }
  });
}
if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", startRanges); } else { startRanges(); }
// coming back with the browser's Back button re-enables what the submit switched off
window.addEventListener("pageshow", function () {
  each(".price-range input[disabled], form[role=search] input[disabled]", function (input) { input.disabled = false; });
  startRanges();
});

// A <select data-autosubmit> sends its form as soon as it changes.
document.addEventListener("change", function (event) {
  if (event.target.hasAttribute && event.target.hasAttribute("data-autosubmit") && event.target.form) {
    event.target.form.submit();
  }
});

// Photos ticked in the Galería for the next Word document, remembered in this browser.
window.lcaPicked = {
  key: "lca-fotos-marcadas",
  read: function () {
    try {
      var list = JSON.parse(window.localStorage.getItem(this.key) || "[]");
      return Array.isArray(list) ? list.filter(function (p) { return p && typeof p.id === "number"; }) : [];
    } catch (e) { return []; }
  },
  write: function (list) {
    try { window.localStorage.setItem(this.key, JSON.stringify(list)); } catch (e) { /* private mode: nothing kept */ }
  }
};

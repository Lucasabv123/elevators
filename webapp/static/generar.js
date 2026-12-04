// Generar factura: keeps the form, the live quote, the editable table and the
// photos in the browser. The server only computes (POST /cotizacion) and
// writes the Word file (POST /generar), so nothing typed here can be lost by
// a page refresh on the server side.
(function () {
  "use strict";

  var cfg = JSON.parse(document.getElementById("estado").textContent);
  var $ = function (id) { return document.getElementById(id); };
  var IVA = 1.15;

  var state = {
    motorId: null,        // motor picked by hand from the list
    motorCustom: null,    // motor typed in by hand, not saved in the database
    quote: null,          // last answer of /cotizacion
    lines: [],            // rows shown in the table
    edited: false,        // the table was changed by hand
    editFirma: null,      // signature of the quote the edits started from
    photos: [],           // images of this invoice
    categories: cfg.categorias.slice(),
    library: null,
    textos: {},           // wording changed for this document: paragraph id -> text
    textSections: null,   // the template's paragraphs, as GET /textos returns them
    textHydraulic: null,  // which template those belong to
    seq: 0
  };

  // ── Small helpers ───────────────────────────────────────────────────────────
  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      var v = attrs[k];
      if (v === false || v === null || v === undefined) { return; }
      if (k === "text") { node.textContent = v; }
      else if (k === "class") { node.className = v; }
      else if (k.slice(0, 2) === "on") { node.addEventListener(k.slice(2), v); }
      else if (v === true) { node.setAttribute(k, ""); }
      else { node.setAttribute(k, v); }
    });
    (children || []).forEach(function (c) { if (c) { node.appendChild(c); } });
    return node;
  }

  function clear(node) { while (node.firstChild) { node.removeChild(node.firstChild); } }

  function money(v) {
    return "$" + (Number(v) || 0).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  // Same rounding as the server (half to even), so the totals match to the cent.
  function round2(v) {
    var x = v * 100, floor = Math.floor(x), diff = x - floor;
    if (diff > 0.5) { return (floor + 1) / 100; }
    if (diff < 0.5) { return floor / 100; }
    return (floor % 2 === 0 ? floor : floor + 1) / 100;
  }

  function num(id, fallback, min, max) {
    var v = parseFloat($(id).value);
    if (!isFinite(v)) { v = fallback; }
    if (min !== undefined) { v = Math.max(min, v); }
    if (max !== undefined) { v = Math.min(max, v); }
    return v;
  }

  function radio(name) {
    var checked = document.querySelector('input[name="' + name + '"]:checked');
    return checked ? checked.value : "";
  }

  function setRadio(name, value) {
    var input = document.querySelector('input[name="' + name + '"][value="' + value + '"]');
    if (input) { input.checked = true; }
  }

  function show(node, visible) { node.hidden = !visible; }

  function message(id, text) {
    var node = $(id);
    node.textContent = text || "";
    show(node, !!text);
  }

  function catLabel(c) { return cfg.etiquetas[c] || c; }

  function post(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      credentials: "same-origin"
    });
  }

  function failure(response) {
    if (response.status === 401) {
      return Promise.resolve("Tu sesión terminó. Abre otra pestaña, inicia sesión y vuelve a intentar aquí.");
    }
    return response.json().then(function (data) {
      if (data && data.error) { return data.error; }
      if (data && data.detail) { return "Hay un dato que no es válido. Revisa el formulario."; }
      return "Algo salió mal (" + response.status + ").";
    }).catch(function () { return "Algo salió mal (" + response.status + ")."; });
  }

  // ── Inputs ──────────────────────────────────────────────────────────────────
  function readEntrada() {
    var persons = Math.round(num("persons", 1, 1, 17));
    var floors = Math.round(num("floors", 1, 1, 50));
    var control = radio("control");
    return {
      persons: persons,
      floors: floors,
      control: control,
      encoder: control === "Heytech" && $("encoder").value === "1",
      doors: radio("doors"),
      machine_room: radio("machine_room") === "1",
      hydraulic: persons <= 3 && floors <= 3 && radio("hydraulic") === "1",
      gearless: radio("gearless") === "1",
      envio: num("envio", 0, 0),
      cabina: num("cabina", 0, 0),
      costo_cabina: num("costo_cabina", 0, 0),
      motor_id: state.motorCustom ? null : state.motorId,
      motor_custom: state.motorCustom
    };
  }

  function syncVisibility() {
    var e = readEntrada();
    show($("encoder-field"), e.control === "Heytech");
    show($("hydraulic-field"), e.persons <= 3 && e.floors <= 3);
  }

  // ── Quote ───────────────────────────────────────────────────────────────────
  var timer = null;
  function requestQuote(now) {
    syncVisibility();
    clearTimeout(timer);
    timer = setTimeout(fetchQuote, now ? 0 : 200);
  }

  function fetchQuote() {
    var seq = ++state.seq;
    $("quote-wrap").classList.add("loading");
    post("/cotizacion", readEntrada()).then(function (response) {
      if (seq !== state.seq) { return null; }            // a newer request is on its way
      if (!response.ok) {
        return failure(response).then(function (text) { message("quote-error", text); });
      }
      return response.json().then(function (data) {
        if (seq !== state.seq) { return; }
        message("quote-error", "");
        applyQuote(data);
      });
    }).catch(function () {
      if (seq === state.seq) { message("quote-error", "No se pudo calcular la cotización. Revisa tu conexión."); }
    }).then(function () {
      if (seq === state.seq) { $("quote-wrap").classList.remove("loading"); }
    });
  }

  function applyQuote(q) {
    state.quote = q;
    if (state.motorId && !(q.motor && q.motor.manual && q.motor.id === state.motorId)) {
      state.motorId = null;                              // that motor is not offered for these inputs
    }
    renderMotor(q);
    show($("specs-h"), q.hidraulico);
    show($("specs-t"), !q.hidraulico);
    if (state.textHydraulic !== q.hidraulico) { loadTexts(q.hidraulico); }
    if (!uploadCatTouched) { $("upload-cat").value = q.hidraulico ? "hydraulic" : "normal"; }
    if (!state.edited) {
      state.lines = q.lineas.map(function (l) { return { desc: l.desc, qty: l.qty, costo: l.costo, venta: l.venta }; });
      renderLines();
    } else if (state.editFirma === null) {
      state.editFirma = q.firma;                         // reopened quote: this is its starting point
    }
    show($("stale-warning"), state.edited && state.editFirma !== q.firma);
  }

  // ── Motor ───────────────────────────────────────────────────────────────────
  function motorRow(m, pickable) {
    var cells = [];
    if (pickable) {
      var chosen = !!(state.quote.motor && state.quote.motor.manual && state.quote.motor.id === m.id);
      cells.push(el("td", {}, [el("input", {
        type: "radio", name: "motor-pick", value: m.id, checked: chosen,
        "aria-label": "Usar " + m.desc,
        onchange: function () { state.motorId = m.id; state.motorCustom = null; requestQuote(true); }
      })]));
    }
    cells.push(el("td", { text: m.id, class: "nowrap" }));
    cells.push(el("td", { text: Math.round(m.cap), class: "num" }));
    if (!pickable) { cells.push(el("td", { text: m.personas, class: "num" })); }
    cells.push(el("td", { text: money(m.costo), class: "num" }));
    cells.push(el("td", { text: money(m.venta), class: "num" }));
    cells.push(el("td", { text: m.desc }));
    return el("tr", {}, cells);
  }

  function motorTable(table, motors, pickable) {
    clear(table);
    var heads = (pickable ? ["Elegir"] : []).concat(["Parte", "Cap. (kg)"])
      .concat(pickable ? [] : ["≈ Personas"]).concat(["Costo", "Venta", "Descripción"]);
    table.appendChild(el("thead", {}, [el("tr", {}, heads.map(function (h) {
      return el("th", { scope: "col", text: h, class: /Cap|Personas|Costo|Venta/.test(h) ? "num" : "" });
    }))]));
    var body = el("tbody");
    if (!motors.length) {
      body.appendChild(el("tr", {}, [el("td", { colspan: heads.length, class: "muted", text: "No hay motores para mostrar." })]));
    }
    motors.forEach(function (m) { body.appendChild(motorRow(m, pickable)); });
    table.appendChild(body);
  }

  function renderMotor(q) {
    var title, warning = "";
    if (q.hidraulico) {
      title = "Cilindro hidráulico seleccionado — no se requiere motor";
    } else if (q.motor) {
      title = Math.round(q.motor.cap) + " kg — " + q.motor.desc + " — " + money(q.motor.venta) + " — " + q.rama + " — cambiar si quieres";
      if (q.motor.fuera_de_estandar) {
        warning = "Motor fuera de estándar: " + Math.round(q.motor.cap) + " kg es menos que los " + q.objetivo_kg +
          " kg recomendados (≈ " + q.motor.personas + " personas).";
      }
    } else {
      title = "Sin motor para ≥ " + q.objetivo_kg + " kg — " + q.rama + " — elige o agrega uno";
      warning = "No hay un motor guardado que cumpla esta combinación, así que la cotización no incluye motor. " +
        "Elige uno de la lista o agrega un motor nuevo.";
    }
    $("motor-title").textContent = title;
    message("motor-warning", warning);
    show($("motor-choice"), !q.hidraulico);
    show($("motor-new-panel"), !q.hidraulico);

    var manual = !!(q.motor && q.motor.manual && !state.motorCustom);
    if (manual) { $("motor-manual").checked = true; }
    show($("motor-pick"), $("motor-manual").checked);
    $("motor-pick-title").textContent = q.motores_cumplen
      ? "Motores que cumplen el peso de " + readEntrada().persons + " personas"
      : "Motores de esta rama";
    motorTable($("motor-pick-table"), q.motores, true);
    motorTable($("motor-all-table"), q.todos_los_motores, false);
    show($("nm-remove"), !!state.motorCustom);
    if (!$("nm-cap").value) { $("nm-cap").value = q.objetivo_kg; }
  }

  $("motor-manual").addEventListener("change", function () {
    show($("motor-pick"), this.checked);
    if (!this.checked && state.motorId) { state.motorId = null; requestQuote(true); }
  });

  $("nm-add").addEventListener("click", function () {
    var motor = {
      desc: $("nm-desc").value.trim() || "MOTOR CUSTOM",
      cap: parseFloat($("nm-cap").value),
      venta: num("nm-venta", 0, 0),
      costo: num("nm-costo", 0, 0)
    };
    if (!isFinite(motor.cap) || motor.cap < 200 || motor.cap > 2000) {
      message("nm-error", "La capacidad debe estar entre 200 y 2000 kg.");
      return;
    }
    message("nm-error", "");
    if (!$("nm-persist").checked) {
      state.motorCustom = motor; state.motorId = null;
      requestQuote(true);
      return;
    }
    var entrada = readEntrada();
    entrada.motor_custom = motor; entrada.motor_id = null;
    var button = this;
    button.disabled = true;
    post("/motores", entrada).then(function (response) {
      if (!response.ok) { return failure(response).then(function (text) { message("nm-error", text); }); }
      return response.json().then(function (data) {
        state.motorCustom = null; state.motorId = data.id;
        $("motor-manual").checked = true;
        $("nm-persist").checked = false;
        requestQuote(true);
      });
    }).catch(function () {
      message("nm-error", "No se pudo guardar el motor. Revisa tu conexión.");
    }).then(function () { button.disabled = false; });
  });

  $("nm-remove").addEventListener("click", function () {
    state.motorCustom = null;
    requestQuote(true);
  });

  // ── Quote table ─────────────────────────────────────────────────────────────
  function derived(line) {
    var qty = Number(line.qty) || 0, venta = Number(line.venta) || 0, costo = Number(line.costo) || 0;
    return {
      totalCosto: qty * costo,
      unitIva: venta * IVA,
      totalIva: qty * (venta * IVA),
      totalVenta: qty * venta
    };
  }

  function renderTotals() {
    if (!state.edited && state.quote) {                  // untouched quote: the server's own totals
      $("total-venta").textContent = money(state.quote.totales.venta);
      $("total-iva").textContent = money(state.quote.totales.iva);
      $("total-costo").textContent = money(state.quote.totales.costo);
      return;
    }
    var venta = 0, iva = 0, costo = 0;
    state.lines.forEach(function (line) {
      var d = derived(line);
      venta += round2(d.totalVenta); iva += round2(d.totalIva); costo += round2(d.totalCosto);
    });
    $("total-venta").textContent = money(venta);
    $("total-iva").textContent = money(iva);
    $("total-costo").textContent = money(costo);
  }

  function markEdited() {
    if (!state.edited) {
      state.edited = true;
      state.editFirma = state.quote ? state.quote.firma : null;
    }
    show($("reset-lines"), true);
    show($("edited-note"), true);
  }

  function renderLines() {
    var editing = $("edit-toggle").checked;
    var body = $("quote-body");
    clear(body);
    $("quote-table").classList.toggle("editing", editing);
    show($("edit-bar"), editing || state.edited);
    show($("add-line"), editing);
    show($("reset-lines"), state.edited);
    show($("edited-note"), state.edited);

    if (!state.lines.length) {
      body.appendChild(el("tr", {}, [el("td", { colspan: 9, class: "muted", text: "La cotización no tiene partes." })]));
    }
    state.lines.forEach(function (line, index) {
      var d = derived(line);
      var out = {
        totalCosto: el("td", { class: "num", text: money(d.totalCosto) }),
        unitIva: el("td", { class: "num", text: money(d.unitIva) }),
        totalIva: el("td", { class: "num", text: money(d.totalIva) }),
        totalVenta: el("td", { class: "num", text: money(d.totalVenta) })
      };
      function refresh() {
        var n = derived(line);
        out.totalCosto.textContent = money(n.totalCosto);
        out.unitIva.textContent = money(n.unitIva);
        out.totalIva.textContent = money(n.totalIva);
        out.totalVenta.textContent = money(n.totalVenta);
        renderTotals();
      }
      function cell(key, label, type) {
        if (!editing) {
          var text = key === "desc" ? line.desc : (key === "qty" ? String(line.qty) : money(line[key]));
          return el("td", { class: key === "desc" ? "" : "num", text: text });
        }
        var input = el("input", {
          type: type, value: line[key], "aria-label": label + ", fila " + (index + 1),
          min: type === "number" ? "0" : null, step: type === "number" ? "any" : null,
          inputmode: type === "number" ? "decimal" : null,
          oninput: function () {
            line[key] = type === "number" ? (parseFloat(input.value) || 0) : input.value;
            markEdited();
            refresh();
          }
        });
        return el("td", { class: key === "desc" ? "cell-desc" : "num" }, [input]);
      }
      var remove = el("td", { class: "edit-only" }, [el("button", {
        type: "button", class: "btn btn-small btn-quiet", text: "Quitar",
        "aria-label": "Quitar " + (line.desc || "fila " + (index + 1)),
        onclick: function () { state.lines.splice(index, 1); markEdited(); renderLines(); }
      })]);
      body.appendChild(el("tr", { "data-price": d.totalVenta }, [
        cell("desc", "Descripción", "text"), cell("qty", "Cantidad", "number"), cell("costo", "Costo unitario", "number"),
        out.totalCosto, out.unitIva, out.totalIva, cell("venta", "Precio unitario sin IVA", "number"), out.totalVenta, remove
      ]));
    });
    renderTotals();
    // the slider above the table spans the prices now in it
    var prices = state.lines.map(function (line) { return derived(line).totalVenta; });
    window.lcaFilters.setPriceRange($("quote-price"),
      prices.length ? Math.min.apply(null, prices) : 0, prices.length ? Math.max.apply(null, prices) : 0);
  }

  $("edit-toggle").addEventListener("change", renderLines);

  $("add-line").addEventListener("click", function () {
    state.lines.push({ desc: "", qty: 1, costo: 0, venta: 0 });
    markEdited();
    renderLines();
    var inputs = $("quote-body").querySelectorAll("tr:last-child input");
    if (inputs.length) { inputs[0].focus(); }
  });

  $("reset-lines").addEventListener("click", function () {
    state.edited = false; state.editFirma = null;
    show($("stale-warning"), false);
    if (state.quote) { applyQuote(state.quote); }
  });

  // ── Photos ──────────────────────────────────────────────────────────────────
  function fillCategories(select, withAll, selected) {
    var current = selected !== undefined ? selected : select.value;
    clear(select);
    if (withAll) { select.appendChild(el("option", { value: "all", text: "Todas" })); }
    state.categories.forEach(function (c) { select.appendChild(el("option", { value: c, text: catLabel(c) })); });
    if (current && (withAll || state.categories.indexOf(current) !== -1)) { select.value = current; }
  }

  function addCategory(name) {
    if (name && state.categories.indexOf(name) === -1) { state.categories.push(name); }
  }

  // Phone photos are several MB each: make them smaller before sending them.
  function prepare(file) {
    if (file.type !== "image/jpeg" || file.size < 600000 || !window.createImageBitmap) {
      return Promise.resolve(file);
    }
    return createImageBitmap(file, { imageOrientation: "from-image" }).then(function (bitmap) {
      var scale = Math.min(1, 1600 / Math.max(bitmap.width, bitmap.height));
      var canvas = document.createElement("canvas");
      canvas.width = Math.round(bitmap.width * scale);
      canvas.height = Math.round(bitmap.height * scale);
      canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      return new Promise(function (resolve) {
        canvas.toBlob(function (blob) { resolve(blob && blob.size < file.size ? blob : file); }, "image/jpeg", 0.85);
      });
    }).catch(function () { return file; });
  }

  function renderPhotos() {
    var list = $("photo-list");
    clear(list);
    show($("photo-empty"), !state.photos.length);
    state.photos.forEach(function (photo, index) {
      var select = el("select", { id: "photo-cat-" + index, onchange: function () { photo.categoria = select.value; } });
      addCategory(photo.categoria);
      fillCategories(select, false, photo.categoria);
      list.appendChild(el("li", {}, [
        el("img", { src: photo.url, alt: photo.titulo || "Imagen " + (index + 1) }),
        el("div", { class: "grid cols-3 grow" }, [
          el("div", { class: "field" }, [
            el("label", { for: "photo-title-" + index, text: "Título" }),
            el("input", { id: "photo-title-" + index, type: "text", maxlength: 200, value: photo.titulo,
              oninput: function () { photo.titulo = this.value; } })
          ]),
          el("div", { class: "field" }, [
            el("label", { for: "photo-desc-" + index, text: "Descripción" }),
            el("input", { id: "photo-desc-" + index, type: "text", maxlength: 2000, value: photo.desc,
              oninput: function () { photo.desc = this.value; } })
          ]),
          el("div", { class: "field" }, [el("label", { for: "photo-cat-" + index, text: "Tipo" }), select])
        ]),
        el("button", { type: "button", class: "btn btn-small btn-danger", text: "Quitar",
          "aria-label": "Quitar " + (photo.titulo || "imagen " + (index + 1)),
          onclick: function () {
            if (photo.kind === "nueva") { URL.revokeObjectURL(photo.url); }
            if (photo.kind === "guardada") {      // also untick it in the Galería
              window.lcaPicked.write(window.lcaPicked.read().filter(function (p) { return p.id !== photo.id; }));
            }
            state.photos.splice(index, 1);
            message("photo-warning", "");
            renderPhotos();
          } })
      ]));
    });
  }

  function addPhotos(items) {
    var room = cfg.max_imagenes - state.photos.length;
    if (items.length > room) {
      message("photo-warning", "Una factura admite hasta " + cfg.max_imagenes + " imágenes; las demás no se añadieron.");
    } else {
      message("photo-warning", "");
    }
    state.photos = state.photos.concat(items.slice(0, Math.max(0, room)));
    renderPhotos();
  }

  $("photo-input").addEventListener("change", function () {
    var input = this, category = $("upload-cat").value || "normal";
    var files = Array.prototype.slice.call(input.files || []);
    Promise.all(files.map(function (file) {
      return prepare(file).then(function (blob) {
        return { kind: "nueva", file: blob, name: file.name, url: URL.createObjectURL(blob),
          titulo: file.name.replace(/\.[^.]+$/, ""), desc: "", categoria: category };
      });
    })).then(function (items) {
      addPhotos(items);
      input.value = "";
    });
  });

  var uploadCatTouched = false;
  $("upload-cat").addEventListener("change", function () { uploadCatTouched = true; });

  $("add-cat").addEventListener("click", function () {
    var name = $("new-cat").value.trim();
    if (!name) { return; }
    addCategory(name);
    fillCategories($("upload-cat"), false, name);
    uploadCatTouched = true;
    fillCategories($("library-filter"), true);
    renderPhotos();
    $("new-cat").value = "";
  });

  function renderLibrary() {
    var list = $("library-list"), filter = $("library-filter").value;
    clear(list);
    var shown = (state.library || []).filter(function (im) { return filter === "all" || im.category === filter; });
    show($("library-empty"), !shown.length);
    shown.forEach(function (im) {
      list.appendChild(el("li", {}, [
        el("label", { class: "pick" }, [
          el("input", { type: "checkbox", value: im.id }),
          el("img", { src: "/imagenes/" + im.id + "/miniatura", alt: im.title || "Imagen guardada", loading: "lazy" })
        ]),
        el("p", { class: "caption", text: [im.title, im.description].filter(Boolean).join(" — ") + " (" + catLabel(im.category) + ")" })
      ]));
    });
  }

  $("library-panel").addEventListener("toggle", function () {
    if (!this.open || state.library) { return; }
    fetch("/imagenes/biblioteca", { credentials: "same-origin" }).then(function (response) {
      return response.ok ? response.json() : { imagenes: [] };
    }).then(function (data) {
      state.library = data.imagenes || [];
      state.library.forEach(function (im) { addCategory(im.category); });
      fillCategories($("library-filter"), true);
      renderLibrary();
    }).catch(function () { state.library = null; });
  });

  $("library-filter").addEventListener("change", renderLibrary);

  $("library-add").addEventListener("click", function () {
    var picked = Array.prototype.slice.call($("library-list").querySelectorAll("input:checked"))
      .map(function (box) { return parseInt(box.value, 10); });
    var items = (state.library || []).filter(function (im) { return picked.indexOf(im.id) !== -1; }).map(function (im) {
      return { kind: "guardada", id: im.id, url: "/imagenes/" + im.id + "/miniatura",
        titulo: im.title, desc: im.description, categoria: im.category };
    });
    if (!items.length) {
      message("photo-warning", "No hay imágenes seleccionadas.");
      return;
    }
    addPhotos(items);
    Array.prototype.forEach.call($("library-list").querySelectorAll("input:checked"), function (box) { box.checked = false; });
  });

  // ── Word document ───────────────────────────────────────────────────────────
  function readSpecs() {
    var specs = {};
    Array.prototype.forEach.call(document.querySelectorAll("[data-spec]"), function (input) {
      specs[input.getAttribute("data-spec")] = input.value;
    });
    return specs;
  }

  function buildRequest() {
    var form = new FormData(), fileIndex = 0;
    var imagenes = state.photos.map(function (photo) {
      var item = { tipo: photo.kind, titulo: photo.titulo, desc: photo.desc, categoria: photo.categoria || "normal" };
      if (photo.kind === "nueva") {
        item.archivo = fileIndex++;
        form.append("fotos", photo.file, photo.name || "foto.jpg");
      } else {
        item.id = photo.id;
      }
      return item;
    });
    form.append("datos", JSON.stringify({
      entrada: readEntrada(),
      cliente: $("cliente").value.trim(),
      fecha: $("fecha").value.trim(),
      ubicacion: $("ubicacion").value.trim(),
      lineas: state.edited ? state.lines : null,
      specs: readSpecs(),
      imagenes: imagenes,
      conjunto: $("conjunto").value,
      obra_civil: $("obra-civil").checked,
      textos: state.textos,
      guardar: $("guardar").checked
    }));
    return form;
  }

  function header(response, name) {
    var value = response.headers.get(name);
    try { return value ? decodeURIComponent(value) : ""; } catch (e) { return value || ""; }
  }

  var lastUrl = null;
  $("form").addEventListener("submit", function (event) {
    event.preventDefault();
    var button = $("gen-button");
    if (button.disabled) { return; }
    message("gen-error", "");
    show($("gen-ok"), false);
    button.disabled = true;
    button.textContent = "Generando…";
    fetch("/generar", { method: "POST", body: buildRequest(), credentials: "same-origin" }).then(function (response) {
      if (!response.ok) { return failure(response).then(function (text) { message("gen-error", text); }); }
      var name = header(response, "X-Factura-Nombre") || "Invoice.docx";
      var id = header(response, "X-Factura-Id");
      var aviso = header(response, "X-Factura-Aviso");
      return response.blob().then(function (blob) {
        if (lastUrl) { URL.revokeObjectURL(lastUrl); }
        lastUrl = URL.createObjectURL(blob);
        var link = $("gen-download");
        link.href = lastUrl;
        link.download = name;
        link.textContent = "Descargar otra vez (" + name + ")";
        show(link, true);
        link.click();

        var ok = $("gen-ok");
        clear(ok);
        ok.appendChild(el("p", { text: "Documento generado" + (id ? " y guardado en el archivo." : ".") }));
        if (id) { ok.appendChild(el("p", {}, [el("a", { href: "/archivo/" + id, text: "Ver en el archivo" })])); }
        show(ok, true);
        message("gen-error", aviso);
        window.lcaPicked.write([]);              // the ticked photos have been used
      });
    }).catch(function () {
      message("gen-error", "No se pudo generar el documento. Revisa tu conexión y vuelve a intentar.");
    }).then(function () {
      button.disabled = false;
      button.textContent = "Generar Invoice en Word";
    });
  });

  // Enter in a field must not generate the document by accident
  $("form").addEventListener("keydown", function (event) {
    if (event.key === "Enter" && event.target.tagName === "INPUT" && event.target.type !== "checkbox") {
      event.preventDefault();
    }
  });

  Array.prototype.forEach.call(document.querySelectorAll("[data-quote]"), function (input) {
    input.addEventListener(input.type === "number" ? "input" : "change", function () { requestQuote(false); });
  });

  // ── Wording of the document and its preview ─────────────────────────────────
  var textSeq = 0;
  function loadTexts(hydraulic) {
    var seq = ++textSeq;
    state.textHydraulic = hydraulic;
    show($("texts-loading"), true);
    message("texts-error", "");
    return fetch("/textos?hidraulico=" + (hydraulic ? "1" : "0"), { credentials: "same-origin" }).then(function (response) {
      if (!response.ok) { return failure(response).then(function (text) { throw new Error(text); }); }
      return response.json();
    }).then(function (data) {
      if (seq !== textSeq) { return; }
      state.textSections = data.secciones;
      if (!data.vista_previa) {
        $("preview-button").disabled = true;
        message("preview-error", "La vista previa no está disponible en este servidor.");
      }
      renderTexts();
    }).catch(function (error) {
      if (seq !== textSeq) { return; }
      state.textHydraulic = null;
      state.textSections = null;
      clear($("texts-sections"));
      message("texts-error", (error && error.message) || "No se pudieron cargar los textos del documento.");
    }).then(function () { if (seq === textSeq) { show($("texts-loading"), false); } });
  }

  function currentParagraphs() {
    var all = [];
    (state.textSections || []).forEach(function (sec) { all = all.concat(sec.parrafos); });
    return all;
  }

  function changedCount(paragraphs) {
    return paragraphs.filter(function (p) { return Object.prototype.hasOwnProperty.call(state.textos, p.id); }).length;
  }

  function sectionLabel(sec) {
    var n = changedCount(sec.parrafos);
    return sec.titulo + (n ? " · " + n + (n === 1 ? " cambio" : " cambios") : "");
  }

  function textControl(p, sec, summary) {
    var inRow = p.fila !== null && p.texto.length <= 30;      // long cells get a box that wraps
    var value = Object.prototype.hasOwnProperty.call(state.textos, p.id) ? state.textos[p.id] : p.texto;
    var node = el(inRow ? "input" : "textarea", {
      "aria-label": p.fijo ? "Se llena solo: " + p.texto : "Texto: " + p.texto.slice(0, 60),
      disabled: p.fijo, maxlength: 3000, "data-text": p.id,
      title: p.fijo ? "Este dato se llena solo con lo que escribes arriba" : null,
      class: value !== p.texto ? "changed" : null,
      oninput: function () {
        if (node.value.trim() === p.texto) { delete state.textos[p.id]; } else { state.textos[p.id] = node.value; }
        node.classList.toggle("changed", node.value.trim() !== p.texto);
        summary.textContent = sectionLabel(sec);
        show($("texts-reset"), changedCount(currentParagraphs()) > 0);
        message("texts-note", "");
      }
    });
    if (inRow) { node.type = "text"; } else { node.rows = Math.max(1, Math.ceil(value.length / 80)); }
    node.value = value;
    return node;
  }

  function renderTexts() {
    var holder = $("texts-sections");
    var open = Array.prototype.map.call(holder.children, function (d) { return d.open; });
    clear(holder);
    (state.textSections || []).forEach(function (sec, index) {
      var summary = el("summary", { text: sectionLabel(sec) });
      var body = el("div", { class: "text-list" });
      var row = null, rowId = null;
      sec.parrafos.forEach(function (p) {
        if (p.fila === null) {
          row = null; rowId = null;
          body.appendChild(textControl(p, sec, summary));
          return;
        }
        if (row === null || rowId !== p.fila) {
          row = el("div", { class: "text-row" });
          rowId = p.fila;
          body.appendChild(row);
        }
        row.appendChild(textControl(p, sec, summary));
      });
      var details = el("details", { class: "expander" }, [summary, body]);
      details.open = !!open[index];
      holder.appendChild(details);
    });
    show($("texts-reset"), changedCount(currentParagraphs()) > 0);
  }

  $("texts-reset").addEventListener("click", function () {
    currentParagraphs().forEach(function (p) { delete state.textos[p.id]; });
    renderTexts();
    message("texts-note", "");
    schedulePreview();
  });

  $("texts-standard").addEventListener("click", function () {
    if (!state.textSections) { return; }
    if (!window.confirm("¿Usar estos textos en todas las facturas nuevas de este tipo de ascensor? Las facturas ya guardadas no cambian.")) { return; }
    var button = this, hydraulic = state.textHydraulic, textos = {};
    currentParagraphs().forEach(function (p) {
      if (!p.fijo) { textos[p.id] = Object.prototype.hasOwnProperty.call(state.textos, p.id) ? state.textos[p.id] : p.texto; }
    });
    button.disabled = true;
    message("texts-error", "");
    post("/admin/textos", { hidraulico: hydraulic, textos: textos }).then(function (response) {
      if (!response.ok) { return failure(response).then(function (text) { message("texts-error", text); }); }
      currentParagraphs().forEach(function (p) { delete state.textos[p.id]; });
      return loadTexts(hydraulic).then(function () {
        message("texts-note", "Listo: estos textos se usarán en todas las facturas nuevas de este tipo de ascensor.");
      });
    }).catch(function () {
      message("texts-error", "No se pudo guardar. Revisa tu conexión y vuelve a intentar.");
    }).then(function () { button.disabled = false; });
  });

  var previewSeq = 0, previewShown = false, previewTimer = null;
  function refreshPreview() {
    var seq = ++previewSeq;
    clearTimeout(previewTimer);
    message("preview-error", "");
    $("preview-status").textContent = "Preparando la vista previa…";
    $("preview-pages").classList.add("loading");
    fetch("/vista-previa", { method: "POST", body: buildRequest(), credentials: "same-origin" }).then(function (response) {
      if (!response.ok) {
        return failure(response).then(function (text) { if (seq === previewSeq) { message("preview-error", text); } });
      }
      return response.json().then(function (data) {
        if (seq !== previewSeq) { return; }
        var holder = $("preview-pages");
        clear(holder);
        data.paginas.forEach(function (src, i) {
          holder.appendChild(el("img", { src: src, alt: "Página " + (i + 1) + " del documento" }));
        });
        previewShown = true;
        $("preview-button").textContent = "Actualizar vista previa";
        message("preview-error", data.aviso || "");
      });
    }).catch(function () {
      if (seq === previewSeq) { message("preview-error", "No se pudo preparar la vista previa. Revisa tu conexión."); }
    }).then(function () {
      if (seq !== previewSeq) { return; }
      $("preview-status").textContent = "";
      $("preview-pages").classList.remove("loading");
    });
  }

  // Once the preview is on screen it follows every change made in the form
  function schedulePreview() {
    if (!previewShown) { return; }
    clearTimeout(previewTimer);
    $("preview-status").textContent = "Hay cambios; actualizando…";
    previewTimer = setTimeout(refreshPreview, 900);
  }

  $("preview-button").addEventListener("click", refreshPreview);
  $("form").addEventListener("change", function (event) {
    if (event.target.id !== "guardar" && event.target.type !== "file") { schedulePreview(); }
  });

  // ── Start ───────────────────────────────────────────────────────────────────
  function restore(saved) {
    var e = saved.entrada;
    $("persons").value = e.persons; $("floors").value = e.floors;
    setRadio("control", e.control); $("encoder").value = e.encoder ? "1" : "0";
    setRadio("doors", e.doors);
    setRadio("machine_room", e.machine_room ? "1" : "0");
    setRadio("hydraulic", e.hydraulic ? "1" : "0");
    setRadio("gearless", e.gearless ? "1" : "0");
    $("envio").value = e.envio; $("cabina").value = e.cabina; $("costo_cabina").value = e.costo_cabina;
    state.motorId = e.motor_id || null;
    state.motorCustom = e.motor_custom || null;
    $("cliente").value = saved.cliente || "";
    $("ubicacion").value = saved.ubicacion || "";
    Object.keys(saved.specs || {}).forEach(function (key) {
      var input = document.querySelector('[data-spec="' + key + '"]');
      if (input) { input.value = saved.specs[key]; }
    });
    $("conjunto").value = saved.conjunto || "auto";
    $("obra-civil").checked = !!saved.obra_civil;
    state.textos = saved.textos || {};
    if (saved.lineas) {
      state.lines = saved.lineas.map(function (l) { return { desc: l.desc, qty: l.qty, costo: l.costo, venta: l.venta }; });
      state.edited = true;
      state.editFirma = null;
    }
    state.photos = (saved.imagenes || []).map(function (im) {
      return { kind: "guardada", id: im.id, url: "/imagenes/" + im.id + "/miniatura",
        titulo: im.titulo, desc: im.desc, categoria: im.categoria };
    });
  }

  if (cfg.guardada) { restore(cfg.guardada); }
  // Photos ticked in the Galería join this quote
  var fromGallery = window.lcaPicked.read().filter(function (p) {
    return !state.photos.some(function (photo) { return photo.kind === "guardada" && photo.id === p.id; });
  });
  state.photos = state.photos.concat(fromGallery.map(function (p) {
    return { kind: "guardada", id: p.id, url: "/imagenes/" + p.id + "/miniatura",
      titulo: p.titulo || "", desc: p.desc || "", categoria: p.categoria || "normal" };
  }));
  if (fromGallery.length) {
    message("photo-note", fromGallery.length === 1 ? "Se añadió 1 imagen marcada en la Galería."
      : "Se añadieron " + fromGallery.length + " imágenes marcadas en la Galería.");
  }
  state.photos.forEach(function (photo) { addCategory(photo.categoria); });
  fillCategories($("upload-cat"), false, "normal");
  fillCategories($("library-filter"), true, "all");
  renderPhotos();
  if (state.edited) { renderLines(); }
  requestQuote(true);
})();

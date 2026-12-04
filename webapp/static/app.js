// Ask before anything that cannot be undone: <form data-confirm="...">
document.addEventListener("submit", function (event) {
  var message = event.target.getAttribute("data-confirm");
  if (message && !window.confirm(message)) {
    event.preventDefault();
  }
});

// Filter the rows of a table as you type: <input data-filter="selector of the rows">
function fold(text) {
  return text.toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g, "");
}

document.addEventListener("input", function (event) {
  var selector = event.target.getAttribute && event.target.getAttribute("data-filter");
  if (!selector) { return; }
  var needle = fold(event.target.value.trim());
  Array.prototype.forEach.call(document.querySelectorAll(selector), function (row) {
    row.hidden = needle !== "" && fold(row.textContent).indexOf(needle) === -1;
  });
});

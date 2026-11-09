(function () {
  // Delegated handler also supports filters inserted after the page loads.
  document.addEventListener("change", function (event) {
    const select = event.target.closest("select[data-submit-on-change]");
    if (select && select.form) {
      select.form.requestSubmit();
    }
  });

  function addClasses(selector, classes) {
    document.querySelectorAll(selector).forEach(function (element) {
      element.classList.add.apply(element.classList, classes);
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    addClasses(
      'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="submit"]):not([type="button"]):not([type="reset"])',
      ["form-control"],
    );
    addClasses("select", ["form-select"]);
    addClasses("textarea", ["form-control"]);
    addClasses('input[type="checkbox"], input[type="radio"]', ["form-check-input"]);
    addClasses("table", ["table", "table-hover", "align-middle"]);
    addClasses(".table-wrap, .history-table-wrap, .completion-table-wrap", ["table-responsive"]);
  });
})();

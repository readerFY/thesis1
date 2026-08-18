(function () {
  function refreshIcons() {
    if (window.lucide && typeof window.lucide.createIcons === "function") {
      window.lucide.createIcons();
    }
  }

  function setupSidebar() {
    var shell = document.querySelector(".app-shell[data-sidebar-storage-key]");
    if (!shell) return;

    var sidebarToggle = shell.querySelector(".sidebar-toggle");
    var sidebarStorageKey = shell.dataset.sidebarStorageKey;
    if (!sidebarToggle || !sidebarStorageKey) return;

    function applySidebarState(collapsed) {
      shell.classList.toggle("sidebar-collapsed", collapsed);
      sidebarToggle.setAttribute("aria-pressed", collapsed ? "true" : "false");
      sidebarToggle.innerHTML = collapsed
        ? '<i data-lucide="panel-left-open"></i>'
        : '<i data-lucide="panel-left-close"></i>';
      refreshIcons();
    }

    applySidebarState(localStorage.getItem(sidebarStorageKey) === "1");

    sidebarToggle.addEventListener("click", function () {
      var collapsed = !shell.classList.contains("sidebar-collapsed");
      applySidebarState(collapsed);
      localStorage.setItem(sidebarStorageKey, collapsed ? "1" : "0");
    });
  }

  function setupLogoutConfirm() {
    var modalEl = document.getElementById("logoutConfirmModal");
    var confirmBtn = document.getElementById("logoutConfirmBtn");
    var logoutForms = Array.from(document.querySelectorAll("form.logout-form"));
    if (!modalEl || !confirmBtn || !logoutForms.length || !window.bootstrap) return;

    var modal = new bootstrap.Modal(modalEl);
    var pendingForm = null;

    logoutForms.forEach(function (form) {
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        pendingForm = form;
        modal.show();
      });
    });

    confirmBtn.addEventListener("click", function () {
      if (!pendingForm) return;
      var formToSubmit = pendingForm;
      pendingForm = null;
      modal.hide();
      formToSubmit.submit();
    });
  }

  function pruneOfferingCountPills() {
    if (!window.location.pathname.includes("/course-offerings/")) return;

    Array.from(document.querySelectorAll(".offering-pill-group")).forEach(function (group) {
      var text = (group.textContent || "").replace(/\s+/g, " ").trim().toLowerCase();
      if (/^\d+\s+offerings?$/.test(text)) {
        group.remove();
      }
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    refreshIcons();
    setupSidebar();
    setupLogoutConfirm();
    pruneOfferingCountPills();
  });
})();

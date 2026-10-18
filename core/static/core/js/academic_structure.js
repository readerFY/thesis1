(() => {
  const root = document.getElementById('academic-structure');
  if (!root) return;
  const branches = Array.from(root.querySelectorAll('.academic-branch'));
  const dialog = document.getElementById('academic-modal');
  const content = document.getElementById('academic-modal-content');
  const storageKey = root.dataset.storageKey;
  const searching = Boolean(new URLSearchParams(location.search).get('q'));
  const filterForm = document.getElementById('academic-filter-form');
  const collegeFilter = filterForm?.querySelector('select[name="college"]');
  collegeFilter?.addEventListener('change', () => filterForm.requestSubmit());
  let state = {};
  try { state = JSON.parse(sessionStorage.getItem(storageKey) || '{}'); } catch (_) { /* Optional UI state. */ }
  const remember = () => {
    branches.forEach(branch => { state[branch.id] = branch.open; });
    try { sessionStorage.setItem(storageKey, JSON.stringify(state)); } catch (_) { /* Optional UI state. */ }
  };
  branches.forEach(branch => {
    if (!searching && Object.hasOwn(state, branch.id)) branch.open = state[branch.id];
    const summary = branch.querySelector(':scope > summary');
    // Native details/summary also supplies keyboard expansion and collapsed semantics.
    summary.setAttribute('aria-expanded', String(branch.open));
    branch.addEventListener('toggle', () => {
      summary.setAttribute('aria-expanded', String(branch.open));
      remember();
    });
  });
  const closeMenus = () => root.querySelectorAll('.academic-more-menu').forEach(menu => {
    menu.hidden = true;
    menu.previousElementSibling.setAttribute('aria-expanded', 'false');
  });
  let controller;
  const modalHeaders = {'X-Requested-With': 'XMLHttpRequest'};
  const showError = message => {
    let error = content.querySelector('[data-request-error]');
    if (!error) {
      error = document.createElement('p');
      error.className = 'academic-error';
      error.setAttribute('role', 'alert');
      content.append(error);
    }
    error.textContent = message;
    error.hidden = false;
  };
  document.addEventListener('click', async event => {
    const more = event.target.closest('.academic-more-toggle');
    if (more) {
      event.preventDefault();
      const menu = more.nextElementSibling;
      const wasOpen = !menu.hidden;
      closeMenus();
      menu.hidden = wasOpen;
      more.setAttribute('aria-expanded', String(!wasOpen));
      return;
    }
    if (!event.target.closest('.academic-more')) closeMenus();
    if (event.target.closest('[data-close-modal]')) { dialog.close(); return; }
    const link = event.target.closest('[data-academic-modal]');
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    if (!dialog.showModal || !window.fetch) return; // Real links remain usable without enhancement.
    event.preventDefault();
    closeMenus();
    remember();
    controller?.abort();
    controller = new AbortController();
    const url = new URL(link.href);
    url.searchParams.set('modal', '1');
    content.innerHTML = '<div class="academic-modal-heading"><h3 id="academic-modal-title">Loading…</h3><button type="button" class="academic-close" data-close-modal aria-label="Close">×</button></div>';
    if (!dialog.open) dialog.showModal();
    try {
      const response = await fetch(url, {headers: modalHeaders, signal: controller.signal});
      if (response.redirected) { location.assign(response.url); return; }
      if (!response.ok) throw new Error('load');
      const html = await response.text();
      if (!dialog.open) return;
      content.innerHTML = html;
      content.querySelector('input:not([type="hidden"]), select, button')?.focus();
    } catch (error) {
      if (error.name !== 'AbortError') showError('Unable to load the form. Close this window and try again.');
    }
  });
  dialog.addEventListener('close', () => controller?.abort());
  dialog.addEventListener('click', event => {
    const rect = dialog.getBoundingClientRect();
    if (event.target === dialog && (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom)) dialog.close();
  });
  document.addEventListener('keydown', event => { if (event.key === 'Escape') closeMenus(); });
  dialog.addEventListener('submit', async event => {
    const form = event.target.closest('[data-academic-form]');
    if (!form) return;
    event.preventDefault();
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = true;
    try {
      const response = await fetch(form.action, {method: 'POST', body: new FormData(form), headers: modalHeaders});
      if (response.redirected) { location.assign(response.url); return; }
      if (!response.ok) throw new Error('save');
      if ((response.headers.get('Content-Type') || '').includes('application/json')) {
        const result = await response.json();
        if (!result.saved) throw new Error('save');
        remember();
        location.reload();
      } else {
        content.innerHTML = await response.text();
        const invalid = content.querySelector('.academic-error');
        invalid?.scrollIntoView({block: 'nearest'});
        content.querySelector('input:not([type="hidden"]), select')?.focus();
      }
    } catch (_) {
      showError('Unable to save. Your entries are still here. Check your connection and try again.');
    } finally { submit.disabled = false; }
  });
})();

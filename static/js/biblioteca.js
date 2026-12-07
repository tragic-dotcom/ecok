(() => {
  const $ = (selector, root = document) => root.querySelector(selector);
  const tray = $('#readingTray');
  const trayToggle = $('#trayToggle');
  const trayClose = $('#trayClose');

  function openTray() {
    if (!tray) return;
    tray.classList.add('is-open');
    tray.setAttribute('aria-hidden', 'false');
    trayToggle?.setAttribute('aria-expanded', 'true');
  }
  function closeTray() {
    if (!tray) return;
    tray.classList.remove('is-open');
    tray.setAttribute('aria-hidden', 'true');
    trayToggle?.setAttribute('aria-expanded', 'false');
  }
  trayToggle?.addEventListener('click', () => tray.classList.contains('is-open') ? closeTray() : openTray());
  trayClose?.addEventListener('click', closeTray);
  document.addEventListener('click', event => {
    if (tray?.classList.contains('is-open') && !tray.contains(event.target) && !trayToggle?.contains(event.target)) closeTray();
  });
  document.addEventListener('keydown', event => { if (event.key === 'Escape') closeTray(); });

  // Server timestamps are UTC ISO strings. The server remains authoritative on confirm/expire.
  const expiryLabels = [...document.querySelectorAll('[data-tray-expiry]')];
  function updateTrayTimers() {
    let expired = false;
    expiryLabels.forEach(label => {
      const expiresAt = new Date(label.dataset.trayExpiry).getTime();
      const seconds = Math.max(0, Math.floor((expiresAt - Date.now()) / 1000));
      if (seconds <= 0) {
        label.textContent = 'Tiempo agotado · actualiza tus apartados';
        label.classList.add('is-expired');
        expired = true;
        return;
      }
      const mm = Math.floor(seconds / 60), ss = seconds % 60;
      label.innerHTML = `<i class="bi bi-clock-history"></i> ${String(mm).padStart(2,'0')}:${String(ss).padStart(2,'0')} para confirmar`;
      label.classList.toggle('is-urgent', seconds <= 45);
    });
    if (expired && !window.__bibliotecaExpiryReload) {
      window.__bibliotecaExpiryReload = true;
      window.setTimeout(() => window.location.reload(), 2500);
    }
  }
  if (expiryLabels.length) {
    updateTrayTimers();
    window.setInterval(updateTrayTimers, 1000);
  }

  // Global light/dark preference, available to readers and administrators.
  const themeToggle = $('#themeToggle');
  function setTheme(theme) {
    const next = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem('biblioteca-cbtis-theme', next); } catch (_) {}
    const icon = $('.theme-icon');
    if (icon) icon.className = `bi ${next === 'dark' ? 'bi-sun-fill' : 'bi-moon-stars-fill'} theme-icon`;
    themeToggle?.setAttribute('aria-pressed', String(next === 'dark'));
    const meta = $('meta[name="theme-color"]');
    if (meta) meta.content = next === 'dark' ? '#101a16' : '#174a3a';
  }
  let savedTheme = 'light';
  try { savedTheme = localStorage.getItem('biblioteca-cbtis-theme') || 'light'; } catch (_) {}
  setTheme(savedTheme);
  themeToggle?.addEventListener('click', () => setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'));
})();

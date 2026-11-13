/* Panel layout is independent of map loading, so folding works during errors too. */
(() => {
  const panel = document.getElementById('sidebar');
  const toggle = document.getElementById('sidebarToggle');
  const handle = document.getElementById('sidebarResize');
  const root = document.documentElement;
  const mobile = matchMedia('(max-width: 860px)');
  let width = 480;
  let focusedJob = null;
  let followJob = false;
  let manualScroll = false;
  try { width = Number(localStorage.getItem('lidar-panel-width')) || width; } catch (_) {}

  function resize(value) {
    const maximum = Math.max(340, Math.min(740, innerWidth - 320));
    width = Math.round(Math.max(340, Math.min(value, maximum)));
    root.style.setProperty('--sidebar-w', `${width}px`);
    handle.setAttribute('aria-valuemin', '340');
    handle.setAttribute('aria-valuemax', String(maximum));
    handle.setAttribute('aria-valuenow', String(width));
  }
  function collapse(value) {
    document.body.classList.toggle('sidebar-collapsed', value);
    panel.inert = value;
    panel.setAttribute('aria-hidden', String(value));
    toggle.setAttribute('aria-expanded', String(!value));
    toggle.setAttribute('aria-label', value ? 'Open left panel' : 'Fold left panel');
    toggle.title = value ? 'Open left panel' : 'Fold left panel';
  }
  function focusJob(behavior = 'smooth') {
    const card = [...document.querySelectorAll('#jobs [data-job-id]')]
      .find((el) => el.dataset.jobId === focusedJob);
    if (!card) return;
    card.classList.add('focused-job');
    if (followJob && !manualScroll) {
      const top = card.getBoundingClientRect().top - panel.getBoundingClientRect().top + panel.scrollTop - 18;
      panel.scrollTo({ top, behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : behavior });
    }
    // Keep following until View 3D is available, unless the visitor navigated away.
    if (card.querySelector('a.view3d')) followJob = false;
  }

  toggle.addEventListener('click', () => collapse(!document.body.classList.contains('sidebar-collapsed')));
  handle.addEventListener('pointerdown', (event) => {
    if (event.button !== 0) return;
    event.preventDefault();
    handle.setPointerCapture(event.pointerId);
    document.body.classList.add('sidebar-resizing');
  });
  handle.addEventListener('pointermove', (event) => {
    if (handle.hasPointerCapture(event.pointerId)) resize(event.clientX);
  });
  const finish = (event) => {
    if (handle.hasPointerCapture(event.pointerId)) handle.releasePointerCapture(event.pointerId);
    document.body.classList.remove('sidebar-resizing');
    try { localStorage.setItem('lidar-panel-width', String(width)); } catch (_) {}
  };
  handle.addEventListener('pointerup', finish);
  handle.addEventListener('pointercancel', finish);
  handle.addEventListener('keydown', (event) => {
    if (!['ArrowLeft', 'ArrowRight', 'Home'].includes(event.key)) return;
    event.preventDefault();
    resize(event.key === 'Home' ? 480 : width + (event.key === 'ArrowRight' ? 20 : -20));
    try { localStorage.setItem('lidar-panel-width', String(width)); } catch (_) {}
  });
  ['wheel', 'touchstart', 'pointerdown', 'keydown'].forEach((name) => panel.addEventListener(name, () => { manualScroll = true; }, { passive: true }));
  new ResizeObserver(() => window.dispatchEvent(new Event('resize'))).observe(document.getElementById('mapWrap'));
  window.addEventListener('resize', () => { if (!mobile.matches) resize(width); });
  resize(width);

  window.lidarSidebar = {
    showJob(id) {
      focusedJob = id;
      followJob = true;
      manualScroll = false;
      collapse(false);
      focusJob();
    },
    jobsUpdated() { if (focusedJob) focusJob('auto'); },
  };
})();

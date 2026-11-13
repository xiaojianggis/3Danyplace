/* 3Danything · Biometeors — map UI.
 *
 * Draw a rectangle on Mapbox satellite imagery, ask the backend what USGS 3DEP
 * surveys cover it, queue a download, then open the result in Potree.
 */
'use strict';

const $ = (id) => document.getElementById(id);
const api = async (path, opts) => {
  const r = await fetch(path, opts);
  if (!r.ok) {
    let detail = r.statusText;
    try { detail = (await r.json()).detail || detail; } catch (_) {}
    throw new Error(detail);
  }
  return r.status === 204 ? null : r.json();
};
const jsonPost = (path, body, method = 'POST') => api(path, {
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
});

const state = {
  cfg: null,
  map: null,
  bbox: null,        // [w, s, e, n] — always the axis-aligned box actually downloaded
  drawPoints: [],    // [lng, lat] corners placed so far while drawing (up to 4)
  quote: null,
  drawing: false,
  styleUrl: 'mapbox://styles/mapbox/satellite-streets-v12',
  jobs: [],
  pollTimer: null,
  openLogs: new Set(),
};

/* ── formatting ───────────────────────────────────────────────────────────── */
const fmtInt = (n) => (n ?? 0).toLocaleString('en-US');
const fmtPoints = (n) => n >= 1e6 ? `${(n / 1e6).toFixed(1)}M points`
  : n >= 1e3 ? `${(n / 1e3).toFixed(0)}k points` : `${fmtInt(n)} points`;
const fmtBytes = (b) => b >= 1e9 ? `${(b / 1e9).toFixed(2)} GB`
  : b >= 1e6 ? `${(b / 1e6).toFixed(1)} MB` : `${Math.max(1, Math.round(b / 1e3))} kB`;

const bboxPolygon = ([w, s, e, n]) => ({
  type: 'Feature', properties: {},
  geometry: { type: 'Polygon', coordinates: [[[w, s], [e, s], [e, n], [w, n], [w, s]]] },
});

/* Rough area, good enough for the live readout while dragging. */
function areaKm2([w, s, e, n]) {
  const mid = (s + n) / 2 * Math.PI / 180;
  return Math.abs(e - w) * 111.32 * Math.cos(mid) * Math.abs(n - s) * 110.57;
}

/* ── boot ─────────────────────────────────────────────────────────────────── */
(async function boot() {
  try {
    state.cfg = await api('api/config');
  } catch (err) {
    document.body.insertAdjacentHTML('afterbegin',
      `<div class="banner error" style="margin:14px">Backend unreachable: ${err.message}</div>`);
    return;
  }

  $('publicSessionHint').hidden = false;
  $('detail').value = state.cfg.default_detail;

  if (!state.cfg.has_token) {
    $('tokenWarning').hidden = false;
    $('drawBtn').disabled = true;
    $('map').innerHTML =
      '<div style="display:grid;place-items:center;height:100%;padding:40px">' +
      '<p style="max-width:32ch;color:#8b98a5;text-align:center;margin:0">' +
      'Set <code>MAPBOX_TOKEN</code> and restart the server to load the map.</p></div>';
  } else {
    initMap();
  }

  wireUI();
  refreshJobs();
})();

/* ── map ──────────────────────────────────────────────────────────────────── */
function initMap() {
  mapboxgl.accessToken = state.cfg.mapbox_token;
  const map = new mapboxgl.Map({
    container: 'map',
    style: state.styleUrl,
    center: state.cfg.map_center,
    zoom: state.cfg.map_zoom,
    attributionControl: true,
  });
  state.map = map;

  map.addControl(new mapboxgl.NavigationControl({ visualizePitch: true }), 'top-right');
  map.addControl(new mapboxgl.ScaleControl({ unit: 'metric' }), 'bottom-right');
  map.addControl(new mapboxgl.GeolocateControl({ trackUserLocation: false }), 'top-right');

  map.on('style.load', () => { addLayers(); redrawAll(); });
  map.on('moveend', () => { if ($('coverageToggle').checked) loadCoverage(); });
  installDrawHandlers(map);
}

function addLayers() {
  const map = state.map;
  const empty = { type: 'FeatureCollection', features: [] };

  if (!map.getSource('coverage')) {
    map.addSource('coverage', { type: 'geojson', data: empty });
    map.addLayer({
      id: 'coverage-fill', type: 'fill', source: 'coverage',
      paint: { 'fill-color': '#4cc2ff', 'fill-opacity': 0.09 },
    });
    map.addLayer({
      id: 'coverage-line', type: 'line', source: 'coverage',
      paint: { 'line-color': '#4cc2ff', 'line-width': 1, 'line-opacity': 0.5 },
    });
  }

  if (!map.getSource('jobs')) {
    map.addSource('jobs', { type: 'geojson', data: empty });
    map.addLayer({
      id: 'jobs-line', type: 'line', source: 'jobs',
      paint: {
        'line-width': 1.6,
        'line-color': ['match', ['get', 'stateName'],
          'done', '#3fb950', 'running', '#4cc2ff', 'failed', '#f85149', '#8b98a5'],
        'line-dasharray': [2, 1.5],
      },
    });
  }

  if (!map.getSource('aoi')) {
    map.addSource('aoi', { type: 'geojson', data: empty });
    map.addLayer({
      id: 'aoi-fill', type: 'fill', source: 'aoi',
      paint: { 'fill-color': '#4cc2ff', 'fill-opacity': 0.16 },
    });
    map.addLayer({
      id: 'aoi-line', type: 'line', source: 'aoi',
      paint: { 'line-color': '#4cc2ff', 'line-width': 2.4 },
    });
  }

  // The quadrilateral the user actually clicked out (may be rotated / not a
  // perfect rectangle) — shown alongside the bbox above it so it's clear
  // what gets downloaded (the blue box) vs. what was traced (this outline).
  if (!map.getSource('drawnShape')) {
    map.addSource('drawnShape', { type: 'geojson', data: empty });
    map.addLayer({
      id: 'drawnShape-line', type: 'line', source: 'drawnShape',
      paint: { 'line-color': '#ffb703', 'line-width': 2, 'line-dasharray': [1, 1] },
    });
  }

  // Live preview while placing the 4 corners: committed points + a rubber
  // band segment following the cursor.
  if (!map.getSource('drawPreview')) {
    map.addSource('drawPreview', { type: 'geojson', data: empty });
    map.addLayer({
      id: 'drawPreview-line', type: 'line', source: 'drawPreview',
      filter: ['==', ['geometry-type'], 'LineString'],
      paint: { 'line-color': '#ffb703', 'line-width': 2 },
    });
    map.addLayer({
      id: 'drawPreview-points', type: 'circle', source: 'drawPreview',
      filter: ['==', ['geometry-type'], 'Point'],
      paint: { 'circle-radius': 4.5, 'circle-color': '#ffb703',
               'circle-stroke-width': 1.5, 'circle-stroke-color': '#0d1117' },
    });
  }

  map.on('mouseenter', 'coverage-fill', () => { map.getCanvas().style.cursor = 'help'; });
  map.on('mouseleave', 'coverage-fill', () => { map.getCanvas().style.cursor = ''; });
  map.on('click', 'coverage-fill', (ev) => {
    if (state.drawing) return;
    const names = ev.features.slice(0, 6).map((f) => {
      const p = f.properties;
      return `<div><strong>${p.name}</strong><br><span style="color:#8b98a5">` +
             `${fmtPoints(+p.points)}${p.year ? ` · ${p.year}` : ''}</span></div>`;
    }).join('<hr style="border:0;border-top:1px solid #2a323d;margin:6px 0">');
    new mapboxgl.Popup({ closeButton: true, maxWidth: '280px' })
      .setLngLat(ev.lngLat).setHTML(names).addTo(state.map);
  });
}

function setData(id, data) {
  const src = state.map && state.map.getSource(id);
  if (src) src.setData(data);
}

function redrawAll() {
  if (state.bbox) setData('aoi', bboxPolygon(state.bbox));
  drawJobFootprints();
  if ($('coverageToggle').checked) loadCoverage();
}

async function loadCoverage() {
  const b = state.map.getBounds();
  try {
    const fc = await api(`api/coverage?w=${b.getWest()}&s=${b.getSouth()}` +
                         `&e=${b.getEast()}&n=${b.getNorth()}`);
    setData('coverage', fc);
    const badge = $('mapBadge');
    badge.hidden = false;
    badge.textContent = fc.properties.truncated
      ? `${fc.properties.count}+ surveys in view — zoom in for the full list`
      : `${fc.properties.count} 3DEP survey${fc.properties.count === 1 ? '' : 's'} in view`;
    clearTimeout(badge._t);
    badge._t = setTimeout(() => { badge.hidden = true; }, 3500);
  } catch (err) {
    console.warn('coverage failed', err);
  }
}

/* ── area drawing (4 connected clicks, any orientation) ──────────────────────
 * Click four corners; they're linked by a line as you go (a "linked line"
 * outline, not constrained to north-up like a single diagonal drag would
 * be). The 4th click closes the shape and the download area becomes the
 * smallest axis-aligned box containing all four points — the drawn outline
 * itself stays visible (dashed) so it's clear what was traced vs. what
 * downloads. */
function bboxFromPoints(points) {
  const lngs = points.map((p) => p[0]);
  const lats = points.map((p) => p[1]);
  return [Math.min(...lngs), Math.min(...lats), Math.max(...lngs), Math.max(...lats)];
}

function installDrawHandlers(map) {
  let dragStart = null;
  let dragged = false;
  let suppressClick = false;

  map.on('mousedown', (ev) => {
    if (!state.drawing || ev.originalEvent.button !== 0) return;
    ev.preventDefault();
    dragStart = { point: ev.point, lngLat: [ev.lngLat.lng, ev.lngLat.lat] };
    dragged = false;
    suppressClick = false;
  });

  map.on('mousemove', (ev) => {
    if (!state.drawing || !dragStart) return;
    if (Math.hypot(ev.point.x - dragStart.point.x, ev.point.y - dragStart.point.y) < 5 && !dragged) return;
    dragged = true;
    const bb = bboxFromPoints([dragStart.lngLat, [ev.lngLat.lng, ev.lngLat.lat]]);
    setData('drawPreview', { type: 'Feature', properties: {},
      geometry: { type: 'LineString', coordinates: bboxPolygon(bb).geometry.coordinates[0] } });
    $('drawHint').textContent = `${areaKm2(bb).toFixed(2)} km² — release to select`;
  });

  // Finish even when the mouse is released outside the map.
  window.addEventListener('mouseup', (ev) => {
    if (!dragStart) return;
    const start = dragStart;
    dragStart = null;
    if (!state.drawing || !dragged) return;
    suppressClick = true;
    const bounds = map.getCanvas().getBoundingClientRect();
    const end = map.unproject([
      Math.max(0, Math.min(bounds.width, ev.clientX - bounds.left)),
      Math.max(0, Math.min(bounds.height, ev.clientY - bounds.top)),
    ]);
    const bb = bboxFromPoints([start.lngLat, [end.lng, end.lat]]);
    if (bb[0] === bb[2] || bb[1] === bb[3]) {
      setData('drawPreview', { type: 'FeatureCollection', features: [] });
      return;
    }
    setData('drawnShape', { type: 'FeatureCollection', features: [] });
    setDrawing(false);
    setBbox(bb);
  });
  window.addEventListener('blur', () => {
    dragStart = null;
    if (state.drawing) setDrawing(false);
  });
  const previewData = (extraPoint) => {
    const pts = extraPoint ? [...state.drawPoints, extraPoint] : state.drawPoints;
    const features = [];
    if (pts.length >= 2) {
      features.push({ type: 'Feature', properties: {},
        geometry: { type: 'LineString', coordinates: pts } });
    }
    for (const p of state.drawPoints) {
      features.push({ type: 'Feature', properties: {},
        geometry: { type: 'Point', coordinates: p } });
    }
    return { type: 'FeatureCollection', features };
  };

  map.on('click', (ev) => {
    if (suppressClick) { suppressClick = false; return; }
    if (!state.drawing) return;
    const p = [ev.lngLat.lng, ev.lngLat.lat];
    state.drawPoints.push(p);
    setData('drawPreview', previewData());

    if (state.drawPoints.length < 4) {
      $('drawHint').textContent =
        `Click corner ${state.drawPoints.length + 1} of 4…`;
      return;
    }

    // 4th corner placed — close the outline and finish.
    const closed = [...state.drawPoints, state.drawPoints[0]];
    setData('drawnShape', { type: 'Feature', properties: {},
      geometry: { type: 'LineString', coordinates: closed } });
    setData('drawPreview', { type: 'FeatureCollection', features: [] });
    const bb = bboxFromPoints(state.drawPoints);
    setDrawing(false);
    setBbox(bb);
  });

  map.on('mousemove', (ev) => {
    if (!state.drawing || dragged || !state.drawPoints.length) return;
    setData('drawPreview', previewData([ev.lngLat.lng, ev.lngLat.lat]));
  });
}

function setDrawing(on) {
  state.drawing = on;
  state.drawPoints = [];
  setData('drawPreview', { type: 'FeatureCollection', features: [] });   // always clear in-progress preview
  $('map').classList.toggle('drawing', on);
  $('drawBtn').classList.toggle('armed', on);
  $('drawBtn').textContent = on ? 'Cancel drawing' : 'Draw rectangle';
  if (state.map) {
    // Rapid corner clicks can otherwise register as a double-click zoom.
    if (on) {
      state.map.doubleClickZoom.disable();
      state.map.dragPan.disable();
      state.map.boxZoom.disable();
    } else {
      state.map.doubleClickZoom.enable();
      state.map.dragPan.enable();
      state.map.boxZoom.enable();
    }
  }
  if (on) {
    $('drawHint').textContent =
      'Click and drag on the map to draw a rectangle, then release. ' +
      'Or click 4 corners in order. Press Escape to cancel.';
  }
}

function setBbox(bb) {
  state.bbox = bb;
  setData('aoi', bboxPolygon(bb));
  $('clearBtn').disabled = false;
  $('areaReadout').textContent = `${areaKm2(bb).toFixed(2)} km²`;
  $('areaReadout').classList.remove('muted');
  $('drawHint').textContent =
    `W ${bb[0].toFixed(5)}  S ${bb[1].toFixed(5)}  E ${bb[2].toFixed(5)}  N ${bb[3].toFixed(5)}`;
  ['bboxW', 'bboxS', 'bboxE', 'bboxN'].forEach((id, i) => { $(id).value = bb[i].toFixed(6); });
  requestQuote();
}

function clearBbox() {
  state.bbox = null;
  state.quote = null;
  state.drawPoints = [];
  setData('aoi', { type: 'FeatureCollection', features: [] });
  setData('drawnShape', { type: 'FeatureCollection', features: [] });
  setData('drawPreview', { type: 'FeatureCollection', features: [] });
  $('clearBtn').disabled = true;
  $('quotePanel').hidden = true;
  $('areaReadout').textContent = 'nothing drawn';
  $('areaReadout').classList.add('muted');
  $('drawHint').textContent = 'Click Draw rectangle, then drag a box on the map (or click 4 corners).';
}

/* ── quote ────────────────────────────────────────────────────────────────── */
let quoteSeq = 0;

async function requestQuote() {
  if (!state.bbox) return;
  const seq = ++quoteSeq;
  $('quotePanel').hidden = false;
  $('quoteLoading').hidden = false;
  $('quoteBody').hidden = true;

  try {
    const q = await jsonPost('api/quote', { bbox: state.bbox, detail: $('detail').value });
    if (seq !== quoteSeq) return;                 // a newer rectangle won
    state.quote = q;
    renderQuote(q);
  } catch (err) {
    if (seq !== quoteSeq) return;
    $('quoteLoading').innerHTML = `<span style="color:var(--err)">${err.message}</span>`;
  }
}

function renderQuote(q) {
  $('quoteLoading').hidden = true;
  $('quoteBody').hidden = false;

  const sel = $('surveySelect');
  sel.innerHTML = '';
  q.surveys.forEach((s, i) => {
    const opt = document.createElement('option');
    const bits = [`${Math.round(s.coverage * 100)}% cover`];
    if (s.year) bits.push(s.year);
    if (s.density) bits.push(`${s.density.toFixed(1)} pts/m²`);
    opt.value = s.name;
    opt.textContent = `${s.name}  —  ${bits.join(' · ')}`;
    opt.selected = i === 0;
    sel.appendChild(opt);
  });
  sel.size = Math.min(Math.max(q.surveys.length, 2), 6);

  $('surveyHint').textContent = q.surveys.length
    ? `${q.surveys.length} survey${q.surveys.length === 1 ? '' : 's'} overlap this area — ` +
      'the best-covering, newest one is selected. Ctrl/⌘-click to merge several.'
    : 'No survey covers this rectangle.';

  const est = selectedSurveyEstimate(q);
  $('estPoints').textContent = `${q.area_km2} km² · ~${fmtPoints(est)}`;

  $('blockers').innerHTML = q.blockers
    .map((b) => `<div class="banner warn" style="margin:10px 0 0">${b}</div>`).join('');
  $('submitBtn').disabled = !q.ok;
}

function selectedSurveyEstimate(q) {
  const picked = [...$('surveySelect').selectedOptions].map((o) => o.value);
  const rows = q.surveys.filter((s) => picked.includes(s.name));
  return (rows.length ? rows : q.surveys.slice(0, 1))
    .reduce((a, s) => a + (s.est_points || 0), 0);
}

/* ── jobs ─────────────────────────────────────────────────────────────────── */
async function refreshJobs() {
  try {
    state.jobs = await api('api/jobs');
  } catch (err) {
    console.warn('jobs failed', err);
    return;
  }
  renderJobs();
  drawJobFootprints();
  window.lidarSidebar?.jobsUpdated();

  const active = state.jobs.some((j) => j.state === 'queued' || j.state === 'running'
    || ['queued', 'running'].includes((j.surface_build || {}).state)
    || ['queued', 'running'].includes((j.naip_download || {}).state)
    || ['queued', 'running'].includes((j.naip_paint || {}).state)
    || ['queued', 'running'].includes((j.osm || {}).state));
  clearTimeout(state.pollTimer);
  state.pollTimer = setTimeout(refreshJobs, active ? 1500 : 15000);
}

function renderJobs() {
  const host = $('jobs');
  if (!state.jobs.length) {
    host.innerHTML = '<p class="hint">Nothing downloaded yet.</p>';
    return;
  }
  host.innerHTML = state.jobs.map(jobCard).join('');

  host.querySelectorAll('[data-act]').forEach((el) => {
    el.addEventListener('click', () => jobAction(el.dataset.act, el.dataset.id));
  });
  host.querySelectorAll('details[data-log]').forEach((el) => {
    if (state.openLogs.has(el.dataset.log)) el.open = true;
    el.addEventListener('toggle', () => {
      el.open ? state.openLogs.add(el.dataset.log) : state.openLogs.delete(el.dataset.log);
    });
  });
}

function jobCard(j) {
  const req = j.request || {};
  const meta = j.meta || {};
  const pct = Math.round((j.progress || 0) * 100);
  const name = req.name || j.id;
  const done = j.state === 'done';

  // Point-cloud downloads and built surface exports are available on the map card.
  // Build new surfaces in the 3D viewer (open with "View 3D").
  const dl = (j.files || []).filter((f) => f.name.startsWith('points'));
  const files = dl.map((f) =>
    `<a class="btn tiny" href="files/${j.id}/${f.name}?download=1" download>${
      f.name.includes('copc') ? 'COPC' : 'LAZ'} · ${fmtBytes(f.bytes)}</a>`).join('');

  const nMesh = meta.surfaces ? Object.values(meta.surfaces).filter(Boolean).length : 0;
  const meshNames = { dsm: 'DSM', lod1: 'LOD1', lod2: 'LOD2', poisson: 'Poisson', city3d: 'City3D' };
  const escapeText = (value) => String(value).replace(/[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const meshExports = Object.entries(meta.surfaces || {}).filter(([, surface]) => surface)
    .map(([method, surface]) => {
      const links = [['glb', 'GLB'], ['file', 'PLY']].filter(([key]) => surface[key])
        .map(([key, format]) => `<a class="btn tiny" href="files/${encodeURIComponent(j.id)}/${encodeURIComponent(surface[key])}?download=1" download title="Save ${format} surface mesh to your computer">Download ${format}</a>`).join('');
      return links ? `<div class="acts"><strong>${escapeText(meshNames[method] || method)} mesh</strong>${links}</div>` : '';
    }).join('');


  const acts = [
    done ? `<a class="btn tiny primary view3d" href="viewer?job=${j.id}" target="_blank" rel="noopener">View 3D</a>`
      : ['queued', 'running'].includes(j.state)
        ? '<button class="btn tiny view3d view3d-pending" disabled title="Available when the point-cloud download finishes">View 3D · waiting for download</button>' : '',
    files,
    state.map ? `<button class="btn tiny" data-act="zoom" data-id="${j.id}">Zoom to</button>` : '',
    (j.state === 'queued' || j.state === 'running')
      ? `<button class="btn tiny" data-act="cancel" data-id="${j.id}">Cancel</button>` : '',
    `<button class="btn tiny" data-act="delete" data-id="${j.id}">Delete</button>`,
  ].filter(Boolean).join('');

  const log = (j.log || []).slice(-60).join('\n')
    .replace(/[<>&]/g, (c) => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;' }[c]));

  const stats = done && meta.points
    ? `<p class="msg">${fmtInt(meta.points)} points · ${meta.crs} · ${meta.detail} detail`
      + `${nMesh ? ` · ${nMesh} mesh${nMesh === 1 ? '' : 'es'} built` : ''}</p>`
    : '';

  // NAIP section — show status or download button for completed LiDAR jobs
  let naipHtml = '';
  if (done) {
    const nd = j.naip_download || {};
    if (!nd.state || nd.state === 'none') {
      naipHtml = `<div class="acts" style="margin-top:4px">
        <button class="btn tiny" data-act="naip" data-id="${j.id}">Download NAIP imagery</button>
      </div>`;
    } else if (nd.state === 'queued' || nd.state === 'running') {
      naipHtml = `<p class="msg" style="color:var(--accent)">NAIP: ${nd.message || 'downloading…'}</p>`;
    } else if (nd.state === 'done') {
      const nm = nd.meta || {};
      const year = nm.year ? `${nm.year} · ` : '';
      const dim = (nm.width && nm.height) ? `${nm.width}×${nm.height} px · ` : '';
      naipHtml = `<div class="acts" style="margin-top:4px">
        <a class="btn tiny" href="files/${j.id}/naip_rgb.tif?download=1" download>
          NAIP TIF · ${year}${dim}RGB</a>
      </div>`;
    } else if (nd.state === 'failed') {
      naipHtml = `<p class="msg" style="color:var(--err)">NAIP: ${nd.message || 'failed'}</p>
        <div class="acts" style="margin-top:4px">
          <button class="btn tiny" data-act="naip" data-id="${j.id}">Retry NAIP</button>
        </div>`;
    }
  }

  // OSM vectors — streets (lines) + all polygon features, as GeoJSON + Shapefile
  let osmHtml = '';
  if (done) {
    const os = j.osm || {};
    if (!os.state || os.state === 'none') {
      osmHtml = `<div class="acts" style="margin-top:4px">
        <button class="btn tiny" data-act="osm" data-id="${j.id}">Download street map + polygons (OSM)</button>
      </div>`;
    } else if (os.state === 'queued' || os.state === 'running') {
      osmHtml = `<p class="msg" style="color:var(--accent)">OSM: ${os.message || 'downloading…'}</p>`;
    } else if (os.state === 'done') {
      const c = (os.meta || {}).counts || {};
      osmHtml = `<p class="msg">OSM · ${c.roads || 0} roads · ${c.polygons || 0} polygons</p>
        <div class="acts" style="margin-top:4px">
          <a class="btn tiny" href="files/${j.id}/osm_roads.geojson?download=1" download>Roads GeoJSON</a>
          <a class="btn tiny" href="files/${j.id}/osm_polygons.geojson?download=1" download>Polygons GeoJSON</a>
          <a class="btn tiny primary" href="files/${j.id}/osm_vectors.zip?download=1" download>Shapefiles (.zip)</a>
        </div>`;
    } else if (os.state === 'failed') {
      osmHtml = `<p class="msg" style="color:var(--err)">OSM: ${os.message || 'failed'}</p>
        <div class="acts" style="margin-top:4px">
          <button class="btn tiny" data-act="osm" data-id="${j.id}">Retry OSM</button>
        </div>`;
    }
  }

  return `
    <div class="job ${j.state}" data-job-id="${j.id}">
      <div class="top">
        <span class="name" title="${name}">${name}</span>
        <span class="state">${j.state}</span>
      </div>
      ${j.state === 'running' || j.state === 'queued'
        ? `<div class="bar"><i style="width:${pct}%"></i></div>` : ''}
      <p class="msg">${(j.message || '').replace(/</g, '&lt;')}</p>
      ${stats}
      <div class="acts">${acts}</div>
      ${meshExports ? `<div class="meshExports"><p class="hint">Save surface meshes to your computer:</p>${meshExports}</div>` : ''}
      ${naipHtml}
      ${osmHtml}
      ${done ? '<p class="hint">Build meshes inside <strong>View 3D</strong>, then save them with <strong>Download GLB</strong> or <strong>Download PLY</strong>.</p>' : ''}
      ${log ? `<details data-log="${j.id}"><summary>Log</summary><pre>${log}</pre></details>` : ''}
    </div>`;
}

function drawJobFootprints() {
  if (!state.map || !state.map.getSource('jobs')) return;
  const features = state.jobs
    .filter((j) => j.request && j.request.bbox)
    .map((j) => {
      const f = bboxPolygon(j.request.bbox);
      f.properties = { id: j.id, stateName: j.state };
      return f;
    });
  setData('jobs', { type: 'FeatureCollection', features });
}

async function jobAction(act, id) {
  const job = state.jobs.find((j) => j.id === id);
  if (act === 'zoom' && job) {
    const [w, s, e, n] = job.request.bbox;
    state.map.fitBounds([[w, s], [e, n]], { padding: 80, duration: 800 });
    return;
  }
  if (act === 'cancel') { await api(`api/jobs/${id}/cancel`, { method: 'POST' }); }
  if (act === 'delete') {
    if (!confirm('Delete this job and its downloaded files?')) return;
    await api(`api/jobs/${id}`, { method: 'DELETE' });
  }
  if (act === 'naip') { await startNaip(id); return; }
  if (act === 'osm') { await startOsm(id); return; }
  refreshJobs();
}

/* ── geocoding search ─────────────────────────────────────────────────────── */
let searchTimer = null;
let searchSequence = 0;

async function runSearch(q) {
  const sequence = ++searchSequence;
  const list = $('searchResults');
  const status = $('searchStatus');
  list.hidden = true;
  list.replaceChildren();
  q = q.trim();
  if (!q) { status.textContent = 'Enter a city, address, or place name.'; return; }
  if (!state.cfg.has_token || !state.map) {
    status.textContent = 'Configure MAPBOX_TOKEN and restart the server to search places.';
    return;
  }
  status.textContent = 'Searching places…';
  const url = 'https://api.mapbox.com/search/searchbox/v1/forward?q=' +
    encodeURIComponent(q) + '&limit=5&language=en&access_token=' + encodeURIComponent(state.cfg.mapbox_token);
  try {
    const r = await fetch(url);
    if (!r.ok) throw new Error(r.status === 401 || r.status === 403
      ? 'Place search is unavailable with this Mapbox token; check Search Box API access'
      : `Place search request failed (${r.status})`);
    const data = await r.json();
    if (sequence !== searchSequence) return;
    const feats = (data.features || []).filter((f) =>
      f.geometry?.type === 'Point' && f.geometry.coordinates?.length >= 2);
    if (!feats.length) { status.textContent = 'No places found. Try the venue’s official name and city, such as Citi Field, New York.'; return; }
    status.textContent = `${feats.length} result${feats.length === 1 ? '' : 's'} — select a place to move the map.`;
    for (const f of feats) {
      const properties = f.properties || {};
      const name = properties.name || properties.name_preferred || '';
      const address = properties.full_address || [properties.address, properties.place_formatted].filter(Boolean).join(', ');
      const label = name && address && !address.toLowerCase().startsWith(name.toLowerCase())
        ? `${name} — ${address}` : (address || name || q);
      const li = document.createElement('li');
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = label;
      button.addEventListener('click', () => {
        ++searchSequence;
        clearTimeout(searchTimer);
        if (state.drawing) setDrawing(false);
        const bb = f.properties.bbox || f.bbox;
        if (bb?.length === 4) state.map.fitBounds([[bb[0], bb[1]], [bb[2], bb[3]]], { padding: 40, maxZoom: 17 });
        else state.map.flyTo({ center: f.geometry.coordinates, zoom: 16 });
        list.hidden = true;
        $('search').value = label;
        status.textContent = `Located: ${label}. Draw a rectangle to select a download area.`;
      });
      li.append(button);
      list.append(li);
    }
    list.hidden = false;
  } catch (err) {
    if (sequence !== searchSequence) return;
    status.textContent = `${err.message}. Check your connection and Mapbox token, then try again.`;
  }
}

/* ── wiring ───────────────────────────────────────────────────────────────── */
function wireUI() {
  $('drawBtn').addEventListener('click', () => setDrawing(!state.drawing));
  $('clearBtn').addEventListener('click', clearBbox);
  $('detail').addEventListener('change', requestQuote);

  $('surveySelect').addEventListener('change', () => {
    if (state.quote) {
      $('estPoints').textContent =
        `${state.quote.area_km2} km² · ~${fmtPoints(selectedSurveyEstimate(state.quote))}`;
    }
  });

  $('coverageToggle').addEventListener('change', (ev) => {
    if (ev.target.checked) loadCoverage();
    else setData('coverage', { type: 'FeatureCollection', features: [] });
  });

  $('applyBbox').addEventListener('click', () => {
    const v = ['bboxW', 'bboxS', 'bboxE', 'bboxN'].map((id) => parseFloat($(id).value));
    if (v.some(Number.isNaN)) { alert('Fill in all four coordinates.'); return; }
    const bb = [Math.min(v[0], v[2]), Math.min(v[1], v[3]),
                Math.max(v[0], v[2]), Math.max(v[1], v[3])];
    setBbox(bb);
    if (state.map) state.map.fitBounds([[bb[0], bb[1]], [bb[2], bb[3]]], { padding: 60 });
  });

  $('search').addEventListener('input', (ev) => {
    clearTimeout(searchTimer);
    ++searchSequence; // Invalidate responses while a new query is being typed.
    $('searchResults').hidden = true;
    const q = ev.target.value;
    searchTimer = setTimeout(() => runSearch(q), 280);
  });

  $('searchForm').addEventListener('submit', (ev) => {
    ev.preventDefault();
    clearTimeout(searchTimer);
    runSearch($('search').value);
  });

  document.querySelectorAll('.styleSwitch button').forEach((b) => {
    b.addEventListener('click', () => {
      if (!state.map) return;
      document.querySelectorAll('.styleSwitch button').forEach((x) => x.classList.remove('active'));
      b.classList.add('active');
      state.styleUrl = b.dataset.style;
      state.map.setStyle(state.styleUrl);      // style.load re-adds our layers
    });
  });

  $('submitBtn').addEventListener('click', submitJob);

  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape' && state.drawing) setDrawing(false);
  });
}

async function submitJob() {
  if (!state.bbox || !state.quote) return;
  const btn = $('submitBtn');
  const surveys = [...$('surveySelect').selectedOptions].map((o) => o.value);
  const label = surveys[0] ? surveys[0].split('_').slice(-2).join('_') : 'area';
  const wantNaip = $('optNaip').checked;

  btn.disabled = true;
  btn.textContent = 'Queueing…';
  try {
    const job = await jsonPost('api/jobs', {
      bbox: state.bbox,
      name: `${label} ${new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`,
      surveys,
      detail: $('detail').value,
      denoise: $('optDenoise').checked,
      keep_plain_laz: $('optLaz').checked,
      wgs84_align: $('optWgs84').checked,
    });
    await refreshJobs();
    window.lidarSidebar?.showJob(job.id);
    // Kick off NAIP download automatically if the checkbox was checked.
    if (wantNaip && job && job.id) {
      try { await api(`api/jobs/${job.id}/naip`, { method: 'POST' }); } catch (_) {}
    }
    refreshJobs();
  } catch (err) {
    alert(`Could not queue the download: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Download point cloud';
  }
}

/* ── NAIP per-job actions ────────────────────────────────────────────────── */
async function startNaip(jobId) {
  try {
    await api(`api/jobs/${jobId}/naip`, { method: 'POST' });
    refreshJobs();
  } catch (err) {
    alert(`Could not start NAIP download: ${err.message}`);
  }
}

async function startOsm(jobId) {
  try {
    await api(`api/jobs/${jobId}/osm`, { method: 'POST' });
    refreshJobs();
  } catch (err) {
    alert(`Could not start OSM download: ${err.message}`);
  }
}

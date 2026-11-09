/* 3Danything · Biometeors — Potree viewer.
 *
 * Streams the job's COPC point cloud over HTTP range requests and, when the
 * job built one, overlays the Delaunay surface mesh so the cloud can be shown
 * as a continuous solid rather than loose points.
 *
 * Potree bundles its own copy of three.js; importing three.module.js
 * separately here is the pattern every Potree example uses.
 */
import * as THREE from '../potree/libs/three.js/build/three.module.js';
import { PLYLoader } from '../potree/libs/three.js/loaders/PLYLoader.js';
import { GLTFLoader } from '../potree/libs/three.js/loaders/GLTFLoader.js';

const $ = (id) => document.getElementById(id);
const params = new URLSearchParams(location.search);
const jobId = params.get('job');

const api = async (path, opts) => {
  const r = await fetch(path, opts);
  if (!r.ok) {
    let d = r.statusText; try { d = (await r.json()).detail || d; } catch (_) {}
    throw new Error(d);
  }
  return r.status === 204 ? null : r.json();
};

const METHOD_NAMES = { dsm: 'DSM grid', lod2: 'Buildings LOD2',
  lod1: 'Buildings LOD1', poisson: 'Poisson', city3d: 'City3D LOD2' };

// Untextured "white model" surface colour — light grey buildings, so a sun
// study reads as light surface vs grey shadow (like an architectural massing model).
const MODEL_GREY = 0xe6e6e6;

// Fixed point-cloud render defaults (used to be user-adjustable sliders).
const DEFAULT_POINT_SIZE = 1.4;
const DEFAULT_EDL_STRENGTH = 0.9;

// Per-geometry caches for the live point-cloud NAIP overlay. Keyed by the
// BufferGeometry object itself (not the node), so a disposed/reloaded octree
// node's old geometry is simply garbage-collected instead of leaving a stale
// entry — no manual invalidation needed.
const naipOriginalColors = new WeakMap();  // BufferGeometry -> Uint8Array snapshot
const naipColoredGeoms = new WeakSet();    // BufferGeometry currently painted with NAIP

const app = {
  viewer: null,
  pointcloud: null,
  mesh: null,
  meshMethod: null,       // currently displayed surface method
  dropped: null,
  meta: null,
  surfaces: {},           // method -> surface record
  mode: 'solid',
  zRange: [0, 1],         // point-cloud colour range
  pollTimer: null,
  // NAIP state
  naipMeta: null,         // naip_meta.json contents when download is done
  naipTexture: null,      // THREE.Texture for the RGB PNG (mesh overlay)
  naipCanvasSampler: null, // (worldX, worldY) -> [r,g,b], for the live points overlay
  naipPointsEnabled: false,
  naipUpdateListener: null,
  naipPollTimer: null,
  // Sun path state
  sun: {
    enabled: false,
    data: null,           // last /api/jobs/{id}/solar response
    group: null,          // THREE.Group holding all sun-path visuals
    markerNow: null,
    markerSelected: null,
    date: null,
    refreshTimer: null,
    animating: false,     // 8am-9pm autoplay
    animListener: null,
  },
};

/* ── boot ─────────────────────────────────────────────────────────────────── */
(async function main() {
  // The viewer runs even without a job: you can drag a .glb / .ply straight in.
  const cfg = await api('api/config');
  for (const option of $('meshMethod').options) {
    option.hidden = !(cfg.surface_methods || ['dsm', 'lod1', 'lod2', 'poisson', 'city3d']).includes(option.value);
    option.disabled = option.hidden;
  }
  initViewer();
  wireControls();
  installDropZone();

  if (!jobId) {
    $('loading').classList.add('hidden');
    $('jobName').textContent = 'Drop a model to view';
    $('jobStats').textContent = 'Drag a .glb or .ply file anywhere on this window';
    $('modeSeg').querySelectorAll('button').forEach((b) => { b.disabled = true; });
    note('No job open. Drag a .glb or .ply file onto this window — or use ' +
         '“Open file…” — to visualise it.');
    return;
  }

  const job = await refreshJob();
  if (!job) return;
  if (job.state !== 'done') {
    return fail(`Job is "${job.state}" — ${job.message || 'not ready yet'}.`);
  }

  $('jobName').textContent = app.meta.name || jobId;
  $('jobStats').textContent = [
    app.meta.points ? `${(app.meta.points / 1e6).toFixed(2)}M points` : null,
    app.meta.area_km2 ? `${app.meta.area_km2} km²` : null,
    app.meta.crs,
  ].filter(Boolean).join(' · ');

  await loadPointCloud();

  $('meshPanel').hidden = false;
  renderMeshList();
  const built = Object.keys(app.surfaces);
  if (built.length) {
    // Show the most recently built mesh.
    const latest = built.sort((a, b) =>
      (app.surfaces[b].built || 0) - (app.surfaces[a].built || 0))[0];
    $('meshMethod').value = latest;
    loadMeshFor(latest);
  } else {
    meshModesEnabled(false);
    note('No mesh yet. Pick a method above and hit Build to reconstruct one — ' +
         'each method is saved so you can flip between them.');
  }
  maybePoll(job);

  // Initialise NAIP panel and check existing status
  $('naipPanel').hidden = false;
  checkNaipStatus();

  // Initialise the sun-path panel (hidden/off by default; location comes
  // from the job's meta.centre, so this only needs the job, not NAIP).
  $('sunPanel').hidden = false;
  initSunPanel();
})();

async function refreshJob() {
  try {
    const job = await api(`api/jobs/${jobId}`);
    app.meta = job.meta || {};
    app.surfaces = app.meta.surfaces || {};
    app.job = job;
    return job;
  } catch (err) {
    fail(`Could not load job ${jobId}: ${err.message}`);
    return null;
  }
}

function fail(message) {
  $('loading').classList.add('hidden');
  note(message, true);
  $('jobName').textContent = 'Nothing to show';
}

function note(text, isError = false) {
  const el = $('hudNote');
  el.textContent = text;
  el.classList.toggle('error', isError);
  el.hidden = false;
}

/* ── viewer ───────────────────────────────────────────────────────────────── */
function initViewer() {
  const viewer = new Potree.Viewer($('potree_render_area'));
  app.viewer = viewer;
  window.viewer = viewer;                       // handy in the console
  window.app = app;                             // dev handle for the app state

  viewer.setEDLEnabled(true);
  viewer.setEDLRadius(1.4);
  viewer.setEDLStrength(0.9);
  viewer.setFOV(60);
  viewer.setPointBudget(4_000_000);
  viewer.setBackground('gradient');
  viewer.setDescription('');
  viewer.loadGUI(() => { viewer.setLanguage('en'); });
}

async function loadPointCloud() {
  const url = new URL(`files/${jobId}/${app.meta.copc || 'points.copc.laz'}`, document.baseURI).href;
  $('loadingText').textContent = 'Streaming point cloud…';

  await new Promise((resolve) => {
    Potree.loadPointCloud(url, app.meta.name || jobId, (e) => {
      const pc = e.pointcloud;
      app.pointcloud = pc;
      app.viewer.scene.addPointCloud(pc);

      // z_display is the outlier-trimmed range; falling back to the raw
      // header bounds would squash the whole ramp into a few stops.
      const b = app.meta.bounds_utm || {};
      app.zRange = app.meta.z_display
        || [b.minz ?? pc.boundingBox.min.z, b.maxz ?? pc.boundingBox.max.z];

      const m = pc.material;
      m.elevationRange = app.zRange;
      m.gradient = Potree.Gradients.SPECTRAL;
      m.activeAttributeName = 'elevation';

      applyMode('solid');
      app.viewer.fitToScreen(0.55);
      $('loading').classList.add('hidden');
      resolve();
    });
  });
}

/* ── mesh workbench: list, build, load ────────────────────────────────────── */
function renderMeshList() {
  const host = $('meshList');
  const methods = Object.keys(app.surfaces).sort((a, b) =>
    (app.surfaces[b].built || 0) - (app.surfaces[a].built || 0));
  if (!methods.length) {
    host.innerHTML = '<p class="hint" style="margin:6px 0 0">No meshes built yet.</p>';
    return;
  }
  host.innerHTML = methods.map((m) => {
    const s = app.surfaces[m];
    const mb = ((s.bytes || 0) / 1e6).toFixed(1);
    const extra = s.buildings ? ` · ${s.buildings} bldgs` : '';
    const cur = m === app.meshMethod ? ' current' : '';
    return `<div class="meshItem${cur}">
      <button class="meshView" data-m="${m}">${METHOD_NAMES[m] || m}</button>
      <span class="meshMeta">${mb} MB${extra}</span>
      <a class="dl" href="files/${jobId}/${s.file}?download=1" download title="Save the PLY surface mesh to your computer">Download PLY</a>
      ${s.glb ? `<a class="dl" href="files/${jobId}/${s.glb}?download=1" download title="Save the GLB surface mesh to your computer">Download GLB</a>` : ''}
      ${s.dsm_tif ? `<a class="dl" href="files/${jobId}/${s.dsm_tif}?download=1" download title="Download the rasterised DSM grid as a GeoTIFF">GeoTIFF</a>` : ''}
    </div>`;
  }).join('');
  host.querySelectorAll('.meshView').forEach((el) =>
    el.addEventListener('click', () => loadMeshFor(el.dataset.m)));
}

function loadMeshFor(method) {
  const surface = app.surfaces[method];
  if (!surface) return;
  const url = `files/${jobId}/${surface.file}`;
  note(`Loading ${METHOD_NAMES[method] || method} mesh (${(surface.bytes / 1e6).toFixed(0)} MB)…`);
  meshModesEnabled(false);

  new PLYLoader().load(url, (geometry) => {
    geometry.computeVertexNormals();
    const range = surface.z_range || app.zRange;
    applyElevationColors(geometry, range, surface.origin);  // precomputed for toggling

    // Default to the untextured "white model" look — light-grey buildings, so
    // the sun study reads as light surface vs grey shadow. Elevation tint is an
    // opt-in (the "Elevation tint" checkbox).
    const tint = $('meshElev') && $('meshElev').checked;
    const material = new THREE.MeshStandardMaterial({
      color: tint ? 0xffffff : MODEL_GREY,
      vertexColors: tint, roughness: 0.97, metalness: 0.0,
      flatShading: false, side: THREE.DoubleSide,   // Delaunay winding varies
    });
    const mesh = new THREE.Mesh(geometry, material);
    // Vertices are stored relative to `origin` (keeps float32 precise); put the
    // mesh back in world space.
    mesh.position.fromArray(surface.origin);
    mesh.visible = false;

    if (app.mesh) app.viewer.scene.scene.remove(app.mesh);
    app.mesh = mesh;
    app.meshMethod = method;
    mesh.castShadow = true;
    mesh.receiveShadow = true;
    app.viewer.scene.scene.add(mesh);

    addLights();
    // If the sun overlay + shadows are already on, re-point the light at the
    // new mesh so it casts/receives immediately.
    if (app.sun.enabled && $('sunShadows') && $('sunShadows').checked) {
      enableSunShadows();
      refreshSunLight();
    }
    meshModesEnabled(true);
    renderMeshList();
    if (app.mode === 'points' || app.mode === 'solid') applyMode('mesh');
    else applyMode(app.mode);
    $('hudNote').hidden = true;
    // Enable NAIP overlay button now that a mesh is loaded
    if ($('naipOverlayBtn') && app.naipMeta) $('naipOverlayBtn').disabled = false;
  }, undefined, (err) => {
    console.error(err);
    note(`${METHOD_NAMES[method] || method} mesh failed to load.`, true);
  });
}

async function buildMesh() {
  const method = $('meshMethod').value;
  $('buildMeshBtn').disabled = true;
  try {
    await api(`api/jobs/${jobId}/surface`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ method }),
    });
    showBuildStatus(`Queued ${METHOD_NAMES[method] || method} build…`);
    pollBuild();
  } catch (err) {
    $('buildMeshBtn').disabled = false;
    note(`Could not start build: ${err.message}`, true);
  }
}

function showBuildStatus(text, isError = false) {
  const el = $('buildStatus');
  el.hidden = false;
  el.textContent = text;
  el.classList.toggle('error', isError);
}

function maybePoll(job) {
  const sb = job.surface_build;
  if (sb && (sb.state === 'queued' || sb.state === 'running')) {
    $('buildMeshBtn').disabled = true;
    pollBuild();
  }
}

async function pollBuild() {
  clearTimeout(app.pollTimer);
  const job = await refreshJob();
  const sb = job && job.surface_build;
  if (!sb) { $('buildMeshBtn').disabled = false; return; }

  if (sb.state === 'queued' || sb.state === 'running') {
    showBuildStatus(`${(sb.method || '').toUpperCase()} · ${sb.message || 'building…'}`
      + (sb.progress ? ` (${Math.round(sb.progress * 100)}%)` : ''));
    app.pollTimer = setTimeout(pollBuild, 1500);
    return;
  }
  // terminal
  $('buildMeshBtn').disabled = false;
  if (sb.state === 'done') {
    $('buildStatus').hidden = true;
    renderMeshList();
    if (sb.method && app.surfaces[sb.method]) loadMeshFor(sb.method);
  } else {
    showBuildStatus(`Build ${sb.state}: ${sb.message || ''}`, true);
  }
}

/* Mesh render modes need a loaded mesh; disable them until one is present. */
function meshModesEnabled(on) {
  $('modeSeg').querySelectorAll('[data-mode="mesh"],[data-mode="both"]')
    .forEach((b) => { b.disabled = !on; });
}

/* ── drag-and-drop / open a local model file ──────────────────────────────── */
function installDropZone() {
  const overlay = $('dropOverlay');
  let depth = 0;                                    // dragenter/leave fire per child

  const show = () => { overlay.hidden = false; };
  const hide = () => { depth = 0; overlay.hidden = true; };

  window.addEventListener('dragenter', (ev) => {
    if (![...ev.dataTransfer.types].includes('Files')) return;
    ev.preventDefault(); depth++; show();
  });
  window.addEventListener('dragover', (ev) => {
    if ([...ev.dataTransfer.types].includes('Files')) ev.preventDefault();
  });
  window.addEventListener('dragleave', (ev) => {
    ev.preventDefault(); if (--depth <= 0) hide();
  });
  window.addEventListener('drop', (ev) => {
    ev.preventDefault(); hide();
    const file = ev.dataTransfer.files && ev.dataTransfer.files[0];
    if (file) loadModelFile(file);
  });

  const picker = $('filePicker');
  $('openFileBtn').addEventListener('click', () => picker.click());
  picker.addEventListener('change', () => {
    if (picker.files[0]) loadModelFile(picker.files[0]);
    picker.value = '';
  });
}

/* Load a dropped/opened .glb, .gltf or .ply as the "external mesh". Replaces a
 * previously dropped model, but leaves a job's own point cloud/mesh alone. */
function loadModelFile(file) {
  const name = file.name.toLowerCase();
  const isGlb = name.endsWith('.glb') || name.endsWith('.gltf');
  const isPly = name.endsWith('.ply');
  if (!isGlb && !isPly) {
    note(`“${file.name}” isn’t a .glb, .gltf or .ply file.`, true);
    return;
  }
  note(`Loading ${file.name} (${(file.size / 1e6).toFixed(1)} MB)…`);
  const url = URL.createObjectURL(file);
  const done = (obj) => {
    URL.revokeObjectURL(url);
    placeDroppedModel(obj, file.name);
  };
  const fail2 = (err) => {
    URL.revokeObjectURL(url);
    console.error(err);
    note(`Could not read ${file.name}: ${err.message || err}`, true);
  };

  if (isGlb) {
    new GLTFLoader().load(url, (gltf) => {
      // glTF is Y-up by convention; Potree's scene is Z-up. Rotating +90° about
      // X puts the model upright instead of lying on its side.
      const root = new THREE.Group();
      root.rotation.x = Math.PI / 2;
      root.add(gltf.scene);
      done(root);
    }, undefined, fail2);
  } else {
    new PLYLoader().load(url, (geometry) => {
      geometry.computeVertexNormals();
      const mesh = new THREE.Mesh(geometry, defaultMeshMaterial(geometry));
      done(mesh);
    }, undefined, fail2);
  }
}

function defaultMeshMaterial(geometry) {
  const hasColor = !!geometry.attributes.color;
  return new THREE.MeshStandardMaterial({
    color: hasColor ? 0xffffff : 0xcdd6df,
    vertexColors: hasColor,
    roughness: 0.92, metalness: 0.0, side: THREE.DoubleSide,
  });
}

function placeDroppedModel(object3d, label) {
  if (app.dropped) app.viewer.scene.scene.remove(app.dropped);
  app.dropped = object3d;

  // Give any unlit/black glTF materials a sane default so the model is visible.
  object3d.traverse((o) => {
    if (!o.isMesh) return;
    o.geometry.computeBoundingBox();
    if (!o.geometry.attributes.normal) o.geometry.computeVertexNormals();
    const m = o.material;
    const black = m && m.color && m.color.r === 0 && m.color.g === 0 && m.color.b === 0;
    if (black) { m.color.setHex(0xcdd6df); m.metalness = 0; m.roughness = 0.92; }
    if (m) m.side = THREE.DoubleSide;
  });

  addLights();
  app.viewer.scene.scene.add(object3d);

  // Frame the dropped model.
  const box = new THREE.Box3().setFromObject(object3d);
  const c = box.getCenter(new THREE.Vector3());
  const size = box.getSize(new THREE.Vector3());
  const r = Math.max(size.x, size.y, size.z) || 10;
  app.viewer.scene.view.position.set(c.x + r * 0.9, c.y - r * 1.1, c.z + r * 0.8);
  app.viewer.scene.view.lookAt(c.x, c.y, c.z);

  $('hudNote').hidden = true;
  $('jobStats').textContent = `${label} · dropped model`;
  note(`Showing ${label}. Drag another file to replace it.`);
  $('clearDropRow').hidden = false;
}

// The exact stops from Potree.Gradients.SPECTRAL (colorbrewer "Spectral"),
// so the mesh's elevation tint actually matches the point cloud's — the old
// hand-rolled HSL ramp only approximated it and, under the mesh's PBR
// lighting, read as washed-out grey/white rather than a clear rainbow.
const SPECTRAL_STOPS = [
  [0.0, [0.3686, 0.3098, 0.6353]], [0.1, [0.1961, 0.5333, 0.7412]],
  [0.2, [0.4000, 0.7608, 0.6471]], [0.3, [0.6706, 0.8667, 0.6431]],
  [0.4, [0.9020, 0.9608, 0.5961]], [0.5, [1.0000, 1.0000, 0.7490]],
  [0.6, [0.9961, 0.8784, 0.5451]], [0.7, [0.9922, 0.6824, 0.3804]],
  [0.8, [0.9569, 0.4275, 0.2627]], [0.9, [0.8353, 0.2431, 0.3098]],
  [1.0, [0.6196, 0.0039, 0.2588]],
];

function sampleSpectral(t) {
  t = Math.min(1, Math.max(0, t));
  for (let i = 0; i < SPECTRAL_STOPS.length - 1; i++) {
    const [t0, c0] = SPECTRAL_STOPS[i];
    const [t1, c1] = SPECTRAL_STOPS[i + 1];
    if (t <= t1) {
      const f = (t - t0) / (t1 - t0 || 1);
      return [c0[0] + (c1[0] - c0[0]) * f,
              c0[1] + (c1[1] - c0[1]) * f,
              c0[2] + (c1[2] - c0[2]) * f];
    }
  }
  return SPECTRAL_STOPS[SPECTRAL_STOPS.length - 1][1];
}

/* Tint the mesh by height with the same spectral ramp the points use, so the
 * two representations read as the same dataset. */
function applyElevationColors(geometry, range, origin) {
  const pos = geometry.attributes.position;
  const [z0, z1] = range;
  const oz = (origin && origin[2]) || 0;
  const span = Math.max(z1 - z0, 1e-6);
  const colors = new Float32Array(pos.count * 3);

  for (let i = 0; i < pos.count; i++) {
    const z = pos.getZ(i) + oz;         // vertices are relative to the origin
    const t = (z - z0) / span;
    const [r, g, b] = sampleSpectral(t);
    colors[i * 3] = r; colors[i * 3 + 1] = g; colors[i * 3 + 2] = b;
  }
  geometry.setAttribute('color', new THREE.BufferAttribute(colors, 3));
  geometry.userData.elevationColors = colors;
}

function addLights() {
  const scene = app.viewer.scene.scene;
  if (scene.userData.lidarLights) return;

  const key = new THREE.DirectionalLight(0xffffff, 1.35);
  key.position.set(-0.45, -0.65, 1.0);          // Potree scenes are Z-up
  const fill = new THREE.DirectionalLight(0x99bbdd, 0.45);
  fill.position.set(0.7, 0.5, 0.35);
  const ambient = new THREE.AmbientLight(0xffffff, 0.42);
  scene.add(key, fill, ambient);
  scene.userData.lidarLights = true;
  // Kept so the shadow system can dim them while the sun light is driving.
  scene.userData.lidarLightRefs = {
    key, fill, ambient,
    baseline: { key: 1.35, fill: 0.45, ambient: 0.42 },
  };
}

/* ── render modes ─────────────────────────────────────────────────────────── */
function applyMode(mode) {
  app.mode = mode;
  const viewer = app.viewer;
  const pc = app.pointcloud;
  if (!pc) return;
  const m = pc.material;

  const showMesh = (mode === 'mesh' || mode === 'both') && !!app.mesh;
  // Never hide the points for a mesh mode that has nothing to show yet.
  const showPoints = mode !== 'mesh' || !app.mesh;

  pc.visible = showPoints;
  if (app.mesh) app.mesh.visible = showMesh;

  if (mode === 'solid' || mode === 'both') {
    // Overlapping paraboloid splats plus eye-dome lighting is what turns a
    // point cloud into something that reads as a continuous solid surface.
    m.pointSizeType = Potree.PointSizeType.ADAPTIVE;
    m.shape = Potree.PointShape.PARABOLOID;
    m.size = DEFAULT_POINT_SIZE;
    viewer.setEDLEnabled(true);
    viewer.setEDLStrength(DEFAULT_EDL_STRENGTH);
    viewer.setEDLRadius(1.4);
  } else if (mode === 'points') {
    m.pointSizeType = Potree.PointSizeType.ADAPTIVE;
    m.shape = Potree.PointShape.SQUARE;
    m.size = Math.min(DEFAULT_POINT_SIZE, 1.0);
    viewer.setEDLEnabled(true);
    viewer.setEDLStrength(Math.min(DEFAULT_EDL_STRENGTH, 0.6));
  }

  if (mode === 'both' && app.mesh) app.mesh.material.opacity = 1.0;

  $('modeSeg').querySelectorAll('button').forEach((b) => {
    b.classList.toggle('active', b.dataset.mode === mode);
  });
}

/* ── controls ─────────────────────────────────────────────────────────────── */
function wireControls() {
  $('modeSeg').addEventListener('click', (ev) => {
    const btn = ev.target.closest('button');
    if (btn && !btn.disabled) applyMode(btn.dataset.mode);
  });

  $('fitBtn').addEventListener('click', () => app.viewer.fitToScreen(0.55));

  $('topBtn').addEventListener('click', () => {
    const pc = app.pointcloud;
    if (!pc) return;
    const box = pc.getBoundingBoxWorld();
    const c = box.getCenter(new THREE.Vector3());
    const size = box.getSize(new THREE.Vector3());
    const h = Math.max(size.x, size.y) * 1.15 + size.z;
    app.viewer.scene.view.position.set(c.x, c.y - 0.001, c.z + h);
    app.viewer.scene.view.lookAt(c.x, c.y, c.z);
  });

  $('sidebarBtn').addEventListener('click', () => {
    document.body.classList.toggle('sidebar-open');
    setTimeout(() => window.dispatchEvent(new Event('resize')), 60);
  });

  $('buildMeshBtn').addEventListener('click', buildMesh);

  if ($('meshElev')) {
    $('meshElev').addEventListener('change', (ev) => {
      if (!app.mesh) return;
      const tint = ev.target.checked;
      const mat = app.mesh.material;
      // NAIP mesh overlay owns the material's colour/map while it's active;
      // don't fight it — un-toggling NAIP first restores this control.
      if (mat.map) return;
      mat.vertexColors = tint;
      mat.color.set(tint ? 0xffffff : MODEL_GREY);
      mat.needsUpdate = true;
    });
  }

  $('clearDropBtn').addEventListener('click', () => {
    if (app.dropped) {
      app.viewer.scene.scene.remove(app.dropped);
      app.dropped = null;
    }
    $('clearDropRow').hidden = true;
    $('hudNote').hidden = true;
    if (app.pointcloud) app.viewer.fitToScreen(0.55);
  });

  // NAIP controls
  if ($('naipDownloadBtn')) {
    $('naipDownloadBtn').addEventListener('click', triggerNaipDownload);
  }
  if ($('naipOverlayBtn')) {
    $('naipOverlayBtn').addEventListener('click', () => {
      app.naipTexture ? removeNaipOverlay() : overlayNaipOnMesh();
    });
  }
  if ($('naipPointsOverlayBtn')) {
    $('naipPointsOverlayBtn').addEventListener('click', togglePointsNaipOverlay);
  }
  if ($('naipPaintBtn')) {
    $('naipPaintBtn').addEventListener('click', applyNaipToPoints);
  }
  if ($('naipOpacity')) {
    $('naipOpacity').addEventListener('input', (ev) => {
      $('naipOpacityVal').textContent = (+ev.target.value).toFixed(2);
      if (app.mesh && app.naipTexture && app.mesh.material.map === app.naipTexture) {
        app.mesh.material.opacity = +ev.target.value;
        app.mesh.material.transparent = app.mesh.material.opacity < 1;
        app.mesh.material.needsUpdate = true;
      }
    });
  }

  // Sun path controls
  if ($('sunToggle')) {
    $('sunToggle').addEventListener('change', (ev) => toggleSunPath(ev.target.checked));
  }
  if ($('sunDate')) {
    $('sunDate').addEventListener('change', () => loadSunPath($('sunDate').value));
  }
  if ($('sunTime')) {
    $('sunTime').addEventListener('input', (ev) => {
      if (app.sun.animating) stopSunAnimation();   // manual drag takes over from autoplay
      updateSunTimeMarker(+ev.target.value);
    });
  }
  if ($('sunPlayBtn')) {
    $('sunPlayBtn').addEventListener('click', () => {
      app.sun.animating ? stopSunAnimation() : startSunAnimation();
    });
  }
  ['sunShowRegion', 'sunShowSelected', 'sunShowSummer', 'sunShowWinter',
   'sunShowEquinox', 'sunShowCompass'].forEach((id) => {
    if ($(id)) $(id).addEventListener('change', renderSunPath);
  });
  if ($('sunShadows')) $('sunShadows').addEventListener('change', (ev) => {
    if (ev.target.checked) { enableSunShadows(); refreshSunLight(); }
    else disableSunShadows();
  });
}

/* ── NAIP overlay ─────────────────────────────────────────────────────────── */

async function checkNaipStatus() {
  if (!jobId) return;
  try {
    const status = await api(`api/jobs/${jobId}/naip`);
    updateNaipUI(status.download || status, status.paint);
  } catch (_) {}
}

function updateNaipUI(dlStatus, paintStatus) {
  const statusEl   = $('naipStatus');
  const dlBtn      = $('naipDownloadBtn');
  const actRow     = $('naipActRow');
  const paintRow   = $('naipPaintRow');
  const overlayBtn = $('naipOverlayBtn');
  const pointsBtn  = $('naipPointsOverlayBtn');
  const paintBtn   = $('naipPaintBtn');
  const opRow      = $('naipOpacityRow');

  if (!dlBtn) return;

  const state = dlStatus?.state || 'none';

  if (state === 'none') {
    statusEl.hidden = true;
    dlBtn.textContent = 'Download NAIP';
    dlBtn.disabled = false;
    actRow.hidden = true;
    paintRow.hidden = true;
    opRow.hidden = true;
  } else if (state === 'queued' || state === 'running') {
    statusEl.textContent = dlStatus.message || 'Downloading…';
    statusEl.hidden = false;
    dlBtn.disabled = true;
    actRow.hidden = true;
    paintRow.hidden = true;
    // Poll until done
    clearTimeout(app.naipPollTimer);
    app.naipPollTimer = setTimeout(checkNaipStatus, 2000);
  } else if (state === 'done') {
    app.naipMeta = dlStatus.meta || null;
    const m = app.naipMeta || {};
    statusEl.textContent = [m.year, m.width && m.height ? `${m.width}×${m.height} px` : null]
      .filter(Boolean).join(' · ');
    statusEl.hidden = false;
    dlBtn.textContent = 'Re-download NAIP';
    dlBtn.disabled = false;
    actRow.hidden = false;
    paintRow.hidden = false;
    overlayBtn.disabled = !app.mesh;
    pointsBtn.disabled = !app.pointcloud;
    paintBtn.disabled = false;
    opRow.hidden = !app.naipTexture;  // show opacity slider once texture is loaded
  } else if (state === 'failed') {
    statusEl.textContent = `Failed: ${dlStatus.message || 'unknown error'}`;
    statusEl.hidden = false;
    dlBtn.textContent = 'Retry NAIP';
    dlBtn.disabled = false;
    actRow.hidden = true;
    paintRow.hidden = true;
    opRow.hidden = true;
  }

  // Handle paint status
  if (paintStatus) {
    const ps = paintStatus.state;
    if (ps === 'queued' || ps === 'running') {
      paintBtn.disabled = true;
      paintBtn.textContent = 'Painting…';
      clearTimeout(app.naipPollTimer);
      app.naipPollTimer = setTimeout(async () => {
        const s2 = await api(`api/jobs/${jobId}/naip`);
        updateNaipUI(s2.download || s2, s2.paint);
        if (s2.paint?.state === 'done') {
          // Reload the point cloud with NAIP colours
          reloadPointCloudNaip(s2.paint.copc || 'points.naip.copc.laz');
        }
      }, 2000);
    } else if (ps === 'done') {
      paintBtn.textContent = 'Re-colour points';
      paintBtn.disabled = false;
    } else if (ps === 'failed') {
      paintBtn.textContent = 'Colour points (retry)';
      paintBtn.disabled = false;
    }
  }
}

async function triggerNaipDownload() {
  const btn = $('naipDownloadBtn');
  btn.disabled = true;
  btn.textContent = 'Downloading…';
  try {
    await api(`api/jobs/${jobId}/naip`, { method: 'POST' });
    setTimeout(checkNaipStatus, 800);
  } catch (err) {
    note(`NAIP download failed: ${err.message}`, true);
    btn.disabled = false;
    btn.textContent = 'Download NAIP';
  }
}

/* Apply NAIP RGB PNG as a texture on the currently loaded mesh.
 *
 * The mesh vertices are stored relative to surface.origin in UTM coordinates.
 * The NAIP bounds (naip_meta.bounds) are in the same UTM CRS.  We compute UV
 * coordinates by projecting each vertex's world XY onto the image plane:
 *   u = (world_x − bounds.minx) / (bounds.maxx − bounds.minx)
 *   v = (world_y − bounds.miny) / (bounds.maxy − bounds.miny)
 * Three.js default flipY=true means v=0 → south, v=1 → north — correct for
 * the rasterio PNG which is stored north-first (row 0 = north).
 */
async function overlayNaipOnMesh() {
  if (!app.mesh || !app.naipMeta) {
    note('Load a mesh first, then overlay NAIP.', true);
    return;
  }

  const btn = $('naipOverlayBtn');
  btn.disabled = true;
  btn.textContent = 'Loading texture…';

  try {
    const texture = await new Promise((resolve, reject) => {
      new THREE.TextureLoader().load(
        `files/${jobId}/naip_rgb.png`,
        resolve,
        undefined,
        (err) => reject(new Error(`Texture load failed: ${err.message || err}`)),
      );
    });
    app.naipTexture = texture;

    const bounds  = app.naipMeta.bounds;
    const surface = app.surfaces[app.meshMethod] || {};
    const origin  = surface.origin || [0, 0, 0];
    const geo     = app.mesh.geometry;
    const pos     = geo.attributes.position;
    const spanX   = bounds.maxx - bounds.minx;
    const spanY   = bounds.maxy - bounds.miny;

    const uvArr = new Float32Array(pos.count * 2);
    for (let i = 0; i < pos.count; i++) {
      const wx = pos.getX(i) + origin[0];
      const wy = pos.getY(i) + origin[1];
      uvArr[i * 2]     = (wx - bounds.minx) / spanX;
      uvArr[i * 2 + 1] = (wy - bounds.miny) / spanY;  // v=0→south, v=1→north
    }
    geo.setAttribute('uv', new THREE.BufferAttribute(uvArr, 2));

    const mat = app.mesh.material;
    mat.map = texture;
    mat.vertexColors = false;
    mat.color.set(0xffffff);
    mat.needsUpdate = true;

    $('naipOpacityRow').hidden = false;

    btn.textContent = 'Remove overlay';
    btn.disabled = false;
    note('NAIP imagery overlaid on mesh. Use the opacity slider to blend.');
  } catch (err) {
    note(`Could not load NAIP texture: ${err.message}`, true);
    btn.textContent = 'Overlay on mesh';
    btn.disabled = false;
  }
}

function removeNaipOverlay() {
  if (!app.mesh) return;
  const mat = app.mesh.material;
  mat.map = null;
  mat.vertexColors = true;
  mat.color.set(0xffffff);
  mat.needsUpdate = true;
  app.naipTexture = null;
  $('naipOpacityRow').hidden = true;
  $('naipOverlayBtn').textContent = 'Overlay on mesh';
}

/* Trigger NAIP point-cloud painting on the backend, then reload. */
async function applyNaipToPoints() {
  const btn = $('naipPaintBtn');
  btn.disabled = true;
  btn.textContent = 'Painting…';
  try {
    await api(`api/jobs/${jobId}/naip/paint`, { method: 'POST' });
    note('Colorizing points with NAIP RGB — this may take a minute…');
    // Poll for completion
    app.naipPollTimer = setTimeout(async () => {
      const s = await api(`api/jobs/${jobId}/naip`);
      updateNaipUI(s.download || s, s.paint);
      if (s.paint?.state === 'done') {
        await reloadPointCloudNaip(s.paint.copc || 'points.naip.copc.laz');
      }
    }, 2500);
  } catch (err) {
    note(`NAIP paint failed: ${err.message}`, true);
    btn.disabled = false;
    btn.textContent = 'Colour points';
  }
}

/* Remove the current point cloud and stream the NAIP-coloured COPC instead.
 * After loading, switch the active attribute to 'rgba' so Potree renders the
 * NAIP colours rather than elevation. */
async function reloadPointCloudNaip(copcName) {
  // The live client-side overlay operates on the *old* pointcloud's nodes;
  // it's about to be replaced with a permanently-baked one, so stop it
  // rather than have it redundantly re-paint the new (already NAIP) cloud.
  if (app.naipPointsEnabled) {
    if (app.naipUpdateListener) {
      app.viewer.removeEventListener('update', app.naipUpdateListener);
      app.naipUpdateListener = null;
    }
    app.naipPointsEnabled = false;
    if ($('naipPointsOverlayBtn')) $('naipPointsOverlayBtn').textContent = 'Overlay on points';
  }

  if (app.pointcloud) {
    const idx = app.viewer.scene.pointclouds.indexOf(app.pointcloud);
    if (idx > -1) app.viewer.scene.pointclouds.splice(idx, 1);
    app.viewer.scene.scene.remove(app.pointcloud);
    app.pointcloud = null;
  }

  $('loading').classList.remove('hidden');
  $('loadingText').textContent = 'Loading NAIP-coloured point cloud…';

  const url = new URL(`files/${jobId}/${copcName}`, document.baseURI).href;
  await new Promise((resolve) => {
    Potree.loadPointCloud(url, 'naip-coloured', (e) => {
      const pc = e.pointcloud;
      app.pointcloud = pc;
      app.viewer.scene.addPointCloud(pc);

      const m = pc.material;
      // Use NAIP RGB colours, not elevation gradient
      m.activeAttributeName = 'rgba';
      m.elevationRange = app.zRange;
      m.gradient = Potree.Gradients.SPECTRAL;

      applyMode(app.mode);
      app.viewer.fitToScreen(0.55);
      $('loading').classList.add('hidden');
      note('Point cloud now coloured by NAIP imagery.');
      if ($('naipPointsOverlayBtn')) $('naipPointsOverlayBtn').disabled = false;
      resolve();
    });
  });
}

/* ── NAIP live overlay on the LiDAR points ────────────────────────────────
 * Unlike "Bake into LAZ" (backend PDAL colorization → new COPC), this samples
 * the already-downloaded NAIP PNG on the CPU and writes straight into each
 * loaded octree node's "rgba" colour buffer — instant, and no server round
 * trip. New nodes stream in as the user pans/zooms, so a `viewer` 'update'
 * listener colours each newly-visible node the first time it appears. */

async function ensureNaipCanvasSampler() {
  if (app.naipCanvasSampler) return app.naipCanvasSampler;
  if (!app.naipMeta) throw new Error('NAIP imagery has not been downloaded for this job yet.');

  const img = await new Promise((resolve, reject) => {
    const im = new Image();
    im.onload = () => resolve(im);
    im.onerror = () => reject(new Error('Failed to load NAIP texture image'));
    im.src = `files/${jobId}/naip_rgb.png`;
  });

  const canvas = document.createElement('canvas');
  canvas.width = img.naturalWidth;
  canvas.height = img.naturalHeight;
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  ctx.drawImage(img, 0, 0);
  const { width, height } = canvas;
  const data = ctx.getImageData(0, 0, width, height).data;

  const bounds = app.naipMeta.bounds;
  const spanX = bounds.maxx - bounds.minx;
  const spanY = bounds.maxy - bounds.miny;

  app.naipCanvasSampler = (worldX, worldY) => {
    const u = (worldX - bounds.minx) / spanX;
    const v = (worldY - bounds.miny) / spanY;
    // row 0 = north in the source raster (rasterio convention) — see the
    // matching comment in overlayNaipOnMesh().
    const col = Math.min(width - 1, Math.max(0, Math.round(u * (width - 1))));
    const row = Math.min(height - 1, Math.max(0, Math.round((1 - v) * (height - 1))));
    const idx = (row * width + col) * 4;
    return [data[idx], data[idx + 1], data[idx + 2]];
  };
  return app.naipCanvasSampler;
}

/* Colour every currently-visible-but-not-yet-coloured octree node. Cheap to
 * call every frame: already-coloured nodes are skipped via naipColoredGeoms,
 * so the per-point loop only runs for nodes that just streamed in. */
function colorizeVisibleNodesWithNaip() {
  if (!app.pointcloud || !app.naipCanvasSampler) return;
  const v = new THREE.Vector3();

  for (const node of app.pointcloud.visibleNodes) {
    const geom = node.geometryNode && node.geometryNode.geometry;
    if (!geom || naipColoredGeoms.has(geom)) continue;

    const posAttr = geom.attributes.position;
    const colorAttr = geom.attributes.rgba || geom.attributes.color;
    if (!posAttr || !colorAttr) continue;

    if (!naipOriginalColors.has(geom)) {
      naipOriginalColors.set(geom, colorAttr.array.slice());
    }

    for (let i = 0; i < posAttr.count; i++) {
      v.set(posAttr.getX(i), posAttr.getY(i), posAttr.getZ(i));
      v.applyMatrix4(node.sceneNode.matrixWorld);  // node-local -> real-world UTM
      const [r, g, b] = app.naipCanvasSampler(v.x, v.y);
      const off = i * colorAttr.itemSize;
      colorAttr.array[off] = r;
      colorAttr.array[off + 1] = g;
      colorAttr.array[off + 2] = b;
      if (colorAttr.itemSize > 3) colorAttr.array[off + 3] = 255;
    }
    colorAttr.needsUpdate = true;
    naipColoredGeoms.add(geom);
  }
}

/* Restore whatever colours (survey RGB, or empty) each currently-visible
 * node had before we overwrote them. */
function restoreOriginalPointColors() {
  if (!app.pointcloud) return;
  for (const node of app.pointcloud.visibleNodes) {
    const geom = node.geometryNode && node.geometryNode.geometry;
    if (!geom || !naipColoredGeoms.has(geom)) continue;
    const original = naipOriginalColors.get(geom);
    const colorAttr = geom.attributes.rgba || geom.attributes.color;
    if (original && colorAttr) {
      colorAttr.array.set(original);
      colorAttr.needsUpdate = true;
    }
    naipColoredGeoms.delete(geom);
  }
}

async function togglePointsNaipOverlay() {
  const btn = $('naipPointsOverlayBtn');

  if (app.naipPointsEnabled) {
    app.naipPointsEnabled = false;
    if (app.naipUpdateListener) {
      app.viewer.removeEventListener('update', app.naipUpdateListener);
      app.naipUpdateListener = null;
    }
    restoreOriginalPointColors();
    if (app.pointcloud) app.pointcloud.material.activeAttributeName = 'elevation';
    btn.textContent = 'Overlay on points';
    return;
  }

  if (!app.pointcloud || !app.naipMeta) {
    note('Download NAIP first, then overlay it on the points.', true);
    return;
  }

  btn.disabled = true;
  btn.textContent = 'Loading texture…';
  try {
    await ensureNaipCanvasSampler();
    app.naipPointsEnabled = true;
    app.pointcloud.material.activeAttributeName = 'rgba';
    colorizeVisibleNodesWithNaip();               // colour what's visible right now
    app.naipUpdateListener = () => colorizeVisibleNodesWithNaip();
    app.viewer.addEventListener('update', app.naipUpdateListener);
    btn.textContent = 'Remove points overlay';
    note('LiDAR points coloured with NAIP imagery — colours fill in as you pan/zoom.');
  } catch (err) {
    note(`Could not overlay NAIP on points: ${err.message}`, true);
    btn.textContent = 'Overlay on points';
  } finally {
    btn.disabled = false;
  }
}

/* ── Sun path overlay ─────────────────────────────────────────────────────────
 * Draws the sun's path as arcs around the model using solar geometry from
 * /api/jobs/{id}/solar (NREL SPA, cross-checked against the NOAA solar
 * calculator — see backend/solar.py). Positions are relative directions from
 * the scene's own center, so no absolute UTM coordinates are needed here:
 * +X = east, +Y = north, +Z = up, matching the convention this codebase
 * already uses everywhere else (mesh/point cloud are placed directly in
 * their UTM frame). This ignores the small grid-vs-true-north convergence
 * angle within a UTM zone — fine for a visual diagram, not survey-grade. */

const SUN_ARC_COLORS = {
  summer_solstice: 0xffb703,
  winter_solstice: 0x4cc2ff,
  spring_equinox:  0x8b98a5,
  fall_equinox:    0x8b98a5,
};

const SUN_REF_CHECKBOX = {
  summer_solstice: 'sunShowSummer',
  winter_solstice: 'sunShowWinter',
  spring_equinox:  'sunShowEquinox',
  fall_equinox:    'sunShowEquinox',
};

function todayIso() {
  return new Date().toISOString().slice(0, 10);
}

function hourToHHMM(hour) {
  const h = Math.floor(hour) % 24;
  const m = Math.round((hour - Math.floor(hour)) * 60);
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`;
}

function initSunPanel() {
  const iso = todayIso();
  if ($('sunDate')) $('sunDate').value = iso;
  app.sun.date = iso;
}

async function loadSunPath(dateStr) {
  if (!jobId) return;
  const statusEl = $('sunStatus');
  statusEl.hidden = false;
  statusEl.classList.remove('error');
  statusEl.textContent = 'Computing sun path…';
  try {
    const q = dateStr ? `?date=${encodeURIComponent(dateStr)}` : '';
    const data = await api(`api/jobs/${jobId}/solar${q}`);
    app.sun.data = data;
    app.sun.date = data.selected_day.date;
    statusEl.hidden = true;
    renderSunPath();
    startSunRefresh();
  } catch (err) {
    statusEl.hidden = false;
    statusEl.classList.add('error');
    statusEl.textContent = `Sun path failed: ${err.message}`;
  }
}

function toggleSunPath(on) {
  app.sun.enabled = on;
  $('sunBody').hidden = !on;
  if (on) {
    if (!app.sun.data) loadSunPath($('sunDate').value || todayIso());
    else { renderSunPath(); startSunRefresh(); }
  } else {
    if (app.sun.group) {
      app.viewer.scene.scene.remove(app.sun.group);
      app.sun.group = null;
    }
    stopSunRefresh();
    stopSunAnimation();
    disableSunShadows();
  }
}

// Horizontal reach relative to the footprint's half-diagonal: >1 pushes the
// arcs clearly outside the model instead of just touching its corners.
// Vertical rise is flattened separately (HEIGHT_SCALE) so a high midday sun
// doesn't tower far above the model even though the arcs sit outside it.
const SUN_DOME_RADIUS_SCALE = 1.35;
const SUN_DOME_HEIGHT_SCALE = 0.4125;   // 0.55, lowered by another 1/4

/* Size the sun-path dome relative to the model's own footprint — prefer the
 * mesh (that's what the overlay is meant to cover) and fall back to the
 * point cloud if no mesh is built yet. Centered at ground level (box.min.z),
 * not the vertical midpoint, so the compass ring sits on the ground and
 * arcs rise from there instead of slicing through the model. */
function sceneCenterAndRadius() {
  const box = new THREE.Box3();
  let has = false;
  if (app.mesh) { box.expandByObject(app.mesh); has = true; }
  else if (app.pointcloud) { box.union(app.pointcloud.getBoundingBoxWorld()); has = true; }
  if (!has || box.isEmpty()) return { center: new THREE.Vector3(), radius: 15 };

  const center = new THREE.Vector3(
    (box.min.x + box.max.x) / 2, (box.min.y + box.max.y) / 2, box.min.z);
  const size = box.getSize(new THREE.Vector3());
  // Half-diagonal of the footprint (the smallest circle touching every
  // corner), then scaled up so the arcs clear the model entirely.
  const footprintRadius = Math.sqrt(size.x * size.x + size.y * size.y) / 2;
  const radius = Math.max(footprintRadius * SUN_DOME_RADIUS_SCALE, 5);
  return { center, radius };
}

function azAltToPoint(center, radius, azimuthDeg, altitudeDeg) {
  const az = azimuthDeg * Math.PI / 180;
  const alt = altitudeDeg * Math.PI / 180;
  const dx = Math.cos(alt) * Math.sin(az);   // east
  const dy = Math.cos(alt) * Math.cos(az);   // north
  const dz = Math.sin(alt) * SUN_DOME_HEIGHT_SCALE;  // up, flattened
  return new THREE.Vector3(
    center.x + dx * radius, center.y + dy * radius, center.z + dz * radius);
}

function buildArcLine(points, colorHex, center, radius) {
  const verts = points.map((p) => azAltToPoint(center, radius, p.azimuth, p.altitude));
  const geom = new THREE.BufferGeometry().setFromPoints(verts);
  const mat = new THREE.LineBasicMaterial({ color: colorHex });
  return new THREE.Line(geom, mat);
}

/* Radial-gradient texture for the sun's glow sprites — built once and
 * cached. A sphere "halo" reads as a flat blob from most angles; a sprite
 * billboards to face the camera every frame, which is what actually makes
 * additive-blended glow look like light bleeding outward instead of just a
 * bigger ball. */
let _sunGlowTexture = null;
function getSunGlowTexture() {
  if (_sunGlowTexture) return _sunGlowTexture;
  const size = 128;
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext('2d');
  const g = ctx.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
  g.addColorStop(0.00, 'rgba(255,255,255,1)');
  g.addColorStop(0.20, 'rgba(255,250,220,0.95)');
  g.addColorStop(0.45, 'rgba(255,220,120,0.45)');
  g.addColorStop(1.00, 'rgba(255,200,80,0)');
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, size, size);
  _sunGlowTexture = new THREE.CanvasTexture(canvas);
  return _sunGlowTexture;
}

/* A lit, shaded 3D ball (MeshStandardMaterial + emissive) for the sun disk
 * itself, plus two layered glow sprites (radial-gradient, additive-blended,
 * always camera-facing) — together this reads as an actual shining sun
 * rather than a flat coloured dot. The core needs real scene lighting to
 * show sphere shading — addLights() (idempotent) runs before this in
 * renderSunPath(). */
function buildGlowMarker(position, coreRadius, colorHex) {
  const group = new THREE.Group();
  const glowTex = getSunGlowTexture();

  group.add(new THREE.Mesh(
    new THREE.SphereGeometry(coreRadius, 24, 24),
    new THREE.MeshStandardMaterial({
      color: colorHex, emissive: colorHex, emissiveIntensity: 1.2,
      roughness: 0.25, metalness: 0.05,
    })));

  const outerGlow = new THREE.Sprite(new THREE.SpriteMaterial({
    map: glowTex, color: 0xffcc66, transparent: true, opacity: 0.85,
    blending: THREE.AdditiveBlending, depthWrite: false,
  }));
  outerGlow.scale.setScalar(coreRadius * 7.5);
  group.add(outerGlow);

  const innerGlow = new THREE.Sprite(new THREE.SpriteMaterial({
    map: glowTex, color: 0xffffff, transparent: true, opacity: 0.9,
    blending: THREE.AdditiveBlending, depthWrite: false,
  }));
  innerGlow.scale.setScalar(coreRadius * 3.2);
  group.add(innerGlow);

  group.position.copy(position);
  return group;
}

/* Small dots at each whole hour along the selected day's arc (server samples
 * every 10 minutes, so exact :00 samples are always present). */
function buildHourTicks(points, center, radius) {
  const group = new THREE.Group();
  const geom = new THREE.SphereGeometry(Math.max(radius * 0.012, 0.15), 12, 12);
  const mat = new THREE.MeshStandardMaterial({
    color: 0xffe9a8, emissive: 0xffe9a8, emissiveIntensity: 0.3, roughness: 0.6,
  });
  for (const p of points) {
    if (Math.abs(p.hour - Math.round(p.hour)) > 1e-6) continue;
    const dot = new THREE.Mesh(geom, mat);
    dot.position.copy(azAltToPoint(center, radius, p.azimuth, p.altitude));
    group.add(dot);
  }
  return group;
}

// N/E/S/W label textures — bold 18px text baked into a small canvas, cached
// per letter (white; tinted per-direction via the sprite material's color).
const _compassLabelTextures = {};
function getCompassLabelTexture(text) {
  if (_compassLabelTextures[text]) return _compassLabelTextures[text];
  const size = 64;
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext('2d');
  ctx.font = 'bold 18px -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillStyle = '#ffffff';
  ctx.fillText(text, size / 2, size / 2 + 1);
  const tex = new THREE.CanvasTexture(canvas);
  _compassLabelTextures[text] = tex;
  return tex;
}

/* Ground-level ring + N/E/S/W tick marks and labels (north highlighted), for
 * orientation. Labels are camera-facing sprites, bold 18px text. */
function buildCompassRing(center, radius) {
  const group = new THREE.Group();
  const segments = 64;
  const ringPts = [];
  for (let i = 0; i <= segments; i++) {
    const az = (i / segments) * Math.PI * 2;
    ringPts.push(new THREE.Vector3(
      center.x + Math.sin(az) * radius, center.y + Math.cos(az) * radius, center.z));
  }
  group.add(new THREE.Line(
    new THREE.BufferGeometry().setFromPoints(ringPts),
    new THREE.LineBasicMaterial({ color: 0x3a4552 })));

  const dirs = [
    { az: 0, color: 0xff5566, label: 'N' }, { az: 90, color: 0x8b98a5, label: 'E' },
    { az: 180, color: 0x8b98a5, label: 'S' }, { az: 270, color: 0x8b98a5, label: 'W' },
  ];  // north highlighted
  for (const d of dirs) {
    const rad = d.az * Math.PI / 180;
    const inner = new THREE.Vector3(
      center.x + Math.sin(rad) * radius * 0.92, center.y + Math.cos(rad) * radius * 0.92, center.z);
    const outer = new THREE.Vector3(
      center.x + Math.sin(rad) * radius * 1.06, center.y + Math.cos(rad) * radius * 1.06, center.z);
    group.add(new THREE.Line(
      new THREE.BufferGeometry().setFromPoints([inner, outer]),
      new THREE.LineBasicMaterial({ color: d.color })));

    const label = new THREE.Sprite(new THREE.SpriteMaterial({
      map: getCompassLabelTexture(d.label), color: d.color,
      transparent: true, depthWrite: false,
    }));
    label.position.set(
      center.x + Math.sin(rad) * radius * 1.18, center.y + Math.cos(rad) * radius * 1.18, center.z);
    label.scale.setScalar(Math.max(radius * 0.22, 1.2));
    group.add(label);
  }
  return group;
}

/* Resample a sunrise→sunset arc to exactly n points by index fraction, so two
 * arcs of different day-length can be paired vertex-for-vertex into a surface. */
function resampleArc(points, n) {
  if (points.length <= 1) return points.slice();
  const out = [];
  const last = points.length - 1;
  for (let i = 0; i < n; i++) {
    const f = (i / (n - 1)) * last;
    const lo = Math.floor(f), hi = Math.min(lo + 1, last), t = f - lo;
    out.push({
      azimuth:  points[lo].azimuth  + t * (points[hi].azimuth  - points[lo].azimuth),
      altitude: points[lo].altitude + t * (points[hi].altitude - points[lo].altitude),
    });
  }
  return out;
}

/* The year's sun-path envelope: the translucent surface swept between the
 * summer-solstice arc (upper bound) and the winter-solstice arc (lower bound).
 * Corresponding fractional points along each arc are paired into a triangle
 * strip, so the fill spans exactly the region the sun can ever occupy. */
function buildYearRegion(summerArc, winterArc, center, radius) {
  if (!summerArc?.points?.length || !winterArc?.points?.length) return null;
  const N = 64;
  const s = resampleArc(summerArc.points, N);
  const w = resampleArc(winterArc.points, N);
  const verts = [];
  for (let i = 0; i < N; i++) {
    const ps = azAltToPoint(center, radius, s[i].azimuth, s[i].altitude);
    const pw = azAltToPoint(center, radius, w[i].azimuth, w[i].altitude);
    verts.push(ps, pw);
  }
  const pos = [];
  for (let i = 0; i < N - 1; i++) {
    const s0 = verts[i * 2], w0 = verts[i * 2 + 1];
    const s1 = verts[i * 2 + 2], w1 = verts[i * 2 + 3];
    pos.push(s0.x, s0.y, s0.z, w0.x, w0.y, w0.z, s1.x, s1.y, s1.z);
    pos.push(w0.x, w0.y, w0.z, w1.x, w1.y, w1.z, s1.x, s1.y, s1.z);
  }
  const geom = new THREE.BufferGeometry();
  geom.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  geom.computeVertexNormals();
  const mat = new THREE.MeshBasicMaterial({
    color: 0xfff2a8, transparent: true, opacity: 0.22,
    side: THREE.DoubleSide, depthWrite: false,
  });
  const mesh = new THREE.Mesh(geom, mat);
  mesh.renderOrder = -1;                 // behind the arcs/markers
  return mesh;
}

/* The selected day drawn as a thick glowing tube (WebGL ignores line width, so
 * a thin THREE.Line can't read as "highlighted" — a tube can). */
function buildDayPathTube(points, center, radius, colorHex) {
  const pts = points.map((p) => azAltToPoint(center, radius, p.azimuth, p.altitude));
  if (pts.length < 2) return null;
  const curve = new THREE.CatmullRomCurve3(pts);
  const geom = new THREE.TubeGeometry(curve, Math.max(pts.length * 2, 32),
    Math.max(radius * 0.002, 0.027), 8, false);   // 3× thinner than before
  const mat = new THREE.MeshStandardMaterial({
    color: colorHex, emissive: colorHex, emissiveIntensity: 0.9,
    roughness: 0.4, metalness: 0.0,
  });
  return new THREE.Mesh(geom, mat);
}

function renderSunPath() {
  if (!app.sun.enabled || !app.sun.data) return;
  if (app.sun.group) {
    app.viewer.scene.scene.remove(app.sun.group);
    app.sun.group = null;
  }

  addLights();   // idempotent — the sun markers need real lighting to read as 3D balls

  const { center, radius } = sceneCenterAndRadius();
  const group = new THREE.Group();
  const data = app.sun.data;

  // Year region envelope (summer ↔ winter solstice), translucent yellow.
  if ($('sunShowRegion') && $('sunShowRegion').checked) {
    const region = buildYearRegion(
      (data.reference_arcs || {}).summer_solstice,
      (data.reference_arcs || {}).winter_solstice, center, radius);
    if (region) group.add(region);
  }

  if ($('sunShowCompass').checked) group.add(buildCompassRing(center, radius));

  for (const [key, arc] of Object.entries(data.reference_arcs || {})) {
    const cb = $(SUN_REF_CHECKBOX[key]);
    if ((cb && !cb.checked) || !arc.points || !arc.points.length) continue;
    group.add(buildArcLine(arc.points, SUN_ARC_COLORS[key] || 0x8b98a5, center, radius));
  }

  if ($('sunShowSelected').checked && data.selected_day && data.selected_day.points.length) {
    // Highlighted: thick glowing tube instead of a hairline.
    const tube = buildDayPathTube(data.selected_day.points, center, radius, 0xffd166);
    if (tube) group.add(tube); else
      group.add(buildArcLine(data.selected_day.points, 0xffd166, center, radius));
    group.add(buildHourTicks(data.selected_day.points, center, radius));
  }

  // Current real-world sun position (only present when the selected day is
  // today) — a small, dim dot for reference. It no longer "shines"; the
  // shining sun follows the time slider instead (see below).
  if (data.current) {
    const pos = azAltToPoint(center, radius, data.current.azimuth, data.current.altitude);
    const dot = new THREE.Mesh(
      new THREE.SphereGeometry(Math.max(radius * 0.012, 0.2), 16, 16),
      new THREE.MeshStandardMaterial({
        color: 0xfff2c0, emissive: 0xfff2c0, emissiveIntensity: 0.25, roughness: 0.6,
      }));
    dot.position.copy(pos);
    group.add(dot);
  }

  // The shining sun sits at the time-slider position on the selected day, so it
  // moves as the slider (or Play) sweeps. Half the previous ball size.
  const selMarker = buildGlowMarker(center, Math.max(radius * 0.01665, 0.265), 0xffffee);
  group.add(selMarker);
  app.sun.markerSelected = selMarker;
  app.sun.center = center;
  app.sun.radius = radius;

  app.viewer.scene.scene.add(group);
  app.sun.group = group;

  // Shadows: turn on the sun-driven light (if enabled) now that center/radius
  // and the mesh are known, then position it at the current slider hour.
  if ($('sunShadows') && $('sunShadows').checked) enableSunShadows();
  else disableSunShadows();

  updateSunTimeMarker(+($('sunTime').value || 12));
}

/* Interpolate the selected day's arc at a decimal local hour, moving the
 * time-slider marker (hidden if the sun is below the horizon at that hour). */
function updateSunTimeMarker(hour) {
  if ($('sunTimeVal')) $('sunTimeVal').textContent = hourToHHMM(hour);
  if (!app.sun.markerSelected || !app.sun.data || !app.sun.data.selected_day) return;

  const pts = app.sun.data.selected_day.points;
  if (!pts.length || hour < pts[0].hour || hour > pts[pts.length - 1].hour) {
    if (app.sun.markerSelected) app.sun.markerSelected.visible = false;
    if (app.sun.light) app.sun.light.intensity = 0;   // sun down → no shadows
    return;
  }

  let lo = pts[0], hi = pts[pts.length - 1];
  for (let i = 0; i < pts.length - 1; i++) {
    if (pts[i].hour <= hour && pts[i + 1].hour >= hour) { lo = pts[i]; hi = pts[i + 1]; break; }
  }
  const span = hi.hour - lo.hour || 1e-6;
  const t = (hour - lo.hour) / span;
  const az = lo.azimuth + t * (hi.azimuth - lo.azimuth);
  const alt = lo.altitude + t * (hi.altitude - lo.altitude);

  app.sun.markerSelected.visible = true;
  app.sun.markerSelected.position.copy(azAltToPoint(app.sun.center, app.sun.radius, az, alt));

  // Drive the shadow-casting light with the true sun direction for this hour.
  updateSunLight(az, alt);
}

/* Refresh every 5 minutes so the "current sun position" marker stays live —
 * only while the panel is shown and the selected day is today. */
function startSunRefresh() {
  stopSunRefresh();
  if (!app.sun.enabled || app.sun.date !== todayIso()) return;
  app.sun.refreshTimer = setInterval(() => loadSunPath(app.sun.date), 5 * 60 * 1000);
}

function stopSunRefresh() {
  clearInterval(app.sun.refreshTimer);
  app.sun.refreshTimer = null;
}

/* Sweep the time slider from 8am to 9pm on a loop, driven by the viewer's own
 * per-frame 'update' event (same hook the NAIP points overlay uses) so it's
 * synced to the render loop rather than a separate timer. */
const SUN_PLAY_START_HOUR = 8;
const SUN_PLAY_END_HOUR = 21;
const SUN_PLAY_DURATION_MS = 16000;   // one full 8am-9pm sweep, real time

function startSunAnimation() {
  if (app.sun.animating) return;
  app.sun.animating = true;
  if ($('sunPlayBtn')) $('sunPlayBtn').textContent = '⏸ Pause';

  const startTime = performance.now();
  app.sun.animListener = () => {
    const elapsed = performance.now() - startTime;
    const t = (elapsed % SUN_PLAY_DURATION_MS) / SUN_PLAY_DURATION_MS;
    const hour = SUN_PLAY_START_HOUR + t * (SUN_PLAY_END_HOUR - SUN_PLAY_START_HOUR);
    if ($('sunTime')) $('sunTime').value = hour;
    updateSunTimeMarker(hour);
  };
  app.viewer.addEventListener('update', app.sun.animListener);
}

function stopSunAnimation() {
  app.sun.animating = false;
  if (app.sun.animListener) {
    app.viewer.removeEventListener('update', app.sun.animListener);
    app.sun.animListener = null;
  }
  if ($('sunPlayBtn')) $('sunPlayBtn').textContent = '▶ Play 8am–9pm';
}

/* ── Sun-driven shadows ───────────────────────────────────────────────────────
 * A single shadow-casting DirectionalLight placed at the true (un-flattened)
 * sun direction. The mesh casts and receives; moving the time slider repositions
 * the light, so the shadows sweep across the scene exactly as the sun moves.
 * The fixed fill lights are dimmed while it's active so the shadows read. */
function enableSunShadows() {
  const r = app.viewer.renderer;
  if (r && r.shadowMap) {
    r.shadowMap.enabled = true;
    r.shadowMap.type = THREE.PCFSoftShadowMap;
    r.shadowMap.needsUpdate = true;
  }
  addLights();
  const scene = app.viewer.scene.scene;

  if (!app.sun.light) {
    const light = new THREE.DirectionalLight(0xfff4e0, 2.4);
    light.castShadow = true;
    light.shadow.mapSize.set(2048, 2048);
    light.shadow.bias = -0.0006;
    light.target.position.set(0, 0, 0);
    scene.add(light, light.target);
    app.sun.light = light;
  }
  app.sun.light.visible = true;

  // White-model shadow balance: enough ambient that shadowed grey reads as a
  // mid-grey (not black), while the sun light lifts lit surfaces to near-white.
  const L = scene.userData.lidarLightRefs;
  if (L) { L.key.intensity = 0.0; L.fill.intensity = 0.05; L.ambient.intensity = 0.62; }

  setMeshShadow(true);
}

function disableSunShadows() {
  if (app.sun.light) app.sun.light.visible = false;
  const scene = app.viewer.scene.scene;
  const L = scene.userData.lidarLightRefs;
  if (L) {
    L.key.intensity = L.baseline.key;
    L.fill.intensity = L.baseline.fill;
    L.ambient.intensity = L.baseline.ambient;
  }
  const r = app.viewer.renderer;
  if (r && r.shadowMap) r.shadowMap.enabled = false;
}

function setMeshShadow(on) {
  if (!app.mesh) return;
  app.mesh.traverse((o) => {
    if (o.isMesh) { o.castShadow = on; o.receiveShadow = on; }
  });
}

/* Point the sun light along the real sun direction for az/alt (degrees). Uses
 * true altitude — NOT the flattened dome height — so shadow lengths are
 * physically correct. Sun below the horizon → light off (no shadows at night). */
function updateSunLight(azimuthDeg, altitudeDeg) {
  const light = app.sun.light;
  if (!light || !light.visible) return;
  const c = app.sun.center || new THREE.Vector3();
  const R = app.sun.radius || 30;

  if (altitudeDeg <= 0.5) { light.intensity = 0; return; }
  const az = azimuthDeg * Math.PI / 180, alt = altitudeDeg * Math.PI / 180;
  const dir = new THREE.Vector3(
    Math.cos(alt) * Math.sin(az), Math.cos(alt) * Math.cos(az), Math.sin(alt));
  light.position.copy(c).addScaledVector(dir, R * 3);
  light.target.position.copy(c);
  light.target.updateMatrixWorld();
  light.intensity = 0.7 + 0.95 * Math.sin(alt);  // lit ≈ near-white; ambient sets grey shadow

  // Ortho shadow frustum sized to the scene (recomputed as the scene/radius may change).
  const cam = light.shadow.camera;
  cam.left = -R * 1.4; cam.right = R * 1.4;
  cam.top = R * 1.4; cam.bottom = -R * 1.4;
  cam.near = 0.1; cam.far = R * 8;
  cam.updateProjectionMatrix();
}

/* Re-point the sun light at whatever hour the time slider currently shows. */
function refreshSunLight() {
  if (!$('sunShadows') || !$('sunShadows').checked) return;
  updateSunTimeMarker(+($('sunTime').value || 12));
}

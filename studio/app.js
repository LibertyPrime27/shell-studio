import * as THREE from 'three';
import { OrbitControls } from 'three/addons/OrbitControls.js';

// ------------------------------------------------------------------ state
const VIEWS = ['top', 'front', 'back', 'left', 'right', 'bottom'];
const VIEW_D = { top: [0, 0, -1], bottom: [0, 0, 1], front: [0, 1, 0], back: [0, -1, 0], left: [1, 0, 0], right: [-1, 0, 0] };
const REF_W = 100;
const MAX_SLOTS = 16;
const $ = (id) => document.getElementById(id);
let slots = [];
let project = { decals: [], base_color: null, export_path: '', orient: [] };
let settings = { hole_mode: 'cut', clearance: 1.0, rim_mode: 'around', layer_height: 0.2, default_depth: 0.6, ask_finish: true, default_finish: 'inlay', printer: 'anycubic' };
let library = [];
let viewInfo = {};
let shapes = {};
let lastShapes = {};           // decal id -> last good shapes (shown while new ones load)
let checks = {};
let selIds = new Set();        // selected designs
let primaryId = null;          // the one the properties panel edits
let hasModel = false;
let modelCenter = new THREE.Vector3();
let modelSize = 100;
let faceView = 'top';
let tool = 'select';
let paintColor = null;
let brushSize = 2.0;

// ------------------------------------------------------------------ helpers
async function api(path, body, raw) {
  const opt = body === undefined ? {} : { method: 'POST', body: raw ? body : JSON.stringify(body),
    headers: raw ? {} : { 'Content-Type': 'application/json' } };
  const r = await fetch(path, opt);
  const ct = r.headers.get('Content-Type') || '';
  if (ct.includes('octet-stream')) return r.arrayBuffer();
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
function status(msg, err = false) { const s = $('status'); s.textContent = msg; s.classList.toggle('err', err); }
let busyN = 0;
function busy(on) { busyN += on ? 1 : -1; $('busy').hidden = busyN <= 0; }
async function guarded(fn, label) {
  busy(true);
  try { return await fn(); }
  catch (e) { status((label ? label + ': ' : '') + e.message, true); console.error(e); }
  finally { busy(false); }
}
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const layersOf = (mm) => Math.max(1, Math.round(mm / (settings.layer_height || 0.2)));
const wallsOn = () => !!settings.hole_walls || settings.rim_mode === 'inside';
const stem = (p) => String(p || 'design').split(/[\\/]/).pop().replace(/\.[^.]+$/, '');
const newId = () => 'd' + Math.random().toString(36).slice(2, 9);
function slotLabel(i) {
  const unit = Math.floor(i / 4) + 1, pos = i % 4 + 1;
  if (settings.printer === 'bambu') return `AMS ${unit}·${pos}`;
  if (settings.printer === 'anycubic') return `ACE ${unit}·${pos}`;
  return `#${i + 1}`;
}
const slotName = (i) => `${i + 1} · ${slots[i] ? slots[i][0] : ''} (${slotLabel(i)})`;
function slotOf(hex) {
  const rgb = (h) => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16));
  const a = rgb(String(hex).toUpperCase()); let best = 0, bd = 1e9;
  slots.forEach((s, i) => { const b = rgb(s[1]); const dd = (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2; if (dd < bd) { bd = dd; best = i; } });
  return best;
}
const snap = (hex) => slots[slotOf(hex)][1];
const isSlot = (hex) => slots.some(s => s[1].toUpperCase() === String(hex).toUpperCase());
const baseColor = () => project.base_color || slots[slots.length - 1][1];
function accentColor() { const s = slots.find(s => s[1].toUpperCase() !== baseColor().toUpperCase()); return s ? s[1] : slots[0][1]; }
function shade(hex, k) { const c = new THREE.Color(hex); c.multiplyScalar(k); return '#' + c.getHexString(); }
function lighten(hex, k) { const c = new THREE.Color(hex); c.lerp(new THREE.Color(1, 1, 1), k); return '#' + c.getHexString(); }
function slotOptions(sel, cur) {
  sel.innerHTML = '';
  slots.forEach((s, i) => { const o = document.createElement('option'); o.value = s[1]; o.textContent = slotName(i); if (cur && s[1].toUpperCase() === cur.toUpperCase()) o.selected = true; sel.appendChild(o); });
}
const swatch = (c) => `<span class="sw" style="background:${c}"></span>`;
function rawColor(hex) {   // filament color as shown on screen (the renderer writes colors without conversion)
  const n = parseInt(hex.slice(1), 16);
  return new THREE.Color().setRGB(((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255, THREE.LinearSRGBColorSpace);
}
function toLab(hex) {   // sRGB hex -> CIE Lab (for color distances that match what the eye sees)
  const v = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255).map(c => (c > 0.04045 ? ((c + 0.055) / 1.055) ** 2.4 : c / 12.92));
  const [r, g, b] = v;
  const f = (t) => (t > 0.008856 ? Math.cbrt(t) : 7.787 * t + 16 / 116);
  const x = f((r * 0.4124 + g * 0.3576 + b * 0.1805) / 0.95047), y = f(r * 0.2126 + g * 0.7152 + b * 0.0722), z = f((r * 0.0193 + g * 0.1192 + b * 0.9505) / 1.08883);
  return [116 * y - 16, 500 * (x - y), 200 * (y - z)];
}
const labDist = (a, b) => { const p = toLab(a), q = toLab(b); return Math.hypot(p[0] - q[0], p[1] - q[1], p[2] - q[2]); };
function matchColors(colors) {   // each file color -> a filament slot; different colors get different slots when possible
  const out = {}, usedSlots = new Set(), pairs = [];
  colors.forEach(c => slots.forEach((s, i) => pairs.push([labDist(c, s[1]), c, i])));
  pairs.sort((a, b) => a[0] - b[0]);
  for (const [, c, i] of pairs) if (!(c in out) && !usedSlots.has(i)) { out[c] = slots[i][1]; usedSlots.add(i); }
  for (const c of colors) if (!(c in out)) out[c] = snap(c);   // more colors than slots: share the nearest
  return out;
}
function recolorSvg(svg, map) { return svg.replace(/fill="(#[0-9a-fA-F]{6})"/g, (m, c) => `fill="${map[c.toUpperCase()] || c}"`); }
const colorName = (hex) => {
  const names = { red: '#E02020', orange: '#F08020', yellow: '#F0D020', green: '#20A040', cyan: '#20C0E0', blue: '#2050E0', purple: '#8030C0', pink: '#F070B0', white: '#FFFFFF', gray: '#808080', black: '#151515', brown: '#7A4A20', gold: '#D4AF37' };
  return Object.entries(names).sort((a, b) => labDist(hex, a[1]) - labDist(hex, b[1]))[0][0];
};

// ------------------------------------------------------------------ three.js scene
const canvas = $('three');
const overlay = $('overlay'), octx = overlay.getContext('2d');
const renderer = new THREE.WebGLRenderer({ canvas, antialias: true });
renderer.setPixelRatio(window.devicePixelRatio);
renderer.outputColorSpace = THREE.LinearSRGBColorSpace;
const scene = new THREE.Scene();
scene.background = new THREE.Color(0x1a1c22);
const camera = new THREE.PerspectiveCamera(30, 1, 0.5, 5000);
camera.up.set(0, 0, 1);
const controls = new OrbitControls(camera, canvas);
controls.enableDamping = true;
controls.dampingFactor = 0.15;
const ORBIT_SELECT = { LEFT: THREE.MOUSE.ROTATE, MIDDLE: THREE.MOUSE.DOLLY, RIGHT: THREE.MOUSE.PAN };
const ORBIT_PAINT = { LEFT: null, MIDDLE: THREE.MOUSE.PAN, RIGHT: THREE.MOUSE.ROTATE };

const MAXV = 6;
const viewTex = {};
function makeMaterial() {
  const uniforms = { baseColor: { value: new THREE.Color(0x2050e0) } };
  let decl = '', body = '';
  for (let i = 0; i < MAXV; i++) {
    uniforms['tex' + i] = { value: null };
    uniforms['wtex' + i] = { value: null };
    uniforms['rect' + i] = { value: new THREE.Vector4(0, 0, 1, 1) };
    uniforms['U' + i] = { value: new THREE.Vector3(1, 0, 0) };
    uniforms['V' + i] = { value: new THREE.Vector3(0, 1, 0) };
    uniforms['D' + i] = { value: new THREE.Vector3(0, 0, -1) };
    uniforms['on' + i] = { value: 0 };
    decl += `uniform sampler2D tex${i}; uniform sampler2D wtex${i}; uniform vec4 rect${i}; uniform vec3 U${i}; uniform vec3 V${i}; uniform vec3 D${i}; uniform float on${i};\n`;
    // top-facing surface: the design texture. Steep hole walls: the wall-band texture, sampled just inside the material
    body += `if (on${i} > 0.5) { float f = dot(N, -D${i});
      vec2 t = vec2((dot(vPos, U${i}) - rect${i}.x) / rect${i}.z, (dot(vPos, V${i}) - rect${i}.y) / rect${i}.w);
      if (t.x >= 0.0 && t.x <= 1.0 && t.y >= 0.0 && t.y <= 1.0) {
        float k = smoothstep(0.10, 0.28, f);   // only near-vertical walls stop taking the top color (lips stay colored)
        if (k > 0.0) { vec4 s = texture2D(tex${i}, t); col = mix(col, s.rgb, s.a * k); }
        if (k < 1.0 && f > -0.3) {
          vec2 nd = vec2(dot(N, U${i}), dot(N, V${i})); float L = length(nd);
          if (L > 0.05) { nd /= L;
            vec4 w0 = texture2D(wtex${i}, t), w1 = texture2D(wtex${i}, t - nd * vec2(0.35 / rect${i}.z, 0.35 / rect${i}.w));
            vec4 w = w1.a >= w0.a ? w1 : w0; col = mix(col, w.rgb, w.a * (1.0 - k)); }
        } } }\n`;
  }
  return new THREE.ShaderMaterial({
    uniforms, side: THREE.DoubleSide,
    vertexShader: `varying vec3 vPos; varying vec3 vNormal;
      void main() { vPos = position; vNormal = normal; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }`,
    fragmentShader: `uniform vec3 baseColor; ${decl} varying vec3 vPos; varying vec3 vNormal;
      void main() {
        vec3 N = normalize(vNormal); if (!gl_FrontFacing) N = -N;
        vec3 col = baseColor;
        ${body}
        vec3 L = normalize(cameraPosition - vPos);
        float lit = 0.38 + 0.55 * max(dot(N, L), 0.0) + 0.12 * max(N.z, 0.0);
        gl_FragColor = vec4(col * lit, 1.0);
      }`,
  });
}
const material = makeMaterial();
let mesh = null;
const xrayGroup = new THREE.Group();
scene.add(xrayGroup);
scene.add(new THREE.AmbientLight(0xffffff, 0.55));
const headLight = new THREE.DirectionalLight(0xffffff, 0.9);
scene.add(headLight);

function resize() {
  const r = canvas.parentElement.getBoundingClientRect();
  renderer.setSize(r.width, r.height, false);
  const dpr = window.devicePixelRatio || 1;
  overlay.width = Math.max(1, Math.round(r.width * dpr)); overlay.height = Math.max(1, Math.round(r.height * dpr));
  camera.aspect = r.width / Math.max(1, r.height);
  camera.updateProjectionMatrix();
}
window.addEventListener('resize', resize);
function frameLoop() {
  for (const v of Object.keys(viewTex)) if (viewTex[v].dirty) drawView(v);
  controls.update();
  headLight.position.copy(camera.position);
  renderer.render(scene, camera);
  drawOverlay();
  requestAnimationFrame(frameLoop);
}
function setCamera(view) {
  const D = new THREE.Vector3(...VIEW_D[view]);
  const dist = modelSize * 2.6;
  const pos = modelCenter.clone().addScaledVector(D, -dist);
  if (Math.abs(D.z) > 0.99) pos.y += (view === 'top' ? -1 : 1) * dist * 0.002;
  camera.position.copy(pos);
  controls.target.copy(modelCenter);
  controls.update();
}

// ------------------------------------------------------------------ model / library
async function openModel(path) {
  await guarded(async () => { await afterModelLoaded(await api('/api/load_model', { path })); }, 'Open model');
}
async function uploadModel(file) {
  await guarded(async () => {
    status('Importing ' + file.name + '…');
    await afterModelLoaded(await api('/api/upload_model?name=' + encodeURIComponent(file.name), await file.arrayBuffer(), true));
  }, 'Import shell');
}
async function afterModelLoaded(r) {
  if (r.project) project = r.project;
  project.decals.forEach(normalizeDecal);
  shapes = {}; lastShapes = {}; checks = {}; selIds = new Set(); primaryId = null;
  await loadMeshGeometry();
  $('modelPath').value = r.loaded || project.model_path || '';
  const b = (r.bodies || []).map(x => (x.size_mm || []).join(' × ') + ' mm' + (x.solid_ok === false ? ' (not a closed solid!)' : '')).join(', ');
  $('modelInfo').textContent = b;
  $('modelInfo').title = (r.warnings || []).join('\n');
  faceView = r.face_view || 'top';
  $('orientBox').hidden = false;
  $('toolbar').hidden = false;
  for (const d of project.decals) await guarded(() => ensureShapes(d));
  renderSlots(); showLastExport(); renderProject();
  setCamera('top');
  resetHistory();
  markAll(); scheduleCheck(); refreshLibrary();
  status(faceView !== 'top' ? `Model loaded. Its biggest face points ${faceView} — use "Auto face-up" if the design side isn't facing up.` : 'Model loaded.');
  if (xrayOn) refreshXray();
}
function normalizeDecal(d) {
  d.colors = d.colors || {}; d.fills = d.fills || []; d.params = d.params || {};
  d.color_mode = d.color_mode || 'match';
  if (d.kind === 'paint') { d.strokes = d.strokes || []; d.base_w = d.base_w || 1; d.base_h = d.base_h || 1; }
  return d;
}
async function loadMeshGeometry() {
  const buf = await api('/api/mesh');
  const dv = new DataView(buf);
  const nv = dv.getUint32(0, true), nf = dv.getUint32(4, true);
  const geo = new THREE.BufferGeometry();
  geo.setAttribute('position', new THREE.BufferAttribute(new Float32Array(buf, 8, nv * 3), 3));
  geo.setIndex(new THREE.BufferAttribute(new Uint32Array(buf, 8 + nv * 12, nf * 3), 1));
  geo.computeVertexNormals(); geo.computeBoundingBox(); geo.computeBoundingSphere();
  if (mesh) { scene.remove(mesh); mesh.geometry.dispose(); }
  mesh = new THREE.Mesh(geo, material);
  scene.add(mesh);
  geo.boundingBox.getCenter(modelCenter);
  modelSize = geo.boundingSphere.radius;
  camera.near = modelSize / 50; camera.far = modelSize * 50; camera.updateProjectionMatrix();
  hasModel = true;
  $('emptyMsg').hidden = true;
  viewInfo = {};
  for (const v of Object.keys(viewTex)) delete viewTex[v];
  for (let i = 0; i < MAXV; i++) material.uniforms['on' + i].value = 0;
  await ensureView('top');
  for (const d of project.decals) await ensureView(d.view);
}
async function rotateModel(body) {
  await guarded(async () => {
    const r = await api('/api/rotate', body);
    project.orient = r.orient; faceView = r.face_view; markDirty();
    $('modelInfo').textContent = (r.size_mm || []).join(' × ') + ' mm';
    await loadMeshGeometry(); setCamera('top'); markAll(); scheduleCheck();
    if (xrayOn) refreshXray();
    status('Rotated. Designs keep their spot in each view — re-place them if needed.');
  }, 'Rotate');
}
function refreshLibrary() { api('/api/state').then(st => { library = st.library; renderLibrary(); }).catch(() => {}); }
function renderLibrary() {
  const ul = $('libList'); ul.innerHTML = '';
  if (!library.length) { ul.innerHTML = '<li class="muted small">Shells you open show up here.</li>'; return; }
  for (const e of library) {
    const li = document.createElement('li');
    if (project.model_path && e.path.toLowerCase() === String(project.model_path).toLowerCase()) li.className = 'cur';
    li.innerHTML = `<span class="nm" title="${esc(e.path)}">${esc(e.name)}</span><span class="muted small">${e.size_mm ? e.size_mm.map(Math.round).join('×') : ''}</span><button class="mini" title="Remove from list">✕</button>`;
    li.onclick = (ev) => {
      if (ev.target.tagName === 'BUTTON') { api('/api/library_remove', { path: e.path }).then(r => { library = r.library; renderLibrary(); }); return; }
      openModel(e.path);
    };
    ul.appendChild(li);
  }
}
async function ensureView(view, force = false) {
  if (viewInfo[view] && !force) return viewInfo[view];
  const ov = encodeURIComponent(JSON.stringify((project.rim_overrides || []).filter(o => o.view === view)));
  const info = await api(`/api/view_info?view=${view}&clearance=${settings.clearance}&rim_mode=${settings.rim_mode}&hole_walls=${wallsOn() ? 1 : 0}&hole_mode=${settings.hole_mode}&ov=${ov}`);
  viewInfo[view] = info;
  const [u0, v0, u1, v1] = info.bounds;
  const res = Math.max(0.06, Math.max(u1 - u0, v1 - v0) / 4096);
  const W = Math.ceil((u1 - u0) / res), H = Math.ceil((v1 - v0) / res);
  let vt = viewTex[view];
  if (!vt) {
    const c = document.createElement('canvas');
    const tex = new THREE.CanvasTexture(c);
    tex.colorSpace = THREE.NoColorSpace;
    tex.minFilter = THREE.LinearMipmapLinearFilter;
    tex.anisotropy = renderer.capabilities.getMaxAnisotropy();
    const wc = document.createElement('canvas');   // colored hole walls ("Color on and in holes")
    const wtex = new THREE.CanvasTexture(wc);
    wtex.colorSpace = THREE.NoColorSpace;
    wtex.minFilter = THREE.LinearFilter; wtex.generateMipmaps = false;
    vt = viewTex[view] = { canvas: c, ctx: c.getContext('2d'), tex, wcanvas: wc, wctx: wc.getContext('2d'), wtex };
  }
  vt.canvas.width = W; vt.canvas.height = H;
  vt.wcanvas.width = W; vt.wcanvas.height = H;
  Object.assign(vt, { res, u0, v0, W, H, dirty: true });
  const i = VIEWS.indexOf(view), U = material.uniforms;
  U['tex' + i].value = vt.tex;
  U['wtex' + i].value = vt.wtex;
  U['rect' + i].value.set(u0, v0, W * res, H * res);
  U['U' + i].value.set(...info.U); U['V' + i].value.set(...info.V); U['D' + i].value.set(...info.D);
  U['on' + i].value = 1;
  return info;
}
function markAll() { for (const v of Object.keys(viewTex)) viewTex[v].dirty = true; updateBase(); renderList(); renderProps(); }
function markView(v) { if (viewTex[v]) viewTex[v].dirty = true; }

// ------------------------------------------------------------------ decal shapes & colors
const shapeKey = (d) => JSON.stringify([d.kind, d.asset || null, d.params || {}, d.color_mode || 'match', d.strokes || null, d.base_w || null, d.base_h || null, slots]);
async function ensureShapes(d) {
  const k = shapeKey(d);
  if (!shapes[k]) shapes[k] = await api('/api/shapes', { decal: d });
  lastShapes[d.id] = shapes[k];
  return shapes[k];
}
const freshShapes = (d) => shapes[shapeKey(d)];
const getShapes = (d) => freshShapes(d) || (d.kind === 'paint' ? null : lastShapes[d.id]);
const decalById = (id) => project.decals.find(d => d.id === id);
const selected = () => decalById(primaryId);
const selectedAll = () => project.decals.filter(d => selIds.has(d.id));
function frameSize(d) {
  const s = getShapes(d);
  if (s) return [d.width, d.width * s.frame[1] / s.frame[0]];
  if (d.kind === 'paint') return [d.width, d.width * (d.base_h || 1) / (d.base_w || 1)];
  return [d.width, d.width];
}
function layerColor(d, orig) {
  const o = (d.colors || {})[orig.toUpperCase()];
  if (o) return snap(o);
  return d.color_mode === 'keep' ? orig.toUpperCase() : snap(orig);
}
function ringContains(r, x, y) {
  let inside = false;
  for (let i = 0, j = r.length - 1; i < r.length; j = i++) {
    const [xi, yi] = r[i], [xj, yj] = r[j];
    if (((yi > y) !== (yj > y)) && (x < (xj - xi) * (y - yi) / (yj - yi) + xi)) inside = !inside;
  }
  return inside;
}
const polyContains = (p, x, y) => ringContains(p.o, x, y) && !p.h.some(h => ringContains(h, x, y));
function finalColors(d, s) {   // color of every separate shape after slot overrides and bucket fills
  const out = s.layers.map(L => L.polys.map(() => layerColor(d, L.color)));
  for (const f of (d.fills || [])) {
    const x = f.x * REF_W, y = f.y * REF_W;
    let done = false;
    for (let li = s.layers.length - 1; li >= 0 && !done; li--) {
      const polys = s.layers[li].polys;
      for (let pi = 0; pi < polys.length; pi++) if (polyContains(polys[pi], x, y)) { out[li][pi] = snap(f.c); done = true; break; }
    }
  }
  return out;
}
function needsPaint(d) {
  const s = getShapes(d); if (!s || (d.style === 'engrave' && !d.fill)) return [];
  const bad = new Set();
  finalColors(d, s).flat().forEach(c => { if (!isSlot(c)) bad.add(c); });
  return [...bad];
}
function shapeAt(d, u, v) {   // which separate shape of decal d is at view point (u,v)
  const s = getShapes(d); if (!s) return null;
  const [lx, ly] = toLocal(d, u, v);
  const x = lx * REF_W / d.width, y = ly * REF_W / d.width;
  const cols = finalColors(d, s);
  for (let li = s.layers.length - 1; li >= 0; li--) {
    const polys = s.layers[li].polys;
    for (let pi = 0; pi < polys.length; pi++) if (polyContains(polys[pi], x, y)) return { li, pi, color: cols[li][pi], lx, ly };
  }
  return null;
}
function toLocal(d, u, v) {
  const a = -d.rot * Math.PI / 180, x = u - d.u, y = v - d.v;
  let lx = x * Math.cos(a) - y * Math.sin(a); const ly = x * Math.sin(a) + y * Math.cos(a);
  if (d.mirror) lx = -lx;
  return [lx, ly];
}
function toUV(d, x, y) {
  if (d.mirror) x = -x;
  const a = d.rot * Math.PI / 180;
  return [d.u + x * Math.cos(a) - y * Math.sin(a), d.v + x * Math.sin(a) + y * Math.cos(a)];
}
function polyPath(polys, P, xf) {
  const p2 = new Path2D();
  for (const poly of polys) for (const ring of [poly.o, ...poly.h]) {
    ring.forEach(([x, y], j) => { const [u, v] = xf ? xf(x, y) : [x, y]; const [cx, cy] = P(u, v); j ? p2.lineTo(cx, cy) : p2.moveTo(cx, cy); });
    p2.closePath();
  }
  return p2;
}
function displayColor(d, c) {
  if (d.style === 'engrave' && !d.fill) return shade(baseColor(), 0.55);
  if (d.style === 'engrave') return shade(c, 0.85);
  if (d.style === 'raised') return lighten(c, 0.08);
  return c;
}
function drawView(view) {
  const vt = viewTex[view]; vt.dirty = false;
  const { ctx, W, H, res, u0, v0 } = vt;
  const v1 = v0 + H * res;
  const P = (u, v) => [(u - u0) / res, (v1 - v) / res];
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.clearRect(0, 0, W, H);
  const info = viewInfo[view];
  for (const d of project.decals) {
    if (d.view !== view || d.hidden) continue;
    const s = getShapes(d);
    if (s) {
      const k = d.width / REF_W;
      const cols = finalColors(d, s);
      const groups = {};
      s.layers.forEach((L, li) => L.polys.forEach((poly, pi) => { (groups[cols[li][pi]] = groups[cols[li][pi]] || []).push(poly); }));
      for (const [c, polys] of Object.entries(groups)) {
        const path = polyPath(polys, P, (x, y) => toUV(d, x * k, y * k));
        ctx.fillStyle = displayColor(d, c);
        if (d.style === 'raised') {   // drop shadow: looks like it stands out
          ctx.save(); ctx.shadowColor = 'rgba(0,0,0,0.6)'; ctx.shadowBlur = 0.5 / res; ctx.shadowOffsetX = 0.35 / res; ctx.shadowOffsetY = 0.35 / res;
          ctx.fill(path, 'evenodd'); ctx.restore();
        } else ctx.fill(path, 'evenodd');
        if (d.style === 'engrave') {   // inner shadow: looks sunk in
          ctx.save(); ctx.clip(path, 'evenodd');
          ctx.shadowColor = 'rgba(0,0,0,0.75)'; ctx.shadowBlur = 0.5 / res; ctx.shadowOffsetX = 0.4 / res; ctx.shadowOffsetY = 0.4 / res;
          const inv = new Path2D(); inv.rect(-1e5, -1e5, 2e5, 2e5); inv.addPath(path);
          ctx.fillStyle = '#000'; ctx.fill(inv, 'evenodd'); ctx.restore();
        }
        if (!isSlot(c) && !(d.style === 'engrave' && !d.fill)) {   // not a loaded filament yet: hatch it
          ctx.save(); ctx.strokeStyle = '#ff40a0'; ctx.lineWidth = Math.max(1, 0.25 / res); ctx.setLineDash([6, 4]);
          ctx.stroke(polyPath(polys, P, (x, y) => toUV(d, x * k, y * k))); ctx.restore();
        }
      }
    }
    if (d.kind === 'paint' && (!freshShapes(d) || (painting && painting.d === d))) drawStrokesLive(ctx, d, P, res);
    const ov = (checks[d.id] || {}).overlap_mm2 || 0;
    if (settings.hole_mode === 'warn' && ov > 0.05) outlineFrame(ctx, d, P, '#ff4040', [6, 4]);
  }
  if (info && settings.hole_mode === 'cut' && info.exclusion) {
    ctx.save(); ctx.globalCompositeOperation = 'destination-out';
    ctx.fill(polyPath(info.exclusion, P), 'evenodd');
    ctx.restore();
  }
  const prim = selected();
  if (info && info.rims && info.rims.length && ((prim && prim.view === view) || rimEdit)) {
    ctx.save(); ctx.strokeStyle = settings.rim_mode === 'around' ? '#ffffff55' : '#ffd84d66'; ctx.lineWidth = Math.max(1, 0.2 / res); ctx.setLineDash([4, 4]);
    ctx.stroke(polyPath(info.rims, P)); ctx.restore();
  }
  vt.tex.needsUpdate = true;
  const wctx = vt.wctx;   // hole-wall bands (from the server check)
  wctx.setTransform(1, 0, 0, 1, 0, 0); wctx.clearRect(0, 0, W, H);
  if (wallsOn()) {
    for (const d of project.decals) {
      if (d.view !== view || d.hidden) continue;
      for (const w of ((checks[d.id] || {}).walls || [])) { wctx.fillStyle = displayColor(d, w.color); wctx.fill(polyPath(w.polys, P), 'evenodd'); }
    }
  }
  vt.wtex.needsUpdate = true;
}
function drawStrokesLive(ctx, d, P, res) {
  const sc = d.width / (d.base_w || 1);
  ctx.save(); ctx.lineCap = 'round'; ctx.lineJoin = 'round';
  for (const st of d.strokes) {
    if (st.erase) continue;
    ctx.strokeStyle = displayColor(d, snap(st.c)); ctx.fillStyle = ctx.strokeStyle;
    ctx.lineWidth = Math.max(1, st.w * sc / res);
    const pts = st.pts.map(([x, y]) => P(...toUV(d, x * sc, y * sc)));
    if (pts.length === 1) { ctx.beginPath(); ctx.arc(pts[0][0], pts[0][1], ctx.lineWidth / 2, 0, Math.PI * 2); ctx.fill(); continue; }
    ctx.beginPath(); pts.forEach(([x, y], j) => j ? ctx.lineTo(x, y) : ctx.moveTo(x, y)); ctx.stroke();
  }
  ctx.restore();
}
function framePts(d) {
  const [w, h] = frameSize(d);
  return [[-w / 2, -h / 2], [w / 2, -h / 2], [w / 2, h / 2], [-w / 2, h / 2]].map(([x, y]) => toUV(d, x, y));
}
function outlineFrame(ctx, d, P, color, dash) {
  ctx.save(); ctx.strokeStyle = color; ctx.lineWidth = 6; ctx.setLineDash(dash || []);
  ctx.beginPath(); framePts(d).forEach(([u, v], j) => { const [x, y] = P(u, v); j ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
  ctx.closePath(); ctx.stroke(); ctx.restore();
}
function mmPerPx() {   // size of one screen pixel at the model, in mm
  const dist = camera.position.distanceTo(controls.target);
  return 2 * dist * Math.tan(camera.fov * Math.PI / 360) / Math.max(1, canvas.clientHeight);
}
function rotKnob(d) { const [, h] = frameSize(d); return toUV(d, 0, h / 2 + 30 * mmPerPx()); }
function screenOfView(view, u, v) {   // where a view point is on screen (on the surface, or the model's mid-plane)
  const info = viewInfo[view]; if (!info) return null;
  const U = new THREE.Vector3(...info.U), V = new THREE.Vector3(...info.V), D = new THREE.Vector3(...info.D);
  const base = U.clone().multiplyScalar(u).add(V.clone().multiplyScalar(v));
  let p = null;
  if (mesh) {
    const start = base.clone().add(D.clone().multiplyScalar(modelCenter.dot(D) - modelSize * 4));
    const h = new THREE.Raycaster(start, D).intersectObject(mesh, false)[0];
    if (h) p = h.point;
  }
  if (!p) p = base.add(D.clone().multiplyScalar(modelCenter.dot(D)));
  const q = p.clone().project(camera), r = canvas.getBoundingClientRect();
  return [r.left + (q.x + 1) / 2 * r.width, r.top + (1 - q.y) / 2 * r.height];
}
function handleAt(d, ev) {   // which handle of the selection is under the mouse (the ones drawn on the overlay, 14 px)
  if (!viewInfo[d.view] || d.locked) return null;
  const near = (s) => Math.hypot(s[0] - ev.clientX, s[1] - ev.clientY) <= 14;
  if (selIds.size > 1) {
    const g = groupGizmo(); if (!g) return null;
    if (near(g.knob)) return 'grotate';
    if (g.corners.some(near)) return 'gscale';
    return null;
  }
  const g = gizmo(d);
  if (near(g.knob)) return 'rotate';
  if (g.corners.some(near)) return 'scale';
  return null;
}
// several designs selected: one box around all of them (same side as the last-clicked one) to resize / rotate together
function groupSel() { const p = selected(); return p ? selectedAll().filter(d => d.view === p.view && !d.hidden && !d.locked) : []; }
function boxOf(ds) {
  let u0 = Infinity, v0 = Infinity, u1 = -Infinity, v1 = -Infinity;
  for (const d of ds) for (const [u, v] of framePts(d)) { u0 = Math.min(u0, u); v0 = Math.min(v0, v); u1 = Math.max(u1, u); v1 = Math.max(v1, v); }
  return { u0, v0, u1, v1, c: [(u0 + u1) / 2, (v0 + v1) / 2] };
}
function groupGizmo() {
  const ds = groupSel(), p = selected();
  if (ds.length < 2 || !viewInfo[p.view]) return null;
  const b = drag && drag.box ? drag.box : boxOf(ds), info = viewInfo[p.view], depth = gizmoDepth(ds.includes(p) ? p : ds[0]);
  const S = (u, v) => gizmoScreen(info, u, v, depth);
  return { corners: [S(b.u0, b.v0), S(b.u1, b.v0), S(b.u1, b.v1), S(b.u0, b.v1)], top: S(b.c[0], b.v1), knob: S(b.c[0], b.v1 + 30 * mmPerPx()), box: b };
}
function groupScale(ds, k, c, from) {
  ds.forEach((d, i) => { const s = from ? from[i] : { u: d.u, v: d.v, w: d.width };
    d.width = Math.max(0.5, Math.min(1000, s.w * k)); d.u = c[0] + (s.u - c[0]) * k; d.v = c[1] + (s.v - c[1]) * k; markView(d.view); });
}
function groupRotate(ds, deg, c, from) {
  const a = deg * Math.PI / 180, co = Math.cos(a), si = Math.sin(a);
  ds.forEach((d, i) => { const s = from ? from[i] : { u: d.u, v: d.v, r: d.rot };
    const x = s.u - c[0], y = s.v - c[1];
    d.u = c[0] + x * co - y * si; d.v = c[1] + x * si + y * co;
    d.rot = (((s.r + deg) % 360) + 540) % 360 - 180; markView(d.view); });
}
function alignSel(how) {
  const ds = groupSel(); if (ds.length < 2) return;
  const g = boxOf(ds);
  for (const d of ds) {
    const b = boxOf([d]);
    if (how === 'l') d.u += g.u0 - b.u0; else if (how === 'r') d.u += g.u1 - b.u1; else if (how === 'h') d.u += g.c[0] - b.c[0];
    else if (how === 't') d.v += g.v1 - b.v1; else if (how === 'b') d.v += g.v0 - b.v0; else if (how === 'v') d.v += g.c[1] - b.c[1];
    markView(d.view);
  }
  changed(); renderPropsValues();
}
function centerSel() {
  const ds = selIds.size > 1 ? groupSel() : selectedAll().filter(d => !d.locked); if (!ds.length) return;
  const info = viewInfo[ds[0].view]; if (!info || !info.bounds) return;
  const same = ds.filter(d => d.view === ds[0].view), b = boxOf(same);
  const du = (info.bounds[0] + info.bounds[2]) / 2 - b.c[0], dv = (info.bounds[1] + info.bounds[3]) / 2 - b.c[1];
  for (const d of same) { d.u += du; d.v += dv; markView(d.view); }
  changed(); renderPropsValues();
}

// --- selection frame, resize corners and rotate knob: drawn over the 3D view (not on the shell's surface),
//     so they stay visible and grabbable where a design hangs past the edge of the shell
const gizmoDepthCache = new Map();
function gizmoDepth(d) {   // the frame sits on the shell surface under the design's center (or the shell's front if it's off the shell)
  const info = viewInfo[d.view];
  const key = `${d.view}|${Math.round(d.u * 4)}|${Math.round(d.v * 4)}`;
  const c = gizmoDepthCache.get(d.id);
  if (c && (c.key === key || drag)) return c.depth;   // frozen while dragging: no jumping, no ray casts per move
  const U = new THREE.Vector3(...info.U), V = new THREE.Vector3(...info.V), D = new THREE.Vector3(...info.D);
  let depth = null;
  if (mesh) {
    const start = U.clone().multiplyScalar(d.u).add(V.clone().multiplyScalar(d.v)).addScaledVector(D, modelCenter.dot(D) - modelSize * 4);
    const h = new THREE.Raycaster(start, D).intersectObject(mesh, false)[0];
    if (h) depth = h.point.dot(D);
  }
  if (depth === null) {
    const bb = mesh && mesh.geometry.boundingBox;
    depth = modelCenter.dot(D);
    if (bb) for (const x of [bb.min.x, bb.max.x]) for (const y of [bb.min.y, bb.max.y]) for (const z of [bb.min.z, bb.max.z])
      depth = Math.min(depth, new THREE.Vector3(x, y, z).dot(D));
  }
  gizmoDepthCache.set(d.id, { key, depth });
  return depth;
}
function gizmoScreen(info, u, v, depth) {   // view point on the frame's plane -> client coordinates [x, y, ndc z]
  const q = new THREE.Vector3(...info.U).multiplyScalar(u).addScaledVector(new THREE.Vector3(...info.V), v)
    .addScaledVector(new THREE.Vector3(...info.D), depth).project(camera);
  const r = canvas.getBoundingClientRect();
  return [r.left + (q.x + 1) / 2 * r.width, r.top + (1 - q.y) / 2 * r.height, q.z];
}
function gizmo(d) {
  const info = viewInfo[d.view], depth = gizmoDepth(d), [, h] = frameSize(d);
  return { corners: framePts(d).map(([u, v]) => gizmoScreen(info, u, v, depth)),
           top: gizmoScreen(info, ...toUV(d, 0, h / 2), depth), knob: gizmoScreen(info, ...rotKnob(d), depth) };
}
function drawOverlay() {
  octx.setTransform(1, 0, 0, 1, 0, 0);
  octx.clearRect(0, 0, overlay.width, overlay.height);
  if (!hasModel || xrayOn || !selIds.size) return;
  const r = canvas.getBoundingClientRect(), dpr = overlay.width / Math.max(1, r.width);
  octx.setTransform(dpr, 0, 0, dpr, -r.left * dpr, -r.top * dpr);   // draw in client coordinates
  const single = selIds.size === 1;
  for (const d of selectedAll()) {
    if (d.hidden || !viewInfo[d.view]) continue;
    const g = gizmo(d);
    if ([...g.corners, g.knob].some(c => c[2] > 1)) continue;   // behind the camera
    const withHandles = single && d.id === primaryId && tool === 'select' && !d.locked;
    const path = () => { octx.beginPath(); g.corners.forEach(([x, y], i) => i ? octx.lineTo(x, y) : octx.moveTo(x, y)); octx.closePath(); };
    octx.setLineDash([]); octx.lineWidth = 3; octx.strokeStyle = 'rgba(0,0,0,0.5)'; path(); octx.stroke();
    octx.setLineDash([6, 4]); octx.lineWidth = 1.5; octx.strokeStyle = withHandles ? '#ffffff' : '#7fb0ff'; path(); octx.stroke();
    octx.setLineDash([]);
    if (!withHandles) continue;
    octx.lineWidth = 3; octx.strokeStyle = 'rgba(0,0,0,0.5)';
    octx.beginPath(); octx.moveTo(g.top[0], g.top[1]); octx.lineTo(g.knob[0], g.knob[1]); octx.stroke();
    octx.lineWidth = 1.5; octx.strokeStyle = '#ffffff'; octx.stroke();
    octx.fillStyle = '#ffffff'; octx.strokeStyle = '#000000'; octx.lineWidth = 1;
    for (const [x, y] of g.corners) { octx.fillRect(x - 5, y - 5, 10, 10); octx.strokeRect(x - 5.5, y - 5.5, 11, 11); }
    octx.beginPath(); octx.arc(g.knob[0], g.knob[1], 6, 0, Math.PI * 2); octx.fill(); octx.stroke();
  }
  const g = !single && tool === 'select' ? groupGizmo() : null;
  if (g && ![...g.corners, g.knob].some(c => c[2] > 1)) {
    const path = () => { octx.beginPath(); g.corners.forEach(([x, y], i) => i ? octx.lineTo(x, y) : octx.moveTo(x, y)); octx.closePath(); };
    octx.setLineDash([]); octx.lineWidth = 3; octx.strokeStyle = 'rgba(0,0,0,0.5)'; path(); octx.stroke();
    octx.lineWidth = 1.5; octx.strokeStyle = '#ffffff'; path(); octx.stroke();
    octx.lineWidth = 3; octx.strokeStyle = 'rgba(0,0,0,0.5)';
    octx.beginPath(); octx.moveTo(g.top[0], g.top[1]); octx.lineTo(g.knob[0], g.knob[1]); octx.stroke();
    octx.lineWidth = 1.5; octx.strokeStyle = '#ffffff'; octx.stroke();
    octx.fillStyle = '#ffffff'; octx.strokeStyle = '#000000'; octx.lineWidth = 1;
    for (const [x, y] of g.corners) { octx.fillRect(x - 5, y - 5, 10, 10); octx.strokeRect(x - 5.5, y - 5.5, 11, 11); }
    octx.beginPath(); octx.arc(g.knob[0], g.knob[1], 6, 0, Math.PI * 2); octx.fill(); octx.stroke();
  }
}
// ------------------------------------------------------------------ picking
const ray = new THREE.Raycaster();
const ndc = new THREE.Vector2();
function setRay(ev) {
  const r = canvas.getBoundingClientRect();
  ndc.set(((ev.clientX - r.left) / r.width) * 2 - 1, -((ev.clientY - r.top) / r.height) * 2 + 1);
  ray.setFromCamera(ndc, camera);
}
function hitMesh() {
  if (!mesh) return null;
  const h = ray.intersectObject(mesh, false)[0];
  if (!h) return null;
  const n = h.face.normal.clone();
  if (n.dot(ray.ray.direction) > 0) n.negate();
  return { point: h.point, normal: n };
}
function uvOnPlane(view) {
  const info = viewInfo[view]; if (!info) return null;
  const D = new THREE.Vector3(...info.D);
  if (Math.abs(ray.ray.direction.dot(D)) < 0.15) return null;
  const p = new THREE.Vector3();
  if (!ray.ray.intersectPlane(new THREE.Plane().setFromNormalAndCoplanarPoint(D, modelCenter), p)) return null;
  return [p.dot(new THREE.Vector3(...info.U)), p.dot(new THREE.Vector3(...info.V))];
}
function uvOfPoint(view, p) { const i = viewInfo[view]; return [p.dot(new THREE.Vector3(...i.U)), p.dot(new THREE.Vector3(...i.V))]; }
function bestView(n) {
  let best = 'top', bd = -2;
  for (const v of VIEWS) { const D = VIEW_D[v]; const dd = -(n.x * D[0] + n.y * D[1] + n.z * D[2]); if (dd > bd) { bd = dd; best = v; } }
  return best;
}
function insideFrame(d, u, v) { const [x, y] = toLocal(d, u, v); const [w, h] = frameSize(d); return Math.abs(x) <= w / 2 && Math.abs(y) <= h / 2; }
function decalsAt(hit, filter) {   // designs under a surface point, topmost first
  const out = [];
  for (let i = project.decals.length - 1; i >= 0; i--) {
    const d = project.decals[i];
    if (d.hidden || !viewInfo[d.view] || (filter && !filter(d))) continue;
    if (hit.normal.dot(new THREE.Vector3(...viewInfo[d.view].D)) > -0.04) continue;
    const [u, v] = uvOfPoint(d.view, hit.point);
    if (insideFrame(d, u, v)) out.push({ d, u, v });
  }
  return out;
}

// ------------------------------------------------------------------ pointer: select / move / paint
let drag = null, painting = null;
canvas.addEventListener('pointerdown', (ev) => {
  if (!hasModel || xrayOn) return;
  if (tool !== 'select') {
    if (ev.button !== 0) return;   // right / middle drag still move the view
    ev.stopImmediatePropagation(); ev.preventDefault();
    paintDown(ev);
    return;
  }
  if (ev.button !== 0) return;
  setRay(ev);
  const add = ev.shiftKey || ev.ctrlKey || ev.metaKey;
  const prim = selected();
  if (rimEdit) { rimClick(ev); return stopEv(ev); }
  if (prim && !prim.hidden && !add) {
    const uv = uvOnPlane(prim.view);
    let mode = handleAt(prim, ev);   // handles win over move
    if (!mode && uv && selectedAll().some(d => d.view === prim.view && !d.locked && insideFrame(d, uv[0], uv[1]))) mode = 'move';
    if (mode && uv) return startDrag(ev, prim, mode, uv);
  }
  const hit = hitMesh();
  if (hit) {
    const hits = decalsAt(hit, d => !d.locked);
    if (hits.length) {
      const { d, u, v } = hits[0];
      if (add) { toggleSelect(d.id); return stopEv(ev); }
      if (!selIds.has(d.id)) select(d.id); else { primaryId = d.id; renderProps(); }
      return startDrag(ev, d, 'move', uvOnPlane(d.view) || [u, v]);
    }
  }
  if (selIds.size && !add) {
    const sx = ev.clientX, sy = ev.clientY;
    const up = (e2) => { canvas.removeEventListener('pointerup', up); if (Math.hypot(e2.clientX - sx, e2.clientY - sy) < 4) select(null); };
    canvas.addEventListener('pointerup', up);
  }
}, { capture: true });
function stopEv(ev) { ev.stopImmediatePropagation(); ev.preventDefault(); }
function startDrag(ev, d, mode, uv) {
  stopEv(ev);
  controls.enabled = false;
  canvas.setPointerCapture(ev.pointerId);
  if (mode === 'gscale' || mode === 'grotate') {
    const ds = groupSel(), box = boxOf(ds);
    gizmoDepth(d);
    drag = { d, mode, uv0: uv, ds, box, from: ds.map(x => ({ u: x.u, v: x.v, w: x.width, r: x.rot })) };
    return;
  }
  const group = mode === 'move' ? selectedAll().filter(x => x.view === d.view && !x.locked) : [d];
  if (mode !== 'move' && !group.includes(d)) group.push(d);
  drag = { d, mode, uv0: uv, start: group.map(x => ({ x, u: x.u, v: x.v })), w0: d.width, r0: d.rot, u0: d.u, v0: d.v };
}
canvas.addEventListener('pointermove', (ev) => {
  if (painting) { paintMove(ev); return; }
  if (!drag) { canvas.style.cursor = hoverCursor(ev); return; }
  setRay(ev);
  const uv = uvOnPlane(drag.d.view); if (!uv) return;
  const d = drag.d;
  if (drag.mode === 'gscale') {
    const c = drag.box.c, r0 = Math.hypot(drag.uv0[0] - c[0], drag.uv0[1] - c[1]), r1 = Math.hypot(uv[0] - c[0], uv[1] - c[1]);
    groupScale(drag.ds, Math.max(0.05, Math.min(20, r1 / Math.max(0.01, r0))), c, drag.from);
    drag.box = boxOf(drag.ds);
  } else if (drag.mode === 'grotate') {
    const c = drag.box.c;
    let deg = (Math.atan2(uv[1] - c[1], uv[0] - c[0]) - Math.atan2(drag.uv0[1] - c[1], drag.uv0[0] - c[0])) * 180 / Math.PI;
    if (ev.shiftKey) deg = Math.round(deg / 15) * 15;
    groupRotate(drag.ds, deg, c, drag.from);
  } else if (drag.mode === 'move') {
    for (const s of drag.start) { s.x.u = s.u + uv[0] - drag.uv0[0]; s.x.v = s.v + uv[1] - drag.uv0[1]; }
  } else if (drag.mode === 'scale') {
    const r0 = Math.hypot(drag.uv0[0] - drag.u0, drag.uv0[1] - drag.v0), r1 = Math.hypot(uv[0] - d.u, uv[1] - d.v);
    d.width = Math.max(2, Math.min(400, drag.w0 * r1 / Math.max(0.01, r0)));
  } else {
    const a0 = Math.atan2(drag.uv0[1] - d.v, drag.uv0[0] - d.u), a1 = Math.atan2(uv[1] - d.v, uv[0] - d.u);
    let r = drag.r0 + (a1 - a0) * 180 / Math.PI;
    if (ev.shiftKey) r = Math.round(r / 15) * 15;
    d.rot = ((r % 360) + 540) % 360 - 180;
  }
  markView(d.view); renderPropsValues();
});
canvas.addEventListener('pointerup', (ev) => {
  if (painting) { paintUp(ev); return; }
  if (!drag) return; drag = null; controls.enabled = true; changed();
});
function hoverCursor(ev) {
  if (rimEdit) return 'pointer';
  if (tool !== 'select') return tool === 'eyedrop' || tool === 'bucket' ? 'cell' : 'crosshair';
  const sd = selected(); if (!sd || sd.hidden || !hasModel || xrayOn) return '';
  const h = handleAt(sd, ev);
  if (h === 'rotate' || h === 'grotate') return 'grab';
  if (h === 'scale' || h === 'gscale') return 'nwse-resize';
  setRay(ev);
  const uv = uvOnPlane(sd.view); if (!uv) return '';
  return selectedAll().some(d => d.view === sd.view && !d.locked && insideFrame(d, uv[0], uv[1])) ? 'move' : '';
}

// --- paint tools
function paintTarget(view) {
  const p = selected();
  if (p && p.kind === 'paint' && p.view === view && !p.hidden) return p;
  const n = project.decals.filter(d => d.kind === 'paint').length + 1;
  const d = normalizeDecal({ id: newId(), kind: 'paint', name: `Paint ${n}`, view, u: 0, v: 0, width: 1, base_w: 1, base_h: 1,
    rot: 0, mirror: false, style: 'inlay', depth: settings.default_depth, fill: true, floor: 0.6, strokes: [] });
  project.decals.push(d);
  select(d.id);
  return d;
}
function paintDown(ev) {
  setRay(ev);
  const hit = hitMesh();
  if (!hit) { status('Paint on the model.'); return; }
  if (tool === 'bucket' || tool === 'eyedrop') return pickOrFill(hit);
  let d, view;
  if (tool === 'eraser') {
    const hits = decalsAt(hit, x => x.kind === 'paint');
    const p = selected();
    d = hits.length ? hits[0].d : (p && p.kind === 'paint' ? p : null);
    if (!d) { status('The eraser removes paint strokes — there are none here.', true); return; }
    if (primaryId !== d.id) select(d.id);
    view = d.view;
  } else {
    view = bestView(hit.normal);
    const p = selected();
    if (p && p.kind === 'paint' && !p.hidden) view = p.view;
    d = paintTarget(view);
  }
  const [u, v] = uvOfPoint(view, hit.point);
  if (d.strokes.length === 0) { d.u = u; d.v = v; d.width = 1; d.base_w = 1; d.base_h = 1; }
  const sc = d.width / (d.base_w || 1);
  const w = tool === 'pencil' ? 0.8 : brushSize;
  const [lx, ly] = toLocal(d, u, v);
  const st = { c: paintColor, w: w / sc, pts: [[lx / sc, ly / sc]], erase: tool === 'eraser' };
  d.strokes.push(st);
  painting = { d, st, sc };
  canvas.setPointerCapture(ev.pointerId);
  markView(view);
}
function paintMove(ev) {
  const { d, st, sc } = painting;
  setRay(ev);
  const hit = hitMesh();
  const uv = hit ? uvOfPoint(d.view, hit.point) : uvOnPlane(d.view);
  if (!uv) return;
  const [lx, ly] = toLocal(d, uv[0], uv[1]);
  const p = [lx / sc, ly / sc], last = st.pts[st.pts.length - 1];
  if (Math.hypot(p[0] - last[0], p[1] - last[1]) < st.w * 0.2) return;
  st.pts.push(p);
  markView(d.view);
}
function paintUp() {
  const { d } = painting; painting = null;
  recenterPaint(d);
  ensureShapes(d).then(() => { markView(d.view); renderList(); renderProps(); }).catch(e => status(e.message, true));
  markView(d.view); changed();
}
function recenterPaint(d) {   // keep the frame centered on the strokes (so move / resize handles fit)
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const st of d.strokes) if (!st.erase) for (const [x, y] of st.pts) {
    x0 = Math.min(x0, x - st.w / 2); y0 = Math.min(y0, y - st.w / 2); x1 = Math.max(x1, x + st.w / 2); y1 = Math.max(y1, y + st.w / 2);
  }
  if (!isFinite(x0)) return;
  const cx = (x0 + x1) / 2, cy = (y0 + y1) / 2, sc = d.width / (d.base_w || 1), oldW = d.width;
  for (const st of d.strokes) st.pts = st.pts.map(([x, y]) => [x - cx, y - cy]);
  [d.u, d.v] = toUV(d, cx * sc, cy * sc);
  d.base_w = Math.max(0.5, x1 - x0); d.base_h = Math.max(0.5, y1 - y0);
  d.width = d.base_w * sc;
  for (const f of d.fills) { f.x = (f.x * oldW - cx * sc) / d.width; f.y = (f.y * oldW - cy * sc) / d.width; }
}
function pickOrFill(hit) {
  const hits = decalsAt(hit);
  let found = null;
  for (const h of hits) { const s = shapeAt(h.d, h.u, h.v); if (s) { found = { ...h, s }; break; } }
  if (tool === 'eyedrop') {
    const c = found ? found.s.color : baseColor();
    if (!isSlot(c)) { status('That color isn\'t a loaded filament yet — pick a slot color instead.', true); return; }
    paintColor = c; renderSwatches(); status('Picked ' + slotName(slotOf(c)) + '.');
    setTool(prevPaintTool || 'brush');
    return;
  }
  if (found) {
    const d = found.d;
    d.fills.push({ x: found.s.lx / d.width, y: found.s.ly / d.width, c: paintColor });
    markView(d.view); changed(); renderList(); renderProps();
    status(`Filled a shape of "${d.name}" with ${slots[slotOf(paintColor)][0]}.`);
  } else if (paintColor.toUpperCase() !== baseColor().toUpperCase()) {
    if (confirm(`Make the whole shell ${slots[slotOf(paintColor)][0]}?`)) { project.base_color = paintColor; renderSlots(); markAll(); changed(); }
  }
}
let prevPaintTool = null;
function setTool(t) {
  if (t === 'eyedrop' && tool !== 'eyedrop') prevPaintTool = tool === 'select' ? 'brush' : tool;
  tool = t;
  [...document.querySelectorAll('#toolbar [data-tool]')].forEach(b => b.classList.toggle('on', b.dataset.tool === t));
  controls.mouseButtons = t === 'select' ? ORBIT_SELECT : ORBIT_PAINT;
  $('sizeRow').hidden = !(t === 'brush' || t === 'eraser');
  for (const v of Object.keys(viewTex)) viewTex[v].dirty = true;
  if (t !== 'select') status({ pencil: 'Pencil: drag on the model to draw thin lines.', brush: 'Brush: drag on the model to paint.',
    bucket: 'Bucket: click a shape to recolor it (or the bare shell to change the shell color).', eraser: 'Eraser: drag over paint strokes.',
    eyedrop: 'Pick: click a color on the model.' }[t] + ' Right-drag rotates the view.');
}
function renderSwatches() {
  const box = $('swatches'); box.innerHTML = '';
  if (!paintColor || !isSlot(paintColor)) paintColor = accentColor();
  slots.forEach((s, i) => {
    const b = document.createElement('button');
    b.style.background = s[1]; b.title = slotName(i);
    if (s[1].toUpperCase() === paintColor.toUpperCase()) b.className = 'on';
    b.onclick = () => { paintColor = s[1]; renderSwatches(); if (tool === 'select' || tool === 'eyedrop') setTool('brush'); };
    box.appendChild(b);
  });
}
document.querySelectorAll('#toolbar [data-tool]').forEach(b => b.onclick = () => setTool(b.dataset.tool));
$('brushSize').oninput = () => { brushSize = +$('brushSize').value; $('sizeVal').textContent = brushSize.toFixed(1) + ' mm'; };

// ------------------------------------------------------------------ undo / redo
let history = [], future = [], restoring = false;
const snapshot = () => JSON.stringify({ decals: project.decals, base_color: project.base_color });
function resetHistory() { history = [snapshot()]; future = []; }
function recordHistory() {
  if (restoring) return;
  const s = snapshot();
  if (history[history.length - 1] === s) return;
  history.push(s); if (history.length > 100) history.shift();
  future = [];
}
async function restore(s) {
  restoring = true;
  const o = JSON.parse(s);
  project.decals = o.decals.map(normalizeDecal); project.base_color = o.base_color;
  selIds = new Set([...selIds].filter(id => decalById(id)));
  if (!decalById(primaryId)) primaryId = [...selIds][0] || null;
  for (const d of project.decals) { await ensureView(d.view); await guarded(() => ensureShapes(d)); }
  renderSlots(); markAll(); markDirty(); saveNow(); scheduleCheck();
  restoring = false;
}
function undo() { if (history.length < 2) return status('Nothing to undo.'); future.push(history.pop()); restore(history[history.length - 1]); status('Undone.'); }
function redo() { if (!future.length) return status('Nothing to redo.'); const s = future.pop(); history.push(s); restore(s); status('Redone.'); }
$('undoBtn').onclick = undo; $('redoBtn').onclick = redo;

// ------------------------------------------------------------------ import
const MESH_EXT = ['stl', 'obj', '3mf', 'ply'];
async function addFiles(files, ev) {
  for (const f of files) {
    const ext = f.name.split('.').pop().toLowerCase();
    if (MESH_EXT.includes(ext) && !hasModel) { await uploadModel(f); continue; }
    if (!hasModel) { status('Import a shell first, then add designs to it.', true); return; }
    const drop = ev ? dropPoint(ev) : null;
    await guarded(async () => {
      const a = await api('/api/asset?name=' + encodeURIComponent(f.name), await f.arrayBuffer(), true);
      if (a.kind === 'mesh') {
        const choice = await askShellOrDesign(f.name);
        if (choice === 'shell') return uploadModel(f);
        if (choice !== 'design') return;
      }
      await runImport(a, drop);
    }, 'Add ' + f.name);
  }
}
function dropPoint(ev) { setRay(ev); const hit = hitMesh(); return hit ? { view: bestView(hit.normal), point: hit.point } : null; }
function askShellOrDesign(name) {
  return new Promise((resolve) => {
    const dlg = $('importDlg');
    $('impTitle').textContent = name;
    $('impAsk').hidden = false; $('impMain').hidden = true;
    const done = (v) => { $('impAsShell').onclick = $('impAsDesign').onclick = dlg.oncancel = null; $('impAsk').hidden = true; $('impMain').hidden = false; dlg.close(); resolve(v); };
    $('impAsShell').onclick = () => done('shell');
    $('impAsDesign').onclick = () => done('design');
    dlg.oncancel = (e) => { e.preventDefault(); done(null); };
    if (!dlg.open) dlg.showModal();
  });
}
function fileColors(a) {
  if (a.kind === 'image') return (a.detected && a.detected.colors) || [];
  return [...new Set((a.file_colors || []).map(c => c.toUpperCase()))];
}
const isColored = (a) => { const fc = fileColors(a); return a.kind === 'image' ? fc.length > 1 : (fc.length > 1 || fc.some(c => !isSlot(c))); };
async function runImport(a, drop) {
  const isImg = a.kind === 'image', isMesh = a.kind === 'mesh';
  const fc = fileColors(a);
  const det = a.detected || { count: 1, colors: [] };
  const params = isImg ? { colors: Math.max(2, Math.min(6, det.count || 2)), color: det.colors[0] ? snap(det.colors[0]) : accentColor(), remove_bg: true, threshold: 128, invert: false, smooth: 0 }
    : { color: fc.length === 1 ? snap(fc[0]) : accentColor() };
  let colorMode = isImg ? (det.count > 1 ? 'match' : 'one') : (fc.length > 1 ? 'match' : (isMesh && !fc.length ? 'one' : 'match'));
  let finish = settings.default_finish || 'inlay';
  let depth = finish === 'raised' && isMesh ? clampDepth(a.thickness_mm) : (finish.startsWith('engrave') ? 0.8 : settings.default_depth);
  let relief = true, traced = null, colors = {};
  if (settings.ask_finish || isImg || isColored(a)) {
    const r = await importDialog(a, params, finish, depth, colorMode);
    if (!r) return;
    ({ finish, depth, relief, colorMode, traced, colors } = r);
  } else if (fc.length) {   // not asked: still keep different colors apart
    colorMode = 'keep'; colors = matchColors(fc);
  }
  if (traced) a = { ...a, kind: 'svg', asset: traced, name: a.name.replace(/\.[^.]+$/, '') + ' (traced)' };
  await placeDecal(a, params, finish, depth, relief, drop, colorMode, colors);
}
const clampDepth = (t) => Math.max(0.4, Math.min(3, Math.round((t || 1) * 10) / 10));
function importDialog(a, params, finish, depth, colorMode) {
  return new Promise((resolve) => {
    const dlg = $('importDlg');
    const isImg = a.kind === 'image', isMesh = a.kind === 'mesh';
    const fc = fileColors(a);
    $('impTitle').textContent = a.name;
    $('impAsk').hidden = true; $('impMain').hidden = false;
    $('impTrace').hidden = !isImg; $('impSaveSvg').hidden = !isImg;
    $('impOrigFig').hidden = !isImg;
    $('impReliefRow').hidden = true;
    $('impMeshInfo').textContent = isMesh ? `3D design, ${a.thickness_mm} mm thick. Flatten it to its outline (flat color or engraved), or raise it out of the shell.` : '';
    $('impSvgCap').textContent = isImg ? 'Traced to SVG (what gets printed)' : (isMesh ? 'Outline (top view)' : 'Design');
    $('impRemember').checked = !settings.ask_finish;
    $('impColors').hidden = false;
    $('impDetected').innerHTML = fc.length ? `— found ${fc.length} color${fc.length > 1 ? 's' : ''}: ${fc.slice(0, 8).map(swatch).join('')}` : (isMesh ? '— no colors in this file' : '');
    [...$('impColorMode').children].forEach(b => b.hidden = isMesh && !fc.length && b.dataset.cm !== 'one');
    slotOptions($('impOneColor'), params.color);
    if (isImg) {
      $('impOrig').src = a.url;
      $('tColors').value = String(Math.max(2, Math.min(6, params.colors)));
      $('tRemoveBg').checked = params.remove_bg; $('tInvert').checked = params.invert;
      $('tThreshold').value = params.threshold;
      $('tSmoothOn').checked = params.smooth > 0; $('tSmooth').value = params.smooth > 0 ? params.smooth : 0.4;
      $('tSmoothRow').hidden = !(params.smooth > 0);
    }
    let srcSvg = '', srcColors = [], mapping = {}, pTimer = null;
    const userPicked = {};   // colors the user mapped by hand (kept across re-traces)
    const showPreview = () => {
      $('impSvg').innerHTML = colorMode === 'match' ? recolorSvg(srcSvg, mapping) : srcSvg;
      renderMap();
    };
    const renderMap = () => {
      const box = $('impMap'); box.innerHTML = '';
      box.hidden = colorMode !== 'match' || !srcColors.length;
      if (box.hidden) return;
      for (const c of srcColors) {
        const row = document.createElement('div'); row.className = 'maprow';
        const sel = document.createElement('select');
        slotOptions(sel, mapping[c]);
        if (slots.length < MAX_SLOTS) { const o = document.createElement('option'); o.value = 'new'; o.textContent = `+ Add as a new filament (${colorName(c)})`; sel.appendChild(o); }
        const far = labDist(c, mapping[c]) > 35;
        row.innerHTML = `${swatch(c)}<span class="arrow">→</span>`;
        row.appendChild(sel);
        if (far) row.insertAdjacentHTML('beforeend', '<span class="near" title="No close filament loaded - pick another or add this color as a new filament">not close</span>');
        sel.onchange = () => guarded(async () => {
          if (sel.value === 'new') {
            const r = await api('/api/slots', { colors: [...slots.map(s => s[1]), c], names: [...slots.map(s => s[0]), colorName(c)] });
            slots = r.slots; renderSlots(); shapes = {};
            mapping[c] = c.toUpperCase(); userPicked[c] = mapping[c];
            status(`Added ${colorName(c)} as filament slot ${slots.length} (${slotLabel(slots.length - 1)}) — load that color in your printer.`);
          } else { mapping[c] = sel.value; userPicked[c] = sel.value; }
          showPreview();
        });
        box.appendChild(row);
      }
    };
    const refresh = () => {
      clearTimeout(pTimer);
      pTimer = setTimeout(async () => {
        params.color = $('impOneColor').value;
        try {
          let r;
          if (isImg) {
            params.remove_bg = $('tRemoveBg').checked; params.invert = $('tInvert').checked;
            params.threshold = +$('tThreshold').value;
            $('tSmoothRow').hidden = !$('tSmoothOn').checked;
            params.smooth = $('tSmoothOn').checked ? +$('tSmooth').value : 0;
            const n = colorMode === 'one' ? 1 : +$('tColors').value;
            r = await api('/api/trace', { asset: a.asset, params: { ...params, colors: n, mode: colorMode === 'one' ? 'match' : 'keep' } });
          } else {
            r = await api('/api/preview_svg', { kind: a.kind, asset: a.asset, mode: colorMode === 'one' ? 'one' : 'keep', params });
          }
          srcSvg = r.svg;
          srcColors = colorMode === 'one' ? [] : [...new Set(r.colors.map(c => c.toUpperCase()))];
          const auto = matchColors(srcColors.filter(c => !(c in userPicked)));
          mapping = {};
          for (const c of srcColors) mapping[c] = userPicked[c] || auto[c];
          showPreview();
        } catch (e) { $('impSvg').innerHTML = `<div class="warn">${esc(e.message)}</div>`; }
      }, 160);
    };
    const setMode = (m) => {
      colorMode = m;
      [...$('impColorMode').children].forEach(b => b.classList.toggle('on', b.dataset.cm === m));
      $('impOneRow').hidden = m !== 'one';
      $('tColorsRow').hidden = !isImg || m === 'one';
      $('impCmHelp').textContent = { one: 'Everything prints in the color you pick.',
        match: 'Each color gets its own filament (closest match, different colors kept apart). Change any of them above.',
        keep: 'Keeps the file\'s own colors. Colors that aren\'t loaded filaments show a pink outline — paint them with the bucket before exporting.' }[m];
      refresh();
    };
    [...$('impColorMode').children].forEach(b => b.onclick = () => setMode(b.dataset.cm));
    $('impOneColor').onchange = refresh;
    if (isImg) ['tColors', 'tRemoveBg', 'tInvert', 'tThreshold', 'tSmoothOn', 'tSmooth'].forEach(id => $(id).oninput = $(id).onchange = refresh);
    setMode(colorMode);
    const setFinish = (f) => {
      finish = f;
      [...$('impFinish').children].forEach(b => b.classList.toggle('on', b.dataset.f === f));
      $('impDepthLbl').textContent = f === 'raised' ? 'Height' : (f === 'inlay' ? 'Color depth' : 'Engrave depth');
      $('impReliefRow').hidden = !(isMesh && f === 'raised');
      if (f === 'raised' && isMesh) $('impDepth').value = clampDepth(a.thickness_mm);
      else if (f.startsWith('engrave') && +$('impDepth').value < 0.8) $('impDepth').value = 0.8;
      updLayers();
    };
    const updLayers = () => { $('impLayers').textContent = `= ${layersOf(+$('impDepth').value || 0.6)} layers at ${settings.layer_height} mm`; };
    $('impDepth').value = depth; $('impDepth').oninput = updLayers;
    [...$('impFinish').children].forEach(b => b.onclick = () => setFinish(b.dataset.f));
    setFinish(finish);
    const finishUp = async (ok) => {
      if (!ok) { dlg.oncancel = null; dlg.close(); return resolve(null); }
      const res = { finish, depth: Math.max(0.2, Math.min(3, +$('impDepth').value || 0.6)), relief: $('impRelief').checked,
        colorMode: colorMode === 'one' ? 'one' : 'keep', colors: colorMode === 'match' ? { ...mapping } : {}, traced: null };
      params.color = $('impOneColor').value;
      if (isImg) {
        try {
          const n = colorMode === 'one' ? 1 : +$('tColors').value;
          const r = await api('/api/trace', { asset: a.asset, params: { ...params, colors: n, mode: colorMode === 'one' ? 'match' : 'keep' }, save: true });
          res.traced = r.asset;
          if (colorMode === 'one') res.colorMode = 'match';
        } catch (e) { status(e.message, true); return; }
      }
      if ($('impRemember').checked || !settings.ask_finish) {
        settings.ask_finish = !$('impRemember').checked; settings.default_finish = finish; $('askFinish').checked = settings.ask_finish; saveSettings();
      }
      dlg.oncancel = null; dlg.close(); resolve(res);
    };
    dlg.oncancel = (e) => { e.preventDefault(); finishUp(false); };
    $('impOk').onclick = () => finishUp(true);
    $('impCancel').onclick = () => finishUp(false);
    $('impSaveSvg').onclick = () => guarded(async () => {
      const path = await pickSavePath('svg', stem(a.name) + '.svg'); if (!path) return;
      const n = colorMode === 'one' ? 1 : +$('tColors').value;
      const r = await api('/api/trace', { asset: a.asset, params: { ...params, colors: n, mode: colorMode === 'one' ? 'match' : 'keep' }, save: true });
      let assetId = r.asset;
      if (colorMode === 'match') {   // save the SVG in the matched filament colors
        const blob = new Blob([recolorSvg(r.svg, mapping)], { type: 'image/svg+xml' });
        assetId = (await api('/api/asset?name=' + encodeURIComponent(stem(a.name) + '.svg'), await blob.arrayBuffer(), true)).asset;
      }
      const s2 = await api('/api/save_svg', { asset: assetId, path });
      settings.last_svg = s2.saved; saveSettings(); status('Saved ' + s2.saved);
    });
    if (!dlg.open) dlg.showModal();
  });
}
async function placeDecal(a, params, finish, depth, relief, drop, colorMode, colors) {
  let view = 'top', u = null, v = null;
  if (drop) { view = drop.view; await ensureView(view); [u, v] = uvOfPoint(view, drop.point); }
  const info = await ensureView(view);
  if (u === null) { u = (info.bounds[0] + info.bounds[2]) / 2; v = (info.bounds[1] + info.bounds[3]) / 2; }
  const span = Math.min(info.bounds[2] - info.bounds[0], info.bounds[3] - info.bounds[1]);
  const style = finish === 'engrave_fill' ? 'engrave' : finish;
  const d = normalizeDecal({ id: newId(), kind: a.kind, asset: a.asset, name: a.name, view, u, v,
    width: Math.round(Math.min(40, span * 0.35)), rot: 0, mirror: false, style, depth,
    fill: finish === 'engrave_fill', floor: Math.max(0.4, settings.default_depth), relief,
    params: a.kind === 'svg' || a.kind === 'mesh' ? { color: params.color } : params, color_mode: colorMode || 'match' });
  d.colors = { ...(colors || {}) };
  d.width0 = d.width;
  await ensureShapes(d);
  project.decals.push(d);
  select(d.id); changed();
  const bad = needsPaint(d);
  status(bad.length ? `Added ${a.name}. ${bad.length} color(s) aren't loaded filaments — use the bucket (or the Colors list) to repaint them.` : `Added ${a.name}.`);
}
async function addText() {
  if (!hasModel) { status('Import a shell first.', true); return; }
  await guarded(async () => {
    const info = await ensureView('top');
    const style = settings.default_finish === 'engrave_fill' ? 'engrave' : (settings.default_finish || 'inlay');
    const d = normalizeDecal({ id: newId(), kind: 'text', name: 'Text', view: 'top',
      u: (info.bounds[0] + info.bounds[2]) / 2, v: (info.bounds[1] + info.bounds[3]) / 2,
      width: 30, rot: 0, mirror: false, style, depth: style === 'engrave' ? 0.8 : settings.default_depth,
      fill: settings.default_finish === 'engrave_fill', floor: 0.6, params: { text: 'TEXT', color: accentColor(), font: 'arialbd.ttf' } });
    d.width0 = d.width;
    await ensureShapes(d);
    project.decals.push(d); select(d.id); changed();
    $('pText').focus(); $('pText').select();
  }, 'Add text');
}
const vp = $('viewport');
['dragenter', 'dragover'].forEach(t => vp.addEventListener(t, (e) => { e.preventDefault(); vp.classList.add('dragover'); }));
['dragleave', 'drop'].forEach(t => vp.addEventListener(t, (e) => { e.preventDefault(); if (t === 'dragleave' && vp.contains(e.relatedTarget)) return; vp.classList.remove('dragover'); }));
vp.addEventListener('drop', (e) => { if (e.dataTransfer.files.length) addFiles([...e.dataTransfer.files], e); });
document.body.addEventListener('dragover', (e) => e.preventDefault());
document.body.addEventListener('drop', (e) => { if (!vp.contains(e.target)) { e.preventDefault(); if (e.dataTransfer.files.length) addFiles([...e.dataTransfer.files], null); } });
$('addFileBtn').onclick = () => $('fileInput').click();
$('fileInput').onchange = (e) => { addFiles([...e.target.files], null); e.target.value = ''; };
$('importShellBtn').onclick = () => $('shellInput').click();
$('shellInput').onchange = (e) => { if (e.target.files[0]) uploadModel(e.target.files[0]); e.target.value = ''; };
$('addTextBtn').onclick = addText;

// ------------------------------------------------------------------ selection, list, props
function select(id) {
  for (const d of selectedAll()) markView(d.view);
  selIds = new Set(id ? [id] : []); primaryId = id || null;
  for (const d of selectedAll()) markView(d.view);
  renderList(); renderProps();
}
function toggleSelect(id) {
  if (selIds.has(id)) { selIds.delete(id); if (primaryId === id) primaryId = [...selIds].pop() || null; }
  else { selIds.add(id); primaryId = id; }
  for (const v of Object.keys(viewTex)) viewTex[v].dirty = true;
  renderList(); renderProps();
}
function selectAll() { selIds = new Set(project.decals.filter(d => !d.hidden).map(d => d.id)); primaryId = [...selIds].pop() || null; for (const v of Object.keys(viewTex)) viewTex[v].dirty = true; renderList(); renderProps(); }
const finishName = (d) => ({ inlay: 'flat', raised: 'raised', engrave: d.fill ? 'engraved+color' : 'engraved', through: 'through' }[d.style]);
function reorderSel(how) {   // 'front' | 'back' | 'up' | 'down'  (later in the list = printed on top)
  const sel = project.decals.filter(d => selIds.has(d.id)); if (!sel.length) return;
  const rest = project.decals.filter(d => !selIds.has(d.id));
  if (how === 'front') project.decals = [...rest, ...sel];
  else if (how === 'back') project.decals = [...sel, ...rest];
  else {
    const a = project.decals.slice(), idx = a.map((d, i) => selIds.has(d.id) ? i : -1).filter(i => i >= 0);
    if (how === 'up') for (const i of idx.reverse()) { if (i < a.length - 1 && !selIds.has(a[i + 1].id)) [a[i], a[i + 1]] = [a[i + 1], a[i]]; }
    else for (const i of idx) { if (i > 0 && !selIds.has(a[i - 1].id)) [a[i], a[i - 1]] = [a[i - 1], a[i]]; }
    project.decals = a;
  }
  markAll(); changed();
}
function renameDecal(d) {
  const li = [...$('decalList').children].find(x => x.dataset.id === d.id); if (!li) return;
  const nm = li.querySelector('.nm'), inp = document.createElement('input');
  inp.className = 'rename'; inp.value = d.name; nm.replaceWith(inp); inp.focus(); inp.select();
  let done = false;
  const commit = (ok) => { if (done) return; done = true; const v = inp.value.trim(); if (ok && v && v !== d.name) { d.name = v.slice(0, 60); changed(); } renderList(); renderProps(); };
  inp.onkeydown = (e) => { e.stopPropagation(); if (e.key === 'Enter') commit(true); else if (e.key === 'Escape') commit(false); };
  inp.onblur = () => commit(true); inp.onclick = (e) => e.stopPropagation();
}
function renderList() {
  const ul = $('decalList'); ul.innerHTML = '';
  project.decals.forEach((d, i) => {
    const li = document.createElement('li');
    li.dataset.id = d.id;
    li.className = (selIds.has(d.id) ? 'sel ' : '') + (d.hidden ? 'hidden' : '');
    const s = getShapes(d);
    const c = d.style === 'engrave' && !d.fill ? shade(baseColor(), 0.55) : (s && s.layers[0] ? finalColors(d, s)[0][0] : (d.kind === 'paint' && d.strokes[0] ? snap(d.strokes[0].c) : '#888'));
    const ov = (checks[d.id] || {}).overlap_mm2 || 0;
    let badge = ov > 0.05 ? (settings.hole_mode === 'warn' ? '<span class="badge" title="Crosses a hole">⚠ hole</span>'
      : '<span class="badge cut" title="The part over holes is left blank">✂ holes</span>') : '';
    if (needsPaint(d).length) badge += '<span class="badge paint" title="Has colors that aren\'t loaded filaments - repaint them">🎨 repaint</span>';
    const kind = { svg: 'SVG', image: 'image', text: 'text', mesh: '3D logo', paint: 'paint' }[d.kind] || d.kind;
    li.innerHTML = `<span class="sw" style="background:${c}"></span><span class="nm" title="${esc(d.name)} (${kind}) — double-click to rename, right-click for more">${d.locked ? '<span class="lock">🔒</span> ' : ''}${esc(d.name)} <span class="muted small">· ${finishName(d)}</span></span>${badge}
      <button class="mini" data-a="up" title="Move under">▲</button><button class="mini" data-a="down" title="Move on top">▼</button>
      <button class="mini" data-a="hide" title="Hide / show">${d.hidden ? '◌' : '●'}</button>`;
    li.onclick = (e) => {
      const a = e.target.dataset && e.target.dataset.a;
      if (a === 'up' && i > 0) { [project.decals[i - 1], project.decals[i]] = [project.decals[i], project.decals[i - 1]]; changed(); markView(d.view); }
      else if (a === 'down' && i < project.decals.length - 1) { [project.decals[i + 1], project.decals[i]] = [project.decals[i], project.decals[i + 1]]; changed(); markView(d.view); }
      else if (a === 'hide') { d.hidden = !d.hidden; changed(); markView(d.view); }
      else if (e.shiftKey && primaryId && primaryId !== d.id) {   // range from the last-clicked one
        const j = project.decals.findIndex(x => x.id === primaryId), [lo, hi] = [Math.min(i, j), Math.max(i, j)];
        project.decals.slice(lo, hi + 1).forEach(x => selIds.add(x.id)); primaryId = d.id;
        for (const v of Object.keys(viewTex)) viewTex[v].dirty = true; renderProps();
      }
      else if (e.shiftKey || e.ctrlKey || e.metaKey) toggleSelect(d.id);
      else select(d.id);
      renderList();
    };
    li.ondblclick = (e) => { if (!(e.target.dataset && e.target.dataset.a)) renameDecal(d); };
    li.oncontextmenu = (e) => { e.preventDefault(); if (!selIds.has(d.id)) select(d.id); else { primaryId = d.id; renderProps(); } popup(designMenu(), e.clientX, e.clientY); };
    ul.appendChild(li);
  });
  if (!project.decals.length) ul.innerHTML = '<li class="muted">No designs yet — drag a picture or SVG onto the model, or paint on it.</li>';
  if (hasModel) {   // the shell itself is the bottom layer
    const li = document.createElement('li');
    li.className = 'shellrow' + (selIds.size ? '' : ' sel');
    li.innerHTML = `<span class="sw" style="background:${baseColor()}"></span><span class="nm" title="The imported shell / part">${esc(stem(project.model_path || 'Shell'))} <span class="muted small">· shell</span></span>`;
    li.onclick = () => select(null);
    li.oncontextmenu = (e) => { e.preventDefault(); select(null); popup(shellMenu(), e.clientX, e.clientY); };
    ul.appendChild(li);
  }
}
function renderProps() {
  const d = selected();
  const many = selIds.size > 1;
  $('noSel').hidden = !!d; $('props').hidden = !d;
  if (!d) { renderShellPanel(); return; }
  $('groupTools').hidden = !many;
  $('lockBtn').textContent = selectedAll().every(x => x.locked) ? 'Unlock' : 'Lock';
  $('propTitle').textContent = many ? `${selIds.size} designs selected` : d.name;
  $('groupInfo').hidden = !many;
  $('groupInfo').textContent = many ? 'Changes below apply to all of them. Drag any of them to move them together; the corner squares and round knob resize and rotate them as one. Shift/Ctrl+click adds or removes.' : '';
  $('singleOnly').hidden = many;
  $('textField').hidden = many || d.kind !== 'text';
  if (d.kind === 'text') $('pText').value = d.params.text;
  $('pView').value = d.view;
  $('pMirror').checked = !!d.mirror;
  [...$('pStyle').children].forEach(b => b.classList.toggle('on', selectedAll().every(x => x.style === b.dataset.style)));
  $('pDepth').value = d.depth;
  $('depthLbl').textContent = { inlay: 'Color depth', raised: 'Height', engrave: 'Engrave depth' }[d.style] || 'Depth';
  const colorMM = d.style === 'inlay' ? d.depth : (d.style === 'engrave' && d.fill ? d.floor : (d.style === 'raised' ? d.depth : 0));
  $('pLayers').textContent = colorMM ? `Color is ${colorMM.toFixed(1)} mm thick = ${layersOf(colorMM)} printed layers at ${settings.layer_height} mm.` : 'Plain engraving - no extra color.';
  $('engraveOpts').hidden = d.style !== 'engrave';
  $('pFill').checked = !!d.fill; $('pFloor').value = d.floor; $('floorField').hidden = !d.fill;
  $('reliefField').hidden = many || !(d.kind === 'mesh' && d.style === 'raised'); $('pRelief').checked = d.relief !== false;
  const s = getShapes(d);
  const nParts = s ? s.layers.reduce((n, L) => n + L.polys.length, 0) : 0;
  $('splitBtn').hidden = many || nParts < 2;
  $('saveSvgBtn').hidden = many || d.kind !== 'svg';
  const sunk = d.style === 'inlay' ? d.depth : (d.style === 'engrave' ? d.depth + (d.fill ? d.floor : 0) : 0);
  $('thickWarn').textContent = sunk > 1.8 ? `This goes ${sunk.toFixed(1)} mm into the shell. Controller shells are often only ~2.5 mm thick — check it in X-ray.` : '';
  renderPropsValues(); renderColors();
  const bad = [...new Set(selectedAll().flatMap(needsPaint))];
  $('pNeedPaint').innerHTML = bad.length ? `🎨 Not loaded filaments: ${bad.map(swatch).join('')} — repaint with the bucket or a slot above before exporting.` : '';
  const ov = (checks[d.id] || {}).overlap_mm2 || 0;
  $('pWarn').textContent = !many && ov > 0.05 ? (settings.hole_mode === 'warn'
    ? `⚠ ${ov.toFixed(1)} mm² of this design is over a hole${settings.rim_mode === 'around' ? ' or raised rim' : ''} (or the ${settings.clearance} mm gap).`
    : `✂ ${ov.toFixed(1)} mm² over holes${settings.rim_mode === 'around' ? '/rims' : ''} is left blank; the design continues around them.`) : '';
}
function renderPropsValues(skip) {
  const d = selected(); if (!d) return;
  if (!d.width0 && d.kind !== 'paint') d.width0 = d.width;
  const k = unitK(), dec = settings.unit === 'in' ? 3 : 1;
  const [w, h] = frameSize(d);
  const setv = (id, v) => { if (skip !== id && document.activeElement !== $(id)) $(id).value = v; };
  setv('pW', (w / k).toFixed(dec)); setv('pH', (h / k).toFixed(dec));
  setv('pScale', Math.round(d.width / naturalW(d) * 100));
  setv('pRot', Math.round(d.rot * 10) / 10);
  $('pUnit').value = settings.unit || 'mm';
  $('pW').step = $('pH').step = settings.unit === 'in' ? '0.01' : '0.1';
}
function renderColors() {
  const box = $('pColors'); box.innerHTML = '';
  const d = selected(); if (!d) return;
  if (selIds.size > 1) {   // paint all selected with one filament
    const row = document.createElement('div'); row.className = 'colorRow';
    const sel = document.createElement('select');
    sel.innerHTML = '<option value="">Paint all selected with…</option>';
    slots.forEach((s, i) => { const o = document.createElement('option'); o.value = s[1]; o.textContent = slotName(i); sel.appendChild(o); });
    sel.onchange = () => { if (!sel.value) return; for (const x of selectedAll()) paintWhole(x, sel.value); changed(); markAll(); };
    row.appendChild(sel); box.appendChild(row); return;
  }
  const s = getShapes(d); if (!s) return;
  if (d.style === 'engrave' && !d.fill) { box.innerHTML = '<div class="muted small">Plain engraving — the recess stays the shell color.</div>'; return; }
  const cols = finalColors(d, s);
  const used = [...new Set(cols.flat())];
  used.forEach((cur) => {
    const row = document.createElement('div'); row.className = 'colorRow';
    const sel = document.createElement('select');
    slotOptions(sel, isSlot(cur) ? cur : null);
    if (!isSlot(cur)) { const o = document.createElement('option'); o.value = ''; o.textContent = `${cur} (not loaded — pick a slot)`; o.selected = true; sel.prepend(o); }
    sel.onchange = () => { if (!sel.value) return; recolorAll(d, cur, sel.value); changed(); markView(d.view); renderColors(); renderList(); renderProps(); };
    row.innerHTML = swatch(cur) + (used.length > 1 ? `<span class="muted small">${s.layers.length > 1 || used.length > 1 ? 'color' : ''}</span>` : '');
    row.appendChild(sel); box.appendChild(row);
  });
}
function recolorAll(d, from, to) {   // every shape currently showing `from` becomes `to`
  const s = getShapes(d); if (!s) return;
  const cols = finalColors(d, s);
  s.layers.forEach((L, li) => { if (cols[li].every(c => c.toUpperCase() === from.toUpperCase())) d.colors[L.color.toUpperCase()] = to; });
  d.fills = (d.fills || []).map(f => (snap(f.c).toUpperCase() === from.toUpperCase() ? { ...f, c: to } : f));
  const cols2 = finalColors(d, s);   // shapes still showing `from` (mixed layers): fill them individually
  s.layers.forEach((L, li) => L.polys.forEach((poly, pi) => {
    if (cols2[li][pi].toUpperCase() === from.toUpperCase()) {
      const [x, y] = interiorPoint(poly);
      d.fills.push({ x: x / REF_W, y: y / REF_W, c: to });
    }
  }));
}
function paintWhole(d, to) { const s = getShapes(d); d.fills = []; if (s) s.layers.forEach(L => { d.colors[L.color.toUpperCase()] = to; }); if (d.kind === 'paint') d.strokes.forEach(st => { st.c = to; }); }
function interiorPoint(poly) {   // a point inside a polygon (not in a hole)
  const xs = poly.o.map(p => p[0]), ys = poly.o.map(p => p[1]);
  const [x0, x1, y0, y1] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
  for (let n = 3; n < 40; n += 2) for (let i = 1; i < n; i++) for (let j = 1; j < n; j++) {
    const x = x0 + (x1 - x0) * i / n, y = y0 + (y1 - y0) * j / n;
    if (polyContains(poly, x, y)) return [x, y];
  }
  return [(x0 + x1) / 2, (y0 + y1) / 2];
}
function forSel(fn) { for (const d of selectedAll()) { fn(d); markView(d.view); } changed(); }
function bindNum(id, fn, all) { $(id).addEventListener('input', () => { const v = parseFloat($(id).value); if (!isFinite(v)) return; if (all) forSel(d => fn(d, v)); else { const d = selected(); if (!d) return; fn(d, v); markView(d.view); changed(); } }); }
const unitK = () => (settings.unit === 'in' ? 25.4 : 1);
const naturalW = (d) => (d.kind === 'paint' ? (d.base_w || d.width) : (d.width0 || d.width));
bindNum('pW', (d, v) => { d.width = Math.max(0.5, Math.min(1000, v * unitK())); renderPropsValues('pW'); });
bindNum('pH', (d, v) => { const [w, h] = frameSize(d); d.width = Math.max(0.5, Math.min(1000, v * unitK() * w / Math.max(1e-6, h))); renderPropsValues('pH'); });
bindNum('pScale', (d, v) => { d.width = Math.max(0.5, Math.min(1000, naturalW(d) * v / 100)); renderPropsValues('pScale'); });
bindNum('pRot', (d, v) => { d.rot = v; });
$('pUnit').onchange = () => { settings.unit = $('pUnit').value; saveSettings(); renderPropsValues(); };
document.querySelectorAll('.rotbtns [data-r]').forEach(b => b.onclick = () => rotateSel(+b.dataset.r));
function rotateSel(deg) {   // one design turns in place; several turn together around their middle
  const ds = groupSel();
  if (selIds.size > 1 && ds.length > 1) groupRotate(ds, deg, boxOf(ds).c);
  else for (const d of selectedAll()) { if (d.locked) continue; d.rot = ((d.rot + deg) % 360 + 540) % 360 - 180; markView(d.view); }
  changed(); renderPropsValues();
}
document.querySelectorAll('#groupTools [data-gs]').forEach(b => b.onclick = () => { const ds = groupSel(); if (ds.length) { groupScale(ds, +b.dataset.gs, boxOf(ds).c); changed(); renderPropsValues(); } });
document.querySelectorAll('#groupTools [data-al]').forEach(b => b.onclick = () => alignSel(b.dataset.al));
$('centerBtn').onclick = centerSel;
$('lockBtn').onclick = () => lockSel();
function lockSel(on) {
  const all = selectedAll(); if (!all.length) return;
  const v = on === undefined ? !all.every(d => d.locked) : on;
  all.forEach(d => { d.locked = v; });
  changed(); renderList(); renderProps();
  status(v ? 'Locked — it stays put until you unlock it (right-click or the Unlock button).' : 'Unlocked.');
}
function renderShellPanel() {
  $('shellColorField').hidden = !hasModel;
  if (!hasModel) { $('shellInfo').textContent = 'Import a shell or part to start (File menu, or drop an STL / OBJ / 3MF on the window).'; return; }
  const bb = mesh && mesh.geometry.boundingBox;
  const dim = bb ? [bb.max.x - bb.min.x, bb.max.y - bb.min.y, bb.max.z - bb.min.z].map(x => x.toFixed(1)).join(' × ') + ' mm' : '';
  $('shellInfo').innerHTML = `<b>${esc(stem(project.model_path || 'Shell'))}</b><br>${dim}<br>${project.decals.length} design${project.decals.length === 1 ? '' : 's'}`;
  slotOptions($('shellColor'), baseColor());
}
$('shellColor').onchange = () => { project.base_color = $('shellColor').value; renderSlots(); markAll(); changed(); };
bindNum('pDepth', (d, v) => { d.depth = Math.max(0.2, Math.min(3, v)); }, true);
bindNum('pFloor', (d, v) => { d.floor = Math.max(0.2, Math.min(2, v)); }, true);
$('pDepth').addEventListener('change', renderProps); $('pFloor').addEventListener('change', renderProps);
$('pMirror').onchange = () => { forSel(d => { d.mirror = $('pMirror').checked; }); };
$('pFill').onchange = () => { forSel(d => { d.fill = $('pFill').checked; }); renderProps(); renderList(); };
$('pRelief').onchange = () => { const d = selected(); d.relief = $('pRelief').checked; changed(); };
$('pView').onchange = async () => {
  const d = selected(); const old = d.view; d.view = $('pView').value;
  await guarded(async () => { const info = await ensureView(d.view); d.u = (info.bounds[0] + info.bounds[2]) / 2; d.v = (info.bounds[1] + info.bounds[3]) / 2; });
  markView(old); markView(d.view); changed(); setCamera(d.view);
};
[...$('pStyle').children].forEach(b => b.onclick = () => {
  forSel(d => { const was = d.style; d.style = b.dataset.style; if (was !== d.style) d.depth = d.style === 'engrave' ? 0.8 : settings.default_depth; });
  renderProps(); renderList();
});
let textTimer = null;
$('pText').addEventListener('input', () => {
  const d = selected(); if (!d) return;
  clearTimeout(textTimer);
  textTimer = setTimeout(async () => {
    d.params.text = $('pText').value || ' '; d.name = d.params.text.slice(0, 24);
    await guarded(async () => { await ensureShapes(d); markView(d.view); changed(); renderProps(); renderList(); }, 'Update text');
  }, 250);
});
$('delBtn').onclick = deleteSel;
$('dupBtn').onclick = duplicateSel;
$('splitBtn').onclick = () => { const d = selected(); if (!d) return; guarded(async () => {
  const r = await api('/api/split', { decal: d });
  const parts = r.decals.map(normalizeDecal);
  parts.forEach(p => { p.width0 = p.width; });
  for (const p of parts) await ensureShapes(p);
  const i = project.decals.indexOf(d);
  project.decals.splice(i, 1, ...parts);
  selIds = new Set(parts.map(p => p.id)); primaryId = parts[0].id;
  markAll(); changed();
  status(`Split into ${parts.length} parts — click one to move, resize or paint it on its own (all are selected now).`);
}, 'Split'); };
$('saveSvgBtn').onclick = () => { const d = selected(); if (d && d.asset) guarded(async () => {
  const path = await pickSavePath('svg', stem(d.name) + '.svg'); if (!path) return;
  const r = await api('/api/save_svg', { asset: d.asset, path }); settings.last_svg = r.saved; saveSettings(); status('Saved ' + r.saved);
}); };
function deleteSel() {
  if (!selIds.size) return;
  for (const d of selectedAll()) markView(d.view);
  project.decals = project.decals.filter(x => !selIds.has(x.id)); selIds = new Set(); primaryId = null;
  changed(); renderList(); renderProps();
}
function duplicateSel() {
  const copies = selectedAll().map(d => { const c = JSON.parse(JSON.stringify(d)); c.id = newId(); c.u += 5; c.v -= 5; return c; });
  project.decals.push(...copies);
  selIds = new Set(copies.map(c => c.id)); primaryId = copies.length ? copies[copies.length - 1].id : null;
  for (const c of copies) { lastShapes[c.id] = getShapes(decalById(c.id)) ; markView(c.view); }
  changed(); renderList(); renderProps();
}
window.addEventListener('keydown', (e) => {
  if (['INPUT', 'SELECT', 'TEXTAREA'].includes(document.activeElement.tagName) || document.querySelector('dialog[open]')) return;
  const ctrl = e.ctrlKey || e.metaKey;
  if (ctrl && (e.key === 'z' || e.key === 'Z')) { e.preventDefault(); e.shiftKey ? redo() : undo(); return; }
  if (ctrl && (e.key === 'y' || e.key === 'Y')) { e.preventDefault(); redo(); return; }
  if (ctrl && (e.key === 'a' || e.key === 'A')) { e.preventDefault(); selectAll(); return; }
  if (!ctrl) {
    const t = { v: 'select', p: 'pencil', b: 'brush', g: 'bucket', e: 'eraser', i: 'eyedrop' }[e.key.toLowerCase()];
    if (t && hasModel) { setTool(t); return; }
    if (e.key === 'x' || e.key === 'X') { setViewMode(viewMode === 'xray' ? 'design' : 'xray'); return; }
    if (e.key === '3') { setViewMode(viewMode === 'real' ? 'design' : 'real'); return; }
  }
  const all = selectedAll(); if (!all.length) return;
  const step = e.shiftKey ? 5 : 0.5;
  let hit = true;
  switch (e.key) {
    case 'Delete': case 'Backspace': deleteSel(); return;
    case 'F2': { const d = selected(); if (d) renameDecal(d); return; }
    case ']': reorderSel(e.shiftKey ? 'front' : 'up'); return;
    case '[': reorderSel(e.shiftKey ? 'back' : 'down'); return;
    case 'Escape': select(null); return;
    case 'ArrowLeft': all.forEach(d => { if (!d.locked) d.u -= step; }); break;
    case 'ArrowRight': all.forEach(d => { if (!d.locked) d.u += step; }); break;
    case 'ArrowUp': all.forEach(d => { if (!d.locked) d.v += step; }); break;
    case 'ArrowDown': all.forEach(d => { if (!d.locked) d.v -= step; }); break;
    case 'r': case 'R': e.preventDefault(); rotateSel(e.shiftKey ? -15 : 15); return;
    case '+': case '=': case '-': case '_': {
      const k = (e.key === '+' || e.key === '=') ? 1.05 : 1 / 1.05, ds = groupSel();
      if (selIds.size > 1 && ds.length > 1) groupScale(ds, k, boxOf(ds).c);
      else all.forEach(d => { if (!d.locked) d.width = Math.max(2, Math.min(400, d.width * k)); });
      break;
    }
    case 'd': case 'D': if (ctrl) { e.preventDefault(); duplicateSel(); return; } hit = false; break;
    default: hit = false;
  }
  if (hit) { e.preventDefault(); all.forEach(d => markView(d.view)); renderPropsValues(); changed(); }
});

// ------------------------------------------------------------------ views: design / real 3D / x-ray
let viewMode = 'design', xrayOn = false, xrayTimer = null, xraySeq = 0;
function setViewMode(m) {
  if (!hasModel) return;
  viewMode = m; xrayOn = m !== 'design';
  [...$('viewMode').children].forEach(b => b.classList.toggle('on', b.dataset.vm === m));
  if (xrayOn) refreshXray(); else clearXray();
}
const toggleXray = () => setViewMode(viewMode === 'xray' ? 'design' : 'xray');
function clearXray() {
  xrayGroup.children.slice().forEach(o => { o.geometry.dispose(); o.material.dispose(); xrayGroup.remove(o); });
  if (mesh) mesh.visible = true;
  $('xrayLegend').hidden = true;
}
async function refreshXray() {
  const seq = ++xraySeq;
  await guarded(async () => {
    status(viewMode === 'real' ? 'Real 3D: building the printed shape…' : 'X-ray: building the real printed parts…');
    const buf = await api('/api/xray', { project, settings });
    if (seq !== xraySeq || !xrayOn) return;
    const dv = new DataView(buf);
    const hl = dv.getUint32(0, true);
    const head = JSON.parse(new TextDecoder().decode(new Uint8Array(buf, 4, hl)));
    let off = 4 + hl;
    clearXray();
    const legend = [], real = viewMode === 'real';
    for (const p of head.parts) {
      const pos = new Float32Array(buf.slice(off, off + p.nv * 12)); off += p.nv * 12;
      const idx = new Uint32Array(buf.slice(off, off + p.nf * 12)); off += p.nf * 12;
      let g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
      g.setIndex(new THREE.BufferAttribute(idx, 1));
      if (real) g = g.toNonIndexed();   // crisp edges so recesses and raised parts read clearly
      g.computeVertexNormals();
      const isShell = p.kind === 'base';
      let mat;
      const col = rawColor(p.color);
      if (real) mat = new THREE.MeshStandardMaterial({ color: col, roughness: 0.7, metalness: 0.0, side: THREE.DoubleSide });
      else mat = isShell
        ? new THREE.MeshLambertMaterial({ color: col, transparent: true, opacity: 0.16, depthWrite: false, side: THREE.DoubleSide })
        : new THREE.MeshLambertMaterial({ color: col, emissive: col.clone().multiplyScalar(0.25), side: THREE.DoubleSide });
      const m = new THREE.Mesh(g, mat);
      m.renderOrder = isShell && !real ? 2 : 1;
      xrayGroup.add(m);
      legend.push(`<div>${swatch(p.color)}${esc(p.name)}${isShell && !real ? ' (see-through)' : ''}</div>`);
    }
    if (mesh) mesh.visible = false;
    $('xrayLegend').innerHTML = `<b>${real ? 'Real 3D' : 'X-ray'}</b> — the actual printed parts<br>` + legend.join('') + (head.notes.length ? `<div class="warn">${head.notes.map(esc).join('\n')}</div>` : '');
    $('xrayLegend').hidden = false;
    status(real ? 'Real 3D: engraved designs are sunk in, raised ones stand out. Click Design to edit.' : 'X-ray ready. Rotate the view to see how deep each color goes. Click Design to edit.');
  }, 'Preview');
}
[...$('viewMode').children].forEach(b => b.onclick = () => setViewMode(b.dataset.vm));
const realLight = new THREE.HemisphereLight(0xffffff, 0x404050, 0.6);
scene.add(realLight);

// ------------------------------------------------------------------ rim editing (click holes)
let rimEdit = false;
function rimClick(ev) {
  setRay(ev);
  for (const view of Object.keys(viewInfo)) {
    const info = viewInfo[view]; if (!info.hole_rims) continue;
    const uv = uvOnPlane(view); if (!uv) continue;
    const hit = info.hole_rims.find(h => ringContains(h.o, uv[0], uv[1]));
    if (!hit) continue;
    project.rim_overrides = (project.rim_overrides || []).filter(o => !(o.view === view && ringContains(hit.o, o.u, o.v)));
    project.rim_overrides.push({ view, u: uv[0], v: uv[1], on: !hit.rim });
    status(hit.rim ? 'Rim turned off for that hole.' : 'Rim turned on for that hole.');
    refreshRims();
    return;
  }
  status('Click inside a hole to switch its rim on or off.');
}
async function refreshRims() {
  await guarded(async () => { for (const v of Object.keys(viewInfo)) await ensureView(v, true); });
  markAll(); changed();
}
$('rimEditBtn').onclick = () => {
  rimEdit = !rimEdit;
  $('rimEditBtn').classList.toggle('on', rimEdit);
  $('rimEditInfo').textContent = rimEdit ? 'Click a hole on the model. Click again to undo. Detected rims show dotted.' : '';
  if (rimEdit) setTool('select');
  for (const v of Object.keys(viewTex)) viewTex[v].dirty = true;
};

// ------------------------------------------------------------------ global settings
function renderSlots() {
  const box = $('slots'); box.innerHTML = '';
  slots.forEach((s, i) => {
    const row = document.createElement('div'); row.className = 'slot';
    row.innerHTML = `<span class="n">${i + 1}</span><span class="unit">${slotLabel(i)}</span><input type="color" value="${s[1]}"><input value="${esc(s[0])}">` +
      (slots.length > 1 ? `<button class="rm" title="Remove this slot">✕</button>` : '');
    const rm = row.querySelector('.rm');
    if (rm) rm.onclick = () => { readSlotRows(); slots.splice(i, 1); renderSlots(); status('Slot removed - click Save colors to keep it.'); };
    box.appendChild(row);
  });
  $('addSlot').disabled = slots.length >= MAX_SLOTS;
  $('printer').value = settings.printer || 'anycubic';
  const bc = $('baseColor');
  if (!project.base_color || !slots.some(s => s[1].toUpperCase() === project.base_color.toUpperCase())) project.base_color = slots[slots.length - 1][1];
  slotOptions(bc, project.base_color);
  renderSwatches();
}
function readSlotRows() {
  slots = [...$('slots').children].map(r => [r.querySelector('input:not([type=color])').value.trim() || 'color', r.querySelector('input[type=color]').value.toUpperCase()]);
}
$('addSlot').onclick = () => {
  readSlotRows();
  if (slots.length >= MAX_SLOTS) return;
  const palette = { '#E02020': 'red', '#20A040': 'green', '#F08020': 'orange', '#8030C0': 'purple', '#F070B0': 'pink', '#808080': 'gray', '#20C0E0': 'cyan', '#D4AF37': 'gold', '#FFFFFF': 'white', '#151515': 'black', '#F0D020': 'yellow', '#2050E0': 'blue' };
  const used = new Set(slots.map(s => s[1].toUpperCase()));
  const c = Object.keys(palette).find(p => !used.has(p)) || '#808080';
  slots.push([palette[c] || 'color', c]);
  renderSlots(); status('Added a slot - set its color and click Save colors.');
};
$('printer').onchange = () => { settings.printer = $('printer').value; saveSettings(); readSlotRows(); renderSlots(); renderProps(); };
$('saveSlots').onclick = () => guarded(async () => {
  readSlotRows();
  const oldBase = slotOf(baseColor());
  const r = await api('/api/slots', { colors: slots.map(s => s[1]), names: slots.map(s => s[0]) });
  slots = r.slots; shapes = {};
  project.base_color = slots[Math.min(oldBase, slots.length - 1)][1];
  for (const d of project.decals) await ensureShapes(d);
  renderSlots(); markAll(); changed(); status('Slot colors saved — the Bionic shell-designer agent uses them too.');
}, 'Save slots');
$('baseColor').onchange = () => { project.base_color = $('baseColor').value; markAll(); changed(); };
function updateBase() { if (project.base_color) material.uniforms.baseColor.value.set(project.base_color); }
function renderSettings() {
  [...$('holeMode').children].forEach(b => b.classList.toggle('on', b.dataset.mode === settings.hole_mode));
  if (settings.rim_mode === 'inside') { settings.rim_mode = 'color'; settings.hole_walls = true; }   // older setting
  [...$('rimMode').children].forEach(b => b.classList.toggle('on', b.dataset.rim === settings.rim_mode));
  $('holeWalls').checked = !!settings.hole_walls;
  $('clearance').value = settings.clearance;
  $('layerH').value = settings.layer_height; $('defDepth').value = settings.default_depth;
  $('askFinish').checked = settings.ask_finish;
  $('brushSize').value = brushSize; $('sizeVal').textContent = brushSize.toFixed(1) + ' mm';
  $('depthHelp').textContent = `${settings.default_depth} mm of color = ${layersOf(settings.default_depth)} layers. More layers = stronger, more solid color.`;
  $('holeHelp').textContent = settings.hole_mode === 'cut'
    ? 'Designs keep going past the holes. ' + (settings.hole_walls ? 'At each hole the color stops cleanly at the edge and runs straight down the wall. ' : 'A clean blank gap is left around each hole. ')
      + (settings.rim_mode === 'around' ? 'Raised rims get a blank outline.' : 'Raised rims are colored.')
    : 'Keep design whole: nothing is trimmed off at holes (designs crossing one get a red dashed outline).' + (settings.hole_walls ? ' Hole walls are colored straight down.' : '');
}
async function settingChanged(refetchViews) {
  renderSettings(); saveSettings(); markDirty();
  if (refetchViews) await guarded(async () => { for (const v of Object.keys(viewInfo)) await ensureView(v, true); });
  markAll(); scheduleCheck();
  if (xrayOn) scheduleXray();
}
[...$('holeMode').children].forEach(b => b.onclick = () => { settings.hole_mode = b.dataset.mode; settingChanged(true); });
[...$('rimMode').children].forEach(b => b.onclick = () => { settings.rim_mode = b.dataset.rim; settingChanged(true); });
$('holeWalls').onchange = () => { settings.hole_walls = $('holeWalls').checked; settingChanged(true); };
$('clearance').addEventListener('change', () => { settings.clearance = Math.max(0, Math.min(5, parseFloat($('clearance').value) || 0)); settingChanged(true); });
$('layerH').addEventListener('change', () => { settings.layer_height = Math.max(0.04, Math.min(0.4, parseFloat($('layerH').value) || 0.2)); settingChanged(false); });
$('defDepth').addEventListener('change', () => { settings.default_depth = Math.max(0.2, Math.min(3, parseFloat($('defDepth').value) || 0.6)); settingChanged(false); });
$('askFinish').onchange = () => { settings.ask_finish = $('askFinish').checked; saveSettings(); };
document.querySelectorAll('[data-view]').forEach(b => b.onclick = async () => { if (!hasModel) return; await guarded(() => ensureView(b.dataset.view)); setCamera(b.dataset.view); });
document.querySelectorAll('[data-rot]').forEach(b => b.onclick = () => rotateModel({ axis: b.dataset.rot, deg: 90 }));
$('autoFace').onclick = () => rotateModel({ auto: true });
$('resetRot').onclick = () => rotateModel({ reset: true });
$('loadBtn').onclick = () => { const p = $('modelPath').value.trim().replace(/^"|"$/g, ''); if (p) openModel(p); };
$('modelPath').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('loadBtn').click(); });

// ------------------------------------------------------------------ save / checks
let saveTimer = null, checkTimer = null;
function changed() {
  markDirty();
  recordHistory();
  clearTimeout(saveTimer);
  saveTimer = setTimeout(saveNow, 600);
  scheduleCheck();
  if (xrayOn) scheduleXray();
}
function saveNow() { api('/api/save', { project }).catch(() => {}); }
function saveSettings() { api('/api/save', { settings }).catch(() => {}); }
function scheduleXray() { clearTimeout(xrayTimer); xrayTimer = setTimeout(refreshXray, 700); }
function scheduleCheck() {
  clearTimeout(checkTimer);
  checkTimer = setTimeout(async () => {
    if (!hasModel || !project.decals.length) { checks = {}; renderList(); return; }
    try {
      checks = await api('/api/check', { project, settings });
      renderList(); renderProps();
      if (settings.hole_mode === 'warn' || wallsOn()) for (const v of Object.keys(viewTex)) viewTex[v].dirty = true;
    } catch (e) { /* transient */ }
  }, 450);
}

// ------------------------------------------------------------------ export
async function pickSavePath(kind, name) {   // native File Explorer 'Save As'
  const last = kind === '3mf' ? (project.export_path || '') : kind === 'svg' ? (settings.last_svg || '') : (project.project_file || settings.last_project || '');
  const r = await api('/api/save_dialog', { kind, name, last });
  if (r.path) return r.path;
  if (r.cancelled) return null;
  const p = prompt({ '3mf': 'Save the 3MF as:', svg: 'Save the SVG as:', shellproj: 'Save the project as:' }[kind], r.suggest || name);
  return p ? p.trim().replace(/^"|"$/g, '') : null;
}
function showLastExport() { $('lastExport').textContent = project.export_path ? 'Last: ' + project.export_path : ''; $('lastExport').title = project.export_path || ''; }
let lastExport = null;
$('exportBtn').onclick = () => guarded(async () => {
  if (!hasModel) throw new Error('Import a shell first.');
  const needing = project.decals.filter(d => !d.hidden && needsPaint(d).length);
  if (needing.length) {
    select(needing[0].id); setTool('bucket');
    throw new Error(`"${needing[0].name}"${needing.length > 1 ? ` and ${needing.length - 1} more` : ''} still have colors that aren't loaded filaments (pink outlines). Repaint them with the bucket or a slot in the Colors list.`);
  }
  const warnN = project.decals.filter(d => !d.hidden && ((checks[d.id] || {}).overlap_mm2 || 0) > 0.05).length;
  if (settings.hole_mode === 'warn' && warnN &&
      !confirm(`${warnN} design(s) cross a hole. Export anyway? (Anything over an opening won't print.)`)) return;
  const path = await pickSavePath('3mf', stem(project.model_path) + '_designed.3mf');
  if (!path) { status('Export cancelled.'); return; }
  project.export_path = path; showLastExport();
  status('Building the 3MF… (a few seconds)');
  const r = await api('/api/export', { project, settings });
  lastExport = r.saved;
  const rows = r.objects.flatMap(o => o.parts).map(p => `<tr><td>${swatch(p.color)} ${esc(p.part)}</td><td>${esc(slotName(p.slot - 1))}</td></tr>`).join('');
  const notes = [...(r.notes || []), ...(r.warnings || [])];
  $('exportBody').innerHTML = `<div>Saved to <code>${esc(r.saved)}</code></div>
    <table><tr><th>Part</th><th>Prints with</th></tr>${rows}</table>
    ${notes.length ? '<div class="warn">' + notes.map(esc).join('\n') + '</div>' : ''}
    <div class="muted small">Open it in your slicer (Bambu Studio, OrcaSlicer, Anycubic Slicer Next) — every part is already on its filament slot.</div>`;
  $('exportDlg').showModal();
  status('Exported ' + r.saved);
}, 'Export');
$('closeDlg').onclick = () => $('exportDlg').close();
$('showFolder').onclick = () => lastExport && api('/api/open_folder', { path: lastExport }).catch(() => {});


// ------------------------------------------------------------------ project files (.shellproj)
let recent = [];
const projName = () => project.project_file ? stem(project.project_file) : 'Untitled';
function markDirty() { if (!project.dirty) { project.dirty = true; renderProject(); } }
function renderProject() {
  const nm = projName();
  $('projTitle').innerHTML = hasModel ? esc(nm) + (project.dirty ? ' <span class="dot" title="Unsaved changes">●</span>' : '') : '';
  $('projTitle').title = project.project_file || 'Not saved yet — File ▸ Save keeps this project so you can reopen it later';
  $('saveBtn').classList.toggle('primary', !!project.dirty && hasModel);
  document.title = (project.project_file ? nm + (project.dirty ? ' ●' : '') + ' – ' : '') + 'Shell Studio';
}
const whenText = (t) => {
  if (!t) return '';
  const d = new Date(t * 1000), now = new Date();
  if (d.toDateString() === now.toDateString()) return 'Today ' + d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  return d.toLocaleDateString([], { month: 'short', day: 'numeric', year: d.getFullYear() === now.getFullYear() ? undefined : 'numeric' });
};
function projectImages() {   // [preview for the file, small thumbnail for the recent list], framed from the top
  const pos = camera.position.clone(), tgt = controls.target.clone();
  if (hasModel) setCamera('top');
  for (const v of Object.keys(viewTex)) if (viewTex[v].dirty) drawView(v);
  renderer.render(scene, camera);
  const src = renderer.domElement, out = [];
  for (const w of [640, 160]) {
    const k = Math.min(1, w / src.width), c = document.createElement('canvas');
    c.width = Math.round(src.width * k); c.height = Math.round(src.height * k);
    c.getContext('2d').drawImage(src, 0, 0, c.width, c.height);
    out.push(c.toDataURL('image/jpeg', w > 200 ? 0.85 : 0.75));
  }
  camera.position.copy(pos); controls.target.copy(tgt); controls.update();
  return out;
}
function ask(message, buttons) {   // small choice dialog -> the button's label, or null (Cancel / Esc)
  return new Promise((resolve) => {
    const dlg = $('askDlg');
    $('askMsg').textContent = message;
    const row = $('askBtns'); row.innerHTML = '';
    buttons.forEach((label, i) => {
      const b = document.createElement('button'); b.textContent = label;
      if (i === 0) b.className = 'primary';
      b.onclick = () => { dlg.oncancel = null; dlg.close(); resolve(label === 'Cancel' ? null : label); };
      row.appendChild(b);
    });
    dlg.oncancel = (e) => { e.preventDefault(); dlg.oncancel = null; dlg.close(); resolve(null); };
    dlg.showModal();
  });
}
async function saveProjectFile(saveAs = false) {
  if (!hasModel) throw new Error('Import a shell first — a project is a shell plus its designs.');
  let path = !saveAs && project.project_file;
  if (!path) {
    const base = project.project_file ? stem(project.project_file) + (saveAs ? ' copy' : '') : stem(project.model_path) + ' design';
    path = await pickSavePath('shellproj', base + '.shellproj');
    if (!path) { status('Save cancelled.'); return false; }
  }
  status('Saving project…');
  const [thumb, thumb_small] = projectImages();
  const r = await api('/api/project_save', { project, settings, path, thumb, thumb_small });
  project.project_file = r.path; project.dirty = false;
  settings.last_project = r.path; saveSettings();
  saveNow();                                    // the auto-save remembers which file this is
  recent = r.recent || recent; renderProject();
  status(`Saved project ${r.path}` + (r.warnings.length ? ' — ' + r.warnings.join(' ') : ''), !!r.warnings.length);
  return true;
}
async function maybeSaveFirst() {   // true = go ahead
  if (!hasModel || !project.dirty || (!project.decals.length && !project.project_file)) return true;
  const pick = await ask(`Save changes to "${projName()}" first?`, ['Save', "Don't save", 'Cancel']);
  if (pick === 'Save') return await saveProjectFile(false);
  return pick === "Don't save";
}
const sameSlots = (a, b) => a.length === b.length && a.every((s, i) => String(s[1]).toUpperCase() === String(b[i][1]).toUpperCase());
async function openProject(path, upload) {
  await guarded(async () => {
    if (!(await maybeSaveFirst())) return;
    status('Opening project…');
    const r = upload ? await api('/api/project_upload?name=' + encodeURIComponent(upload.name), await upload.arrayBuffer(), true)
                     : await api('/api/project_open', { path });
    settings = { ...settings, ...r.settings };
    if (r.project_slots && r.project_slots.length && !sameSlots(r.project_slots, slots)) {
      const list = r.project_slots.map((x, i) => `  ${i + 1}. ${x[0]}`).join('\n');
      const pick = await ask(`This project was made with different filaments:\n${list}\n\nLoad them into your filament slots? (Your designs keep their colors either way — with your own slots, colors you don't have show a pink outline to repaint.)`,
        ['Use the project\'s filaments', 'Keep my filaments']);
      if (pick === 'Use the project\'s filaments') {
        slots = (await api('/api/slots', { colors: r.project_slots.map(x => x[1]), names: r.project_slots.map(x => x[0]) })).slots;
        if (r.project_printer) { settings.printer = r.project_printer; saveSettings(); }
      }
    }
    recent = r.recent || recent;
    renderSettings();
    await afterModelLoaded(r);
    if (r.project_file === null) project.project_file = null;   // picked in the browser: Save asks where to put it
    project.dirty = false; saveNow(); renderProject();
    status(`Opened project "${r.name}"` + (r.saved ? ` (saved ${r.saved})` : '') + '.');
  }, 'Open project');
}
async function newProject() {
  await guarded(async () => {
    if (!hasModel) throw new Error('Import a shell first.');
    if (!(await maybeSaveFirst())) return;
    project.decals = []; project.project_file = null; project.export_path = '';
    selIds = new Set(); primaryId = null; checks = {};
    changed(); resetHistory();
    project.dirty = false;
    markAll(); renderList(); renderProps(); showLastExport(); renderProject();
    api('/api/save', { project, title: null }).catch(() => {});
    if (xrayOn) refreshXray();
    status('New project on this shell. Add designs, then Save to keep it.');
  });
}
async function pollInbox() {   // a .shellproj double-clicked while Shell Studio is open lands here
  if (document.querySelector('dialog[open]')) return;
  try { const r = await api('/api/inbox'); if (r.open) openProject(r.open); } catch (e) { /* server busy */ }
}
function openProjectDialog() {
  return guarded(async () => {
    const r = await api('/api/project_dialog', { last: project.project_file || settings.last_project || '' });
    if (r.path) return openProject(r.path);
    if (r.unsupported) $('projFile').click();
  }, 'Open project');
}
$('saveBtn').onclick = () => guarded(() => saveProjectFile(false), 'Save project');
$('projFile').onchange = () => { const f = $('projFile').files[0]; $('projFile').value = ''; if (f) openProject(null, f); };
window.addEventListener('keydown', (e) => {   // Ctrl+S / Ctrl+Shift+S / Ctrl+O work everywhere, even while typing
  if (!(e.ctrlKey || e.metaKey) || document.querySelector('dialog[open]')) return;
  const k = e.key.toLowerCase();
  if (k === 's') { e.preventDefault(); e.stopImmediatePropagation(); guarded(() => saveProjectFile(e.shiftKey), 'Save project'); }
  else if (k === 'o') { e.preventDefault(); e.stopImmediatePropagation(); openProjectDialog(); }
  else if (k === 'e') { e.preventDefault(); e.stopImmediatePropagation(); $('exportBtn').click(); }
  else if (k === 'n' && !e.shiftKey) { e.preventDefault(); e.stopImmediatePropagation(); newProject(); }
}, true);


// ------------------------------------------------------------------ menus (menu bar + right-click)
let appVersion = '';
const isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
const MOD = isMac ? '⌘' : 'Ctrl+';
let openMenus = [];
function closeMenus(from = 0) { openMenus.splice(from).forEach(m => m.remove()); if (!openMenus.length) document.querySelectorAll('#menubar button.open').forEach(b => b.classList.remove('open')); }
function popup(items, x, y, level = 0) {   // items: '-' | {hd} | {label, key, act, off, check, sw, sub}
  closeMenus(level);
  const m = document.createElement('div'); m.className = 'menu';
  for (const it of items) {
    if (!it) continue;
    if (it === '-') { m.insertAdjacentHTML('beforeend', '<div class="sep"></div>'); continue; }
    if (it.hd) { m.insertAdjacentHTML('beforeend', `<div class="hd">${esc(it.hd)}</div>`); continue; }
    const el = document.createElement('div'); el.className = 'mi' + (it.off ? ' off' : '');
    el.innerHTML = `<span class="ck">${it.check ? '✓' : (it.sw ? `<span class="sw" style="background:${it.sw}"></span>` : '')}</span><span class="lb">${esc(it.label)}</span>` +
      (it.sub ? '<span class="key">▸</span>' : (it.key ? `<span class="key">${esc(it.key)}</span>` : ''));
    if (it.title) el.title = it.title;
    const openSub = () => { [...m.children].forEach(c => c.classList.remove('open')); el.classList.add('open'); const r = el.getBoundingClientRect(); popup(it.sub, r.right - 2, r.top - 4, level + 1); };
    el.onmouseenter = () => { if (it.sub) openSub(); else { closeMenus(level + 1); [...m.children].forEach(c => c.classList.remove('open')); } };
    el.onclick = (e) => { e.stopPropagation(); if (it.sub) return openSub(); closeMenus(); try { it.act && it.act(); } catch (err) { status(err.message, true); } };
    m.appendChild(el);
  }
  document.body.appendChild(m);
  const r = m.getBoundingClientRect();
  m.style.left = Math.max(4, Math.min(x, innerWidth - r.width - 6)) + 'px';
  m.style.top = Math.max(4, Math.min(y, innerHeight - r.height - 6)) + 'px';
  m.oncontextmenu = (e) => e.preventDefault();
  openMenus.push(m);
}
window.addEventListener('pointerdown', (e) => { if (openMenus.length && !e.target.closest('.menu') && !e.target.closest('#menubar')) closeMenus(); }, true);
window.addEventListener('keydown', (e) => { if (e.key === 'Escape' && openMenus.length) { closeMenus(); e.stopPropagation(); } }, true);
window.addEventListener('blur', () => closeMenus());
window.addEventListener('resize', () => closeMenus());

const slotItems = (cur, act) => slots.map((sl, i) => ({ label: slotName(i), sw: sl[1], check: false, key: cur && cur.toUpperCase() === sl[1].toUpperCase() ? '✓' : '', act: () => act(sl[1]) }));
function setFinish(style, fill) {
  forSel(d => { const was = d.style; d.style = style; if (fill !== undefined) d.fill = fill; if (was !== style) d.depth = style === 'engrave' ? 0.8 : settings.default_depth; });
  renderProps(); renderList();
}
function designMenu() {
  const all = selectedAll(), d = selected(), n = all.length, one = n === 1;
  const s = one ? getShapes(d) : null, nParts = s ? s.layers.reduce((k, L) => k + L.polys.length, 0) : 0;
  const every = (f) => all.every(f);
  return [
    { hd: one ? d.name : `${n} designs` },
    one && { label: 'Rename…', key: 'F2', act: () => renameDecal(d) },
    { label: 'Duplicate', key: MOD + 'D', act: duplicateSel },
    { label: 'Delete', key: 'Del', act: deleteSel },
    '-',
    { label: 'Finish', sub: [
      { label: 'Flat (flush color)', check: every(x => x.style === 'inlay'), act: () => setFinish('inlay') },
      { label: 'Engrave', check: every(x => x.style === 'engrave' && !x.fill), act: () => setFinish('engrave', false) },
      { label: 'Engrave + color', check: every(x => x.style === 'engrave' && x.fill), act: () => setFinish('engrave', true) },
      { label: 'Raise', check: every(x => x.style === 'raised'), act: () => setFinish('raised') }] },
    { label: 'Color everything', sub: slotItems(null, (c) => { for (const x of all) paintWhole(x, c); changed(); markAll(); }) },
    { label: 'Paint on it with the brush', act: () => setTool('brush') },
    { label: 'Recolor one shape (bucket)', act: () => setTool('bucket') },
    '-',
    { label: 'Order', sub: [
      { label: 'Bring to front', key: 'Shift+]', act: () => reorderSel('front') },
      { label: 'Bring forward', key: ']', act: () => reorderSel('up') },
      { label: 'Send backward', key: '[', act: () => reorderSel('down') },
      { label: 'Send to back', key: 'Shift+[', act: () => reorderSel('back') }] },
    { label: 'Rotate', sub: [
      { label: '90° left', act: () => rotateSel(90) }, { label: '90° right', act: () => rotateSel(-90) }, { label: '180°', act: () => rotateSel(180) },
      { label: 'Straighten (0°)', act: () => { forSel(x => { if (!x.locked) x.rot = 0; }); renderPropsValues(); } }] },
    { label: 'Mirror', check: every(x => x.mirror), act: () => { const v = !every(x => x.mirror); forSel(x => { x.mirror = v; }); renderProps(); } },
    { label: 'Original size (100%)', off: !all.some(x => x.width0), act: () => { forSel(x => { if (x.width0 && !x.locked) x.width = x.width0; }); renderPropsValues(); } },
    { label: 'Center on shell', act: centerSel },
    n > 1 && { label: 'Align', sub: [
      { label: 'Left edges', act: () => alignSel('l') }, { label: 'Centers (left-right)', act: () => alignSel('h') }, { label: 'Right edges', act: () => alignSel('r') },
      '-', { label: 'Top edges', act: () => alignSel('t') }, { label: 'Centers (up-down)', act: () => alignSel('v') }, { label: 'Bottom edges', act: () => alignSel('b') }] },
    '-',
    { label: every(x => x.hidden) ? 'Show' : 'Hide', act: () => { const v = !every(x => x.hidden); forSel(x => { x.hidden = v; }); renderList(); } },
    { label: every(x => x.locked) ? 'Unlock' : 'Lock (can\'t be moved)', act: () => lockSel() },
    one && nParts > 1 && { label: `Split into ${nParts} parts`, act: () => $('splitBtn').click() },
    one && d.kind === 'svg' && { label: 'Save as SVG…', act: () => $('saveSvgBtn').click() },
    '-',
    { label: 'Select all', key: MOD + 'A', act: selectAll },
  ];
}
function shellMenu() {
  return [
    { hd: 'Shell' },
    { label: 'Shell color', sub: slotItems(baseColor(), (c) => { project.base_color = c; renderSlots(); markAll(); changed(); }) },
    { label: 'Auto face-up', act: () => $('autoFace').click() },
    { label: 'Import another shell…', act: () => $('importShellBtn').click() },
    '-',
    { label: 'Add design file…', act: () => $('addFileBtn').click() },
    { label: 'Add text', act: () => $('addTextBtn').click() },
    { label: 'Paint here with the brush', act: () => setTool('brush') },
    '-',
    { label: 'Select all designs', key: MOD + 'A', off: !project.decals.length, act: selectAll },
  ];
}
const MENUS = {
  file: () => [
    { label: 'New project', key: MOD + 'N', off: !hasModel, act: newProject },
    { label: 'Open project…', key: MOD + 'O', act: openProjectDialog },
    { label: 'Open recent', off: !recent.length, sub: recent.map(e => ({ label: e.name + (e.when ? '   ' + whenText(e.when) : ''), title: e.path, act: () => openProject(e.path) })) },
    '-',
    { label: 'Save', key: MOD + 'S', off: !hasModel, act: () => guarded(() => saveProjectFile(false), 'Save project') },
    { label: 'Save as…', key: MOD + 'Shift+S', off: !hasModel, act: () => guarded(() => saveProjectFile(true), 'Save project') },
    '-',
    { label: 'Import shell / part…', act: () => $('importShellBtn').click() },
    { label: 'Add design file…', off: !hasModel, act: () => $('addFileBtn').click() },
    { label: 'Add text', off: !hasModel, act: () => $('addTextBtn').click() },
    '-',
    { label: 'Export 3MF for printing…', key: MOD + 'E', off: !hasModel, act: () => $('exportBtn').click() },
    { label: 'Connect AI apps…', act: () => $('aiBtn').click() },
  ],
  edit: () => [
    { label: 'Undo', key: MOD + 'Z', act: undo }, { label: 'Redo', key: MOD + 'Y', act: redo },
    '-',
    { label: 'Select all', key: MOD + 'A', act: selectAll },
    { label: 'Duplicate', key: MOD + 'D', off: !selIds.size, act: duplicateSel },
    { label: 'Delete', key: 'Del', off: !selIds.size, act: deleteSel },
    { label: 'Lock / unlock', off: !selIds.size, act: () => lockSel() },
    '-',
    { hd: 'Tools' },
    ...[['select', 'Select / move', 'V'], ['pencil', 'Pencil', 'P'], ['brush', 'Brush', 'B'], ['bucket', 'Bucket (recolor a shape)', 'G'], ['eraser', 'Eraser', 'E'], ['eyedrop', 'Pick a color', 'I']]
      .map(([t, label, key]) => ({ label, key, check: tool === t, off: !hasModel, act: () => setTool(t) })),
  ],
  view: () => [
    { label: 'Design (fast preview)', check: viewMode === 'design', act: () => setViewMode('design') },
    { label: 'Real 3D (the printed shape)', key: '3', check: viewMode === 'real', off: !hasModel, act: () => setViewMode('real') },
    { label: 'X-ray', key: 'X', check: viewMode === 'xray', off: !hasModel, act: () => setViewMode('xray') },
    '-',
    { label: 'Camera', sub: VIEWS.map(v => ({ label: v[0].toUpperCase() + v.slice(1), act: () => setCamera(v) })) },
    '-',
    { label: 'Show shortcut tips', check: !$('help').hidden, act: () => { $('help').hidden = !$('help').hidden; settings.show_help = !$('help').hidden; saveSettings(); } },
  ],
  help: () => [
    { label: 'Keyboard shortcuts', act: () => { $('help').hidden = false; settings.show_help = true; saveSettings(); status('Shortcut tips are shown at the bottom of the 3D view.'); } },
    { label: 'Shell Studio on GitHub', act: () => api('/api/open_url', { which: 'repo' }).catch(() => {}) },
    { label: 'Report a problem', act: () => api('/api/open_url', { which: 'issues' }).catch(() => {}) },
    '-',
    { label: 'Version ' + appVersion, off: true },
  ],
};
document.querySelectorAll('#menubar button').forEach(b => {
  const open = () => { const r = b.getBoundingClientRect(); popup(MENUS[b.dataset.menu](), r.left, r.bottom + 2); b.classList.add('open'); };
  b.onclick = (e) => { e.stopPropagation(); if (b.classList.contains('open')) closeMenus(); else open(); };
  b.onmouseenter = () => { if (openMenus.length && !b.classList.contains('open')) open(); };
});
// right-click on the model (without dragging): menu for the design under the mouse, or for the shell
let rcDown = null;
canvas.addEventListener('pointerdown', (e) => { if (e.button === 2) rcDown = [e.clientX, e.clientY]; }, true);
canvas.addEventListener('contextmenu', (e) => {
  e.preventDefault();
  if (!hasModel || xrayOn || !rcDown || Math.hypot(e.clientX - rcDown[0], e.clientY - rcDown[1]) > 5) return;
  setRay(e);
  const hit = hitMesh(), hits = hit ? decalsAt(hit) : [];
  if (hits.length) {
    const d = hits[0].d;
    if (!selIds.has(d.id)) select(d.id); else { primaryId = d.id; renderProps(); }
    popup(designMenu(), e.clientX, e.clientY);
  } else popup(shellMenu(), e.clientX, e.clientY);
});

// ------------------------------------------------------------------ boot
(async function boot() {
  resize();
  requestAnimationFrame(frameLoop);
  const st = await api('/api/state');
  slots = st.slots; settings = { ...settings, ...st.settings }; library = st.library; recent = st.recent || [];
  project = { ...project, ...(st.project || {}) };
  project.decals.forEach(normalizeDecal);
  renderSlots(); renderSettings(); renderLibrary(); updateBase(); showLastExport(); renderProject(); setTool('select');
  [...$('viewMode').children].forEach(b => b.classList.toggle('on', b.dataset.vm === 'design'));
  renderList(); renderProps();
  if (st.model) {
    $('modelPath').value = st.model;
    await guarded(async () => afterModelLoaded({ loaded: st.model, project: st.project, bodies: [] }), 'Reopen model');
  } else if (library.length) $('libBox').open = true;
  appVersion = st.version || '';
  $('help').hidden = settings.show_help === false;
  setInterval(pollInbox, 1500);
  if (!settings.ai_prompted) {   // first run: offer to connect AI apps that were found
    try {
      const r = await api('/api/ai_apps');
      settings.ai_prompted = true; saveSettings();
      if (r.apps.some(a => a.found && !a.installed && !a.error)) {
        if (document.querySelector('dialog[open]')) status('Found AI apps on this computer — click "AI apps" (top right) to connect Shell Studio\'s tools.');
        else { await showAiApps(); $('aiDlg').showModal(); }
      }
    } catch (e) { /* not important */ }
  }
})();

// ------------------------------------------------------------------ AI apps (MCP connections)
async function showAiApps() {
  const r = await api('/api/ai_apps');
  $('aiManual').textContent = r.manual;
  const t = $('aiTable'); t.innerHTML = '<tr><th>App</th><th>Status</th><th></th></tr>';
  for (const a of r.apps) {
    const tr = document.createElement('tr');
    const st = !a.found ? '<span class="st no">not found on this PC</span>'
      : a.error ? `<span class="st warn">${esc(a.error)}</span>`
      : a.installed ? `<span class="st ok">✓ connected${a.entry && a.entry !== 'shell-studio' ? ' (as ' + esc(a.entry) + ')' : ''}</span>` : '<span class="st no">not connected</span>';
    tr.innerHTML = `<td title="${esc(a.config)}">${esc(a.name)}</td><td>${st}</td><td></td>`;
    if (a.found && !a.error) {
      const b = document.createElement('button');
      b.textContent = a.installed ? 'Remove' : 'Install';
      if (!a.installed) b.className = 'primary';
      b.onclick = () => guarded(async () => {
        const res = await api('/api/ai_install', { id: a.id, remove: a.installed });
        status((a.installed ? 'Removed from ' : 'Connected to ') + a.name + '. ' + (res.note || ''));
        showAiApps();
      }, a.name);
      tr.lastChild.appendChild(b);
    }
    t.appendChild(tr);
  }
}
$('aiBtn').onclick = () => guarded(async () => { await showAiApps(); $('aiDlg').showModal(); }, 'AI apps');
$('aiRefresh').onclick = () => guarded(showAiApps);
$('aiClose').onclick = () => $('aiDlg').close();

// test / automation hook: screen position of a top-view point
window.__studio = {
  get project() { return project; },
  handles() { const d = selected(); return !d || !viewInfo[d.view] ? null : (selIds.size > 1 ? groupGizmo() : gizmo(d)); },
  menu(name) { return MENUS[name](); }, designMenu, select, toggleSelect,
  screenOf(u, v) {
    if (!mesh) return null;
    const rc = new THREE.Raycaster(new THREE.Vector3(u, v, modelCenter.z + modelSize * 4), new THREE.Vector3(0, 0, -1));
    const h = rc.intersectObject(mesh, false)[0]; if (!h) return null;
    const p = h.point.clone().project(camera), r = canvas.getBoundingClientRect();
    return [r.left + (p.x + 1) / 2 * r.width, r.top + (1 - p.y) / 2 * r.height];
  },
  localToUV(id, x, y) { const d = project.decals.find(q => q.id === id); return toUV(d, x, y); },
  screen2(view, u, v) { return screenOfView(view, u, v); },
  lookAt(px, py, pz, tx, ty, tz) { camera.position.set(px, py, pz); controls.target.set(tx, ty, tz); controls.update(); for (const v of Object.keys(viewTex)) viewTex[v].dirty = true; },
  holes(view = 'top') {
    const info = viewInfo[view]; if (!info || !info.hole_rims) return [];
    return info.hole_rims.map(h => { const xs = h.o.map(p => p[0]), ys = h.o.map(p => p[1]); return [(Math.min(...xs) + Math.max(...xs)) / 2, (Math.min(...ys) + Math.max(...ys)) / 2, h.rim]; });
  },
};

import * as THREE from 'three';
import { OrbitControls } from 'three/addons/OrbitControls.js';

// ------------------------------------------------------------------ state
const VIEWS = ['top', 'front', 'back', 'left', 'right', 'bottom'];
const VIEW_D = { top: [0, 0, -1], bottom: [0, 0, 1], front: [0, 1, 0], back: [0, -1, 0], left: [1, 0, 0], right: [-1, 0, 0] };
const REF_W = 100;
const $ = (id) => document.getElementById(id);
let slots = [];
let project = { decals: [], base_color: null, export_path: '', orient: [] };
let settings = { hole_mode: 'cut', clearance: 1.0, rim_mode: 'around', layer_height: 0.2, default_depth: 0.6, ask_finish: true, default_finish: 'inlay', printer: 'bambu' };
const MAX_SLOTS = 16;
function slotLabel(i) {   // 0-based slot -> how the printer names it
  const unit = Math.floor(i / 4) + 1, pos = i % 4 + 1;
  if (settings.printer === 'bambu') return `AMS ${unit}·${pos}`;
  if (settings.printer === 'anycubic') return `ACE ${unit}·${pos}`;
  return `#${i + 1}`;
}
const slotName = (i) => `${i + 1} · ${slots[i] ? slots[i][0] : ''} (${slotLabel(i)})`;
let library = [];
let viewInfo = {};
let shapes = {};
let checks = {};
let selId = null;
let hasModel = false;
let modelCenter = new THREE.Vector3();
let modelSize = 100;
let faceView = 'top';

// ------------------------------------------------------------------ api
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

// ------------------------------------------------------------------ three.js scene
const canvas = $('three');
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

const MAXV = 6;
const viewTex = {};
function makeMaterial() {
  const uniforms = { baseColor: { value: new THREE.Color(0x2050e0) } };
  let decl = '', body = '';
  for (let i = 0; i < MAXV; i++) {
    uniforms['tex' + i] = { value: null };
    uniforms['rect' + i] = { value: new THREE.Vector4(0, 0, 1, 1) };
    uniforms['U' + i] = { value: new THREE.Vector3(1, 0, 0) };
    uniforms['V' + i] = { value: new THREE.Vector3(0, 1, 0) };
    uniforms['D' + i] = { value: new THREE.Vector3(0, 0, -1) };
    uniforms['on' + i] = { value: 0 };
    decl += `uniform sampler2D tex${i}; uniform vec4 rect${i}; uniform vec3 U${i}; uniform vec3 V${i}; uniform vec3 D${i}; uniform float on${i};\n`;
    body += `if (on${i} > 0.5) { float f = dot(N, -D${i}); if (f > 0.04) {
      vec2 t = vec2((dot(vPos, U${i}) - rect${i}.x) / rect${i}.z, (dot(vPos, V${i}) - rect${i}.y) / rect${i}.w);
      if (t.x >= 0.0 && t.x <= 1.0 && t.y >= 0.0 && t.y <= 1.0) { vec4 s = texture2D(tex${i}, t); col = mix(col, s.rgb, s.a); } } }\n`;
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
  camera.aspect = r.width / Math.max(1, r.height);
  camera.updateProjectionMatrix();
}
window.addEventListener('resize', resize);
function frameLoop() {
  for (const v of Object.keys(viewTex)) if (viewTex[v].dirty) drawView(v);
  controls.update();
  headLight.position.copy(camera.position);
  renderer.render(scene, camera);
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
  shapes = {}; checks = {}; selId = null;
  await loadMeshGeometry();
  $('modelPath').value = r.loaded || project.model_path || '';
  const b = (r.bodies || []).map(x => (x.size_mm || []).join(' × ') + ' mm' + (x.solid_ok === false ? ' (not a closed solid!)' : '')).join(', ');
  $('modelInfo').textContent = b;
  $('modelInfo').title = (r.warnings || []).join('\n');
  faceView = r.face_view || 'top';
  $('orientBox').hidden = false;
  for (const d of project.decals) await guarded(() => ensureShapes(d));
  renderSlots();
  setCamera('top');
  markAll(); scheduleCheck(); refreshLibrary();
  status(faceView !== 'top' ? `Model loaded. Its biggest face points ${faceView} — use "Auto face-up" if the design side isn't facing up.` : 'Model loaded.');
  if (xrayOn) refreshXray();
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
    project.orient = r.orient; faceView = r.face_view;
    $('modelInfo').textContent = (r.size_mm || []).join(' × ') + ' mm';
    await loadMeshGeometry(); setCamera('top'); markAll(); scheduleCheck();
    if (xrayOn) refreshXray();
    status('Rotated. Designs keep their spot in each view — re-place them if needed.');
  }, 'Rotate');
}
function refreshLibrary() {
  api('/api/state').then(st => { library = st.library; renderLibrary(); }).catch(() => {});
}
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
  const info = await api(`/api/view_info?view=${view}&clearance=${settings.clearance}&rim_mode=${settings.rim_mode}`);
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
    vt = viewTex[view] = { canvas: c, ctx: c.getContext('2d'), tex };
  }
  vt.canvas.width = W; vt.canvas.height = H;
  Object.assign(vt, { res, u0, v0, W, H, dirty: true });
  const i = VIEWS.indexOf(view), U = material.uniforms;
  U['tex' + i].value = vt.tex;
  U['rect' + i].value.set(u0, v0, W * res, H * res);
  U['U' + i].value.set(...info.U); U['V' + i].value.set(...info.V); U['D' + i].value.set(...info.D);
  U['on' + i].value = 1;
  return info;
}
function markAll() { for (const v of Object.keys(viewTex)) viewTex[v].dirty = true; updateBase(); renderList(); renderProps(); }
function markView(v) { if (viewTex[v]) viewTex[v].dirty = true; }

// ------------------------------------------------------------------ decals
const shapeKey = (d) => JSON.stringify([d.kind, d.asset || null, d.params || {}, slots]);
async function ensureShapes(d) {
  const k = shapeKey(d);
  if (!shapes[k]) shapes[k] = await api('/api/shapes', { decal: d });
  return shapes[k];
}
const getShapes = (d) => shapes[shapeKey(d)];
const decalById = (id) => project.decals.find(d => d.id === id);
const selected = () => decalById(selId);
function frameSize(d) { const s = getShapes(d); return s ? [d.width, d.width * s.frame[1] / s.frame[0]] : [d.width, d.width]; }
function slotOf(hex) {
  const rgb = (h) => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16));
  const a = rgb(hex.toUpperCase()); let best = 0, bd = 1e9;
  slots.forEach((s, i) => { const b = rgb(s[1]); const dd = (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2; if (dd < bd) { bd = dd; best = i; } });
  return best;
}
const snap = (hex) => slots[slotOf(hex)][1];
const layerColor = (d, orig) => snap((d.colors || {})[orig.toUpperCase()] || orig);
const baseColor = () => project.base_color || slots[slots.length - 1][1];
function accentColor() { const s = slots.find(s => s[1].toUpperCase() !== baseColor().toUpperCase()); return s ? s[1] : slots[0][1]; }
const newId = () => 'd' + Math.random().toString(36).slice(2, 9);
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
function shade(hex, k) { const c = new THREE.Color(hex); c.multiplyScalar(k); return '#' + c.getHexString(); }
function lighten(hex, k) { const c = new THREE.Color(hex); c.lerp(new THREE.Color(1, 1, 1), k); return '#' + c.getHexString(); }
function polyPath(polys, P, xf) {
  const p2 = new Path2D();
  for (const poly of polys) for (const ring of [poly.o, ...poly.h]) {
    ring.forEach(([x, y], j) => { const [u, v] = xf ? xf(x, y) : [x, y]; const [cx, cy] = P(u, v); j ? p2.lineTo(cx, cy) : p2.moveTo(cx, cy); });
    p2.closePath();
  }
  return p2;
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
    const s = getShapes(d); if (!s) continue;
    const k = d.width / REF_W;
    for (const L of s.layers) {
      let fill = layerColor(d, L.color);
      if (d.style === 'engrave' && !d.fill) fill = shade(baseColor(), 0.55);
      else if (d.style === 'engrave') fill = shade(fill, 0.85);
      else if (d.style === 'raised') fill = lighten(fill, 0.08);
      ctx.fillStyle = fill;
      ctx.fill(polyPath(L.polys, P, (x, y) => toUV(d, x * k, y * k)), 'evenodd');
    }
    const ov = (checks[d.id] || {}).overlap_mm2 || 0;
    if (settings.hole_mode === 'warn' && ov > 0.05) outlineFrame(ctx, d, P, '#ff4040', [6, 4]);
  }
  if (info && settings.hole_mode === 'cut' && info.exclusion) {
    ctx.save(); ctx.globalCompositeOperation = 'destination-out';
    ctx.fill(polyPath(info.exclusion, P), 'evenodd');
    ctx.restore();
  }
  if (info && info.rims && info.rims.length && selected() && selected().view === view) {   // show detected rims while editing
    ctx.save(); ctx.strokeStyle = settings.rim_mode === 'around' ? '#ffffff55' : '#ffd84d66'; ctx.lineWidth = Math.max(1, 0.2 / res); ctx.setLineDash([4, 4]);
    ctx.stroke(polyPath(info.rims, P)); ctx.restore();
  }
  const sd = selected();
  if (sd && sd.view === view && !sd.hidden) drawHandles(ctx, sd, P, res);
  vt.tex.needsUpdate = true;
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
function handleSize(d) { const [w, h] = frameSize(d); return Math.max(1.6, Math.min(4, Math.min(w, h) * 0.08)); }
function rotKnob(d) { const [, h] = frameSize(d); return toUV(d, 0, h / 2 + handleSize(d) * 2.6); }
function drawHandles(ctx, d, P, res) {
  const lw = Math.max(1.5, 0.25 / res);
  ctx.save();
  ctx.lineWidth = lw; ctx.strokeStyle = '#ffffff'; ctx.setLineDash([lw * 4, lw * 3]);
  ctx.beginPath(); framePts(d).forEach(([u, v], j) => { const [x, y] = P(u, v); j ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
  ctx.closePath(); ctx.stroke(); ctx.setLineDash([]);
  const hs = handleSize(d) / res;
  ctx.fillStyle = '#ffffff'; ctx.strokeStyle = '#000000';
  for (const [u, v] of framePts(d)) { const [x, y] = P(u, v); ctx.fillRect(x - hs / 2, y - hs / 2, hs, hs); ctx.strokeRect(x - hs / 2, y - hs / 2, hs, hs); }
  const [, h] = frameSize(d);
  const [tx, ty] = P(...toUV(d, 0, h / 2)), [kx, ky] = P(...rotKnob(d));
  ctx.strokeStyle = '#ffffff'; ctx.beginPath(); ctx.moveTo(tx, ty); ctx.lineTo(kx, ky); ctx.stroke();
  ctx.beginPath(); ctx.arc(kx, ky, hs * 0.6, 0, Math.PI * 2); ctx.fill(); ctx.strokeStyle = '#000'; ctx.stroke();
  ctx.restore();
}

// ------------------------------------------------------------------ picking & dragging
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

let drag = null;
canvas.addEventListener('pointerdown', (ev) => {
  if (ev.button !== 0 || !hasModel || xrayOn) return;
  setRay(ev);
  const sd = selected();
  if (sd && !sd.hidden) {
    const uv = uvOnPlane(sd.view);
    if (uv) {
      const hs = handleSize(sd) * 1.3;
      const near = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]) <= hs;
      let mode = null;
      if (near(uv, rotKnob(sd))) mode = 'rotate';
      else if (framePts(sd).some(p => near(uv, p))) mode = 'scale';
      else if (insideFrame(sd, uv[0], uv[1])) mode = 'move';
      if (mode) return startDrag(ev, sd, mode, uv);
    }
  }
  const hit = hitMesh();
  if (hit) {
    for (let i = project.decals.length - 1; i >= 0; i--) {
      const d = project.decals[i];
      if (d.hidden || !viewInfo[d.view]) continue;
      if (hit.normal.dot(new THREE.Vector3(...viewInfo[d.view].D)) > -0.04) continue;
      const [u, v] = uvOfPoint(d.view, hit.point);
      if (insideFrame(d, u, v)) { select(d.id); return startDrag(ev, d, 'move', uvOnPlane(d.view) || [u, v]); }
    }
  }
  if (selId) {
    const sx = ev.clientX, sy = ev.clientY;
    const up = (e2) => { canvas.removeEventListener('pointerup', up); if (Math.hypot(e2.clientX - sx, e2.clientY - sy) < 4) select(null); };
    canvas.addEventListener('pointerup', up);
  }
}, { capture: true });
function startDrag(ev, d, mode, uv) {
  ev.stopImmediatePropagation(); ev.preventDefault();
  controls.enabled = false;
  canvas.setPointerCapture(ev.pointerId);
  drag = { d, mode, uv0: uv, u0: d.u, v0: d.v, w0: d.width, r0: d.rot };
}
canvas.addEventListener('pointermove', (ev) => {
  if (!drag) { canvas.style.cursor = hoverCursor(ev); return; }
  setRay(ev);
  const uv = uvOnPlane(drag.d.view); if (!uv) return;
  const d = drag.d;
  if (drag.mode === 'move') { d.u = drag.u0 + uv[0] - drag.uv0[0]; d.v = drag.v0 + uv[1] - drag.uv0[1]; }
  else if (drag.mode === 'scale') {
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
canvas.addEventListener('pointerup', () => { if (!drag) return; drag = null; controls.enabled = true; changed(); });
function hoverCursor(ev) {
  const sd = selected(); if (!sd || sd.hidden || !hasModel || xrayOn) return '';
  setRay(ev);
  const uv = uvOnPlane(sd.view); if (!uv) return '';
  const hs = handleSize(sd) * 1.3;
  const near = (p) => Math.hypot(uv[0] - p[0], uv[1] - p[1]) <= hs;
  if (near(rotKnob(sd))) return 'grab';
  if (framePts(sd).some(near)) return 'nwse-resize';
  return insideFrame(sd, uv[0], uv[1]) ? 'move' : '';
}

// ------------------------------------------------------------------ import dialog
const MESH_EXT = ['stl', 'obj', '3mf', 'ply'];
let imp = null;   // {file, asset info, drop: {view,u,v}|null, kind, finish, params, resolve}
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
function dropPoint(ev) {
  setRay(ev); const hit = hitMesh();
  if (!hit) return null;
  const view = bestView(hit.normal);
  return { view, point: hit.point };
}
function askShellOrDesign(name) {
  return new Promise((resolve) => {
    $('impTitle').textContent = name;
    $('impAsk').hidden = false; $('impMain').hidden = true;
    const dlg = $('importDlg');
    const done = (v) => { $('impAsShell').onclick = $('impAsDesign').onclick = dlg.oncancel = null; $('impAsk').hidden = true; $('impMain').hidden = false; dlg.close(); resolve(v); };
    $('impAsShell').onclick = () => done('shell');
    $('impAsDesign').onclick = () => done('design');
    dlg.oncancel = (e) => { e.preventDefault(); done(null); };
    if (!dlg.open) dlg.showModal();
  });
}
async function runImport(a, drop) {
  const st = settings;
  const isImg = a.kind === 'image', isMesh = a.kind === 'mesh';
  const params = isImg ? { colors: 1, color: accentColor(), remove_bg: true, threshold: 128, invert: false, smooth: 0.3 }
    : isMesh ? { color: accentColor() } : {};
  let finish = st.default_finish || 'inlay';
  let depth = finish === 'raised' && isMesh ? clampDepth(a.thickness_mm) : (finish.startsWith('engrave') ? 0.8 : st.default_depth);
  let relief = true;
  if (st.ask_finish || isImg) {
    const r = await importDialog(a, params, finish, depth);
    if (!r) return;
    ({ finish, depth, relief } = r);
    if (r.traced) { a = { ...a, kind: 'svg', asset: r.traced, name: a.name.replace(/\.[^.]+$/, '') + ' (traced)' }; }
  }
  await placeDecal(a, params, finish, depth, relief, drop);
}
const clampDepth = (t) => Math.max(0.4, Math.min(3, Math.round((t || 1) * 10) / 10));
function importDialog(a, params, finish, depth) {
  return new Promise((resolve) => {
    const dlg = $('importDlg');
    const isImg = a.kind === 'image', isMesh = a.kind === 'mesh';
    $('impTitle').textContent = a.name;
    $('impAsk').hidden = true; $('impMain').hidden = false;
    $('impTrace').hidden = !isImg; $('impSaveSvg').hidden = !isImg;
    $('impOrigFig').hidden = !isImg;
    $('impReliefRow').hidden = true;
    $('impMeshInfo').textContent = isMesh ? `3D design, ${a.thickness_mm} mm thick. Flatten it to its outline (flat color or engraved), or raise it out of the shell.` : '';
    $('impSvgCap').textContent = isImg ? 'Traced to SVG (what gets printed)' : (isMesh ? 'Outline' : 'Design');
    $('impRemember').checked = !settings.ask_finish;
    if (isImg) {
      $('impOrig').src = a.url;
      const ts = $('tColor'); ts.innerHTML = '';
      slots.forEach((s, i) => { const o = document.createElement('option'); o.value = s[1]; o.textContent = slotName(i); ts.appendChild(o); });
      ts.value = params.color;
      $('tColors').value = params.colors; $('tRemoveBg').checked = params.remove_bg; $('tInvert').checked = params.invert;
      $('tThreshold').value = params.threshold; $('tSmooth').value = params.smooth;
    }
    let traced = null, tTimer = null;
    const retrace = () => {
      clearTimeout(tTimer);
      tTimer = setTimeout(async () => {
        params.colors = +$('tColors').value; params.color = $('tColor').value; params.remove_bg = $('tRemoveBg').checked;
        params.invert = $('tInvert').checked; params.threshold = +$('tThreshold').value; params.smooth = +$('tSmooth').value;
        $('tColorRow').hidden = params.colors !== 1;
        try { const r = await api('/api/trace', { asset: a.asset, params }); traced = null; $('impSvg').innerHTML = r.svg; }
        catch (e) { $('impSvg').innerHTML = `<div class="warn">${esc(e.message)}</div>`; }
      }, 180);
    };
    if (isImg) { retrace(); ['tColors', 'tColor', 'tRemoveBg', 'tInvert', 'tThreshold', 'tSmooth'].forEach(id => $(id).oninput = $(id).onchange = retrace); }
    else if (isMesh) $('impSvg').innerHTML = a.preview;
    else fetch(a.url).then(r => r.text()).then(t => { $('impSvg').innerHTML = t; });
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
      const res = { finish, depth: Math.max(0.2, Math.min(3, +$('impDepth').value || 0.6)), relief: $('impRelief').checked };
      if (isImg) {
        try { const r = await api('/api/trace', { asset: a.asset, params, save: true }); res.traced = r.asset; }
        catch (e) { status(e.message, true); return; }
      }
      if ($('impRemember').checked !== !settings.ask_finish || $('impRemember').checked) {
        settings.ask_finish = !$('impRemember').checked; settings.default_finish = finish; $('askFinish').checked = settings.ask_finish; saveSettings();
      }
      dlg.oncancel = null; dlg.close(); resolve(res);
    };
    dlg.oncancel = (e) => { e.preventDefault(); finishUp(false); };
    $('impOk').onclick = () => finishUp(true);
    $('impCancel').onclick = () => finishUp(false);
    $('impSaveSvg').onclick = () => guarded(async () => {
      const r = await api('/api/trace', { asset: a.asset, params, save: true });
      const s = await api('/api/save_svg', { asset: r.asset, name: a.name.replace(/\.[^.]+$/, '') });
      status('Saved ' + s.saved);
    });
    if (!dlg.open) dlg.showModal();
  });
}
async function placeDecal(a, params, finish, depth, relief, drop) {
  let view = 'top', u = null, v = null;
  if (drop) { view = drop.view; await ensureView(view); [u, v] = uvOfPoint(view, drop.point); }
  const info = await ensureView(view);
  if (u === null) { u = (info.bounds[0] + info.bounds[2]) / 2; v = (info.bounds[1] + info.bounds[3]) / 2; }
  const span = Math.min(info.bounds[2] - info.bounds[0], info.bounds[3] - info.bounds[1]);
  const style = finish === 'engrave_fill' ? 'engrave' : finish;
  const d = { id: newId(), kind: a.kind, asset: a.asset, name: a.name, view, u, v,
    width: Math.round(Math.min(40, span * 0.35)), rot: 0, mirror: false, style, depth,
    fill: finish === 'engrave_fill', floor: Math.max(0.4, settings.default_depth), colors: {}, relief, params };
  await ensureShapes(d);
  project.decals.push(d);
  select(d.id); changed(); status(`Added ${a.name}.`);
}
async function addText() {
  if (!hasModel) { status('Import a shell first.', true); return; }
  await guarded(async () => {
    const info = await ensureView('top');
    const style = settings.default_finish === 'engrave_fill' ? 'engrave' : (settings.default_finish || 'inlay');
    const d = { id: newId(), kind: 'text', name: 'Text', view: 'top',
      u: (info.bounds[0] + info.bounds[2]) / 2, v: (info.bounds[1] + info.bounds[3]) / 2,
      width: 30, rot: 0, mirror: false, style, depth: style === 'engrave' ? 0.8 : settings.default_depth,
      fill: settings.default_finish === 'engrave_fill', floor: 0.6, colors: {},
      params: { text: 'TEXT', color: accentColor(), font: 'arialbd.ttf' } };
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
  const prev = selected(); selId = id;
  if (prev) markView(prev.view);
  const d = selected(); if (d) markView(d.view);
  renderList(); renderProps();
}
const finishName = (d) => ({ inlay: 'flat', raised: 'raised', engrave: d.fill ? 'engraved+color' : 'engraved' }[d.style]);
function renderList() {
  const ul = $('decalList'); ul.innerHTML = '';
  project.decals.forEach((d, i) => {
    const li = document.createElement('li');
    li.className = (d.id === selId ? 'sel ' : '') + (d.hidden ? 'hidden' : '');
    const s = getShapes(d);
    const c = d.style === 'engrave' && !d.fill ? shade(baseColor(), 0.55) : (s && s.layers[0] ? layerColor(d, s.layers[0].color) : '#888');
    const ov = (checks[d.id] || {}).overlap_mm2 || 0;
    const badge = ov > 0.05 ? (settings.hole_mode === 'warn' ? '<span class="badge" title="Crosses a hole">⚠ hole</span>'
      : '<span class="badge cut" title="The part over holes is left blank">✂ holes</span>') : '';
    li.innerHTML = `<span class="sw" style="background:${c}"></span><span class="nm" title="${esc(d.name)}">${esc(d.name)} <span class="muted small">· ${finishName(d)}</span></span>${badge}
      <button class="mini" data-a="up" title="Move under">▲</button><button class="mini" data-a="down" title="Move on top">▼</button>
      <button class="mini" data-a="hide" title="Hide / show">${d.hidden ? '◌' : '●'}</button>`;
    li.onclick = (e) => {
      const a = e.target.dataset && e.target.dataset.a;
      if (a === 'up' && i > 0) { [project.decals[i - 1], project.decals[i]] = [project.decals[i], project.decals[i - 1]]; changed(); markView(d.view); }
      else if (a === 'down' && i < project.decals.length - 1) { [project.decals[i + 1], project.decals[i]] = [project.decals[i], project.decals[i + 1]]; changed(); markView(d.view); }
      else if (a === 'hide') { d.hidden = !d.hidden; changed(); markView(d.view); }
      else select(d.id);
      renderList();
    };
    ul.appendChild(li);
  });
  if (!project.decals.length) ul.innerHTML = '<li class="muted">No designs yet.</li>';
}
function renderProps() {
  const d = selected();
  $('noSel').hidden = !!d; $('props').hidden = !d;
  if (!d) return;
  $('propTitle').textContent = d.name;
  $('textField').hidden = d.kind !== 'text';
  if (d.kind === 'text') $('pText').value = d.params.text;
  $('pView').value = d.view;
  $('pMirror').checked = !!d.mirror;
  [...$('pStyle').children].forEach(b => b.classList.toggle('on', b.dataset.style === d.style));
  $('pDepth').value = d.depth;
  $('depthLbl').textContent = { inlay: 'Color depth', raised: 'Height', engrave: 'Engrave depth' }[d.style];
  const colorMM = d.style === 'inlay' ? d.depth : (d.style === 'engrave' && d.fill ? d.floor : (d.style === 'raised' ? d.depth : 0));
  $('pLayers').textContent = colorMM ? `Color is ${colorMM.toFixed(1)} mm thick = ${layersOf(colorMM)} printed layers at ${settings.layer_height} mm.` : 'Plain engraving - no extra color.';
  $('engraveOpts').hidden = d.style !== 'engrave';
  $('pFill').checked = !!d.fill; $('pFloor').value = d.floor; $('floorField').hidden = !d.fill;
  $('reliefField').hidden = !(d.kind === 'mesh' && d.style === 'raised'); $('pRelief').checked = d.relief !== false;
  $('saveSvgBtn').hidden = d.kind !== 'svg';
  const sunk = d.style === 'inlay' ? d.depth : (d.style === 'engrave' ? d.depth + (d.fill ? d.floor : 0) : 0);
  $('thickWarn').textContent = sunk > 1.8 ? `This goes ${sunk.toFixed(1)} mm into the shell. Controller shells are often only ~2.5 mm thick — check it in X-ray.` : '';
  renderPropsValues(); renderColors(d);
  const ov = (checks[d.id] || {}).overlap_mm2 || 0;
  $('pWarn').textContent = ov > 0.05 ? (settings.hole_mode === 'warn'
    ? `⚠ ${ov.toFixed(1)} mm² of this design is over a hole${settings.rim_mode === 'around' ? ' or raised rim' : ''} (or the ${settings.clearance} mm gap).`
    : `✂ ${ov.toFixed(1)} mm² over holes${settings.rim_mode === 'around' ? '/rims' : ''} is left blank; the design continues around them.`) : '';
}
function renderPropsValues() {
  const d = selected(); if (!d) return;
  if (document.activeElement !== $('pWidth')) $('pWidth').value = d.width.toFixed(1);
  if (document.activeElement !== $('pRot')) $('pRot').value = Math.round(d.rot);
}
function renderColors(d) {
  const box = $('pColors'); box.innerHTML = '';
  const s = getShapes(d); if (!s) return;
  if (d.style === 'engrave' && !d.fill) { box.innerHTML = '<div class="muted small">Plain engraving — the recess stays the shell color.</div>'; return; }
  s.layers.forEach((L, li) => {
    const row = document.createElement('div'); row.className = 'colorRow';
    const cur = layerColor(d, L.color);
    const sel = document.createElement('select');
    slots.forEach((sl, i) => { const o = document.createElement('option'); o.value = sl[1]; o.textContent = slotName(i); if (sl[1].toUpperCase() === cur.toUpperCase()) o.selected = true; sel.appendChild(o); });
    sel.onchange = () => { d.colors = d.colors || {}; d.colors[L.color.toUpperCase()] = sel.value; changed(); markView(d.view); renderColors(d); renderList(); };
    row.innerHTML = `<span class="sw" style="background:${cur}"></span>` + (s.layers.length > 1 ? `<span class="muted small">part ${li + 1}</span>` : '');
    row.appendChild(sel); box.appendChild(row);
  });
}
function bindNum(id, fn) { $(id).addEventListener('input', () => { const d = selected(); const v = parseFloat($(id).value); if (!d || !isFinite(v)) return; fn(d, v); markView(d.view); changed(); }); }
bindNum('pWidth', (d, v) => { d.width = Math.max(2, Math.min(400, v)); });
bindNum('pRot', (d, v) => { d.rot = v; });
bindNum('pDepth', (d, v) => { d.depth = Math.max(0.2, Math.min(3, v)); renderProps(); });
bindNum('pFloor', (d, v) => { d.floor = Math.max(0.2, Math.min(2, v)); renderProps(); });
$('pMirror').onchange = () => { const d = selected(); d.mirror = $('pMirror').checked; markView(d.view); changed(); };
$('pFill').onchange = () => { const d = selected(); d.fill = $('pFill').checked; markView(d.view); changed(); renderProps(); renderList(); };
$('pRelief').onchange = () => { const d = selected(); d.relief = $('pRelief').checked; changed(); };
$('pView').onchange = async () => {
  const d = selected(); const old = d.view; d.view = $('pView').value;
  await guarded(async () => { const info = await ensureView(d.view); d.u = (info.bounds[0] + info.bounds[2]) / 2; d.v = (info.bounds[1] + info.bounds[3]) / 2; });
  markView(old); markView(d.view); changed(); setCamera(d.view);
};
[...$('pStyle').children].forEach(b => b.onclick = () => {
  const d = selected(); if (!d) return;
  const was = d.style; d.style = b.dataset.style;
  if (was !== d.style) d.depth = d.style === 'engrave' ? 0.8 : settings.default_depth;
  markView(d.view); changed(); renderProps(); renderList();
});
let textTimer = null;
$('pText').addEventListener('input', () => {
  const d = selected(); if (!d) return;
  clearTimeout(textTimer);
  textTimer = setTimeout(() => regenShapes(d, () => { d.params.text = $('pText').value || ' '; d.name = d.params.text.slice(0, 24); }), 250);
});
async function regenShapes(d, mutate) { mutate(); await guarded(async () => { await ensureShapes(d); markView(d.view); changed(); renderProps(); renderList(); }, 'Update design'); }
$('delBtn').onclick = deleteSel;
$('dupBtn').onclick = duplicateSel;
$('saveSvgBtn').onclick = () => { const d = selected(); if (d && d.asset) guarded(async () => { const r = await api('/api/save_svg', { asset: d.asset, name: d.name }); status('Saved ' + r.saved); }); };
function deleteSel() { const d = selected(); if (!d) return; project.decals = project.decals.filter(x => x.id !== d.id); selId = null; markView(d.view); changed(); renderList(); renderProps(); }
function duplicateSel() {
  const d = selected(); if (!d) return;
  const c = JSON.parse(JSON.stringify(d)); c.id = newId(); c.u += 5; c.v -= 5;
  project.decals.splice(project.decals.indexOf(d) + 1, 0, c); select(c.id); markView(c.view); changed();
}
window.addEventListener('keydown', (e) => {
  if (['INPUT', 'SELECT', 'TEXTAREA'].includes(document.activeElement.tagName) || document.querySelector('dialog[open]')) return;
  if ((e.key === 'x' || e.key === 'X') && !e.ctrlKey) { toggleXray(); return; }
  const d = selected(); if (!d) return;
  const step = e.shiftKey ? 5 : 0.5;
  let hit = true;
  switch (e.key) {
    case 'Delete': case 'Backspace': deleteSel(); return;
    case 'Escape': select(null); return;
    case 'ArrowLeft': d.u -= step; break;
    case 'ArrowRight': d.u += step; break;
    case 'ArrowUp': d.v += step; break;
    case 'ArrowDown': d.v -= step; break;
    case 'r': case 'R': d.rot = ((d.rot + (e.shiftKey ? -15 : 15)) % 360 + 540) % 360 - 180; break;
    case '+': case '=': d.width = Math.min(400, d.width * 1.05); break;
    case '-': case '_': d.width = Math.max(2, d.width / 1.05); break;
    case 'd': case 'D': if (e.ctrlKey || e.metaKey) { e.preventDefault(); duplicateSel(); return; } hit = false; break;
    default: hit = false;
  }
  if (hit) { e.preventDefault(); markView(d.view); renderPropsValues(); changed(); }
});

// ------------------------------------------------------------------ x-ray
let xrayOn = false, xrayTimer = null, xraySeq = 0;
function toggleXray() {
  if (!hasModel) return;
  xrayOn = !xrayOn;
  $('xrayBtn').classList.toggle('on', xrayOn);
  if (xrayOn) refreshXray(); else clearXray();
}
function clearXray() {
  xrayGroup.children.slice().forEach(o => { o.geometry.dispose(); o.material.dispose(); xrayGroup.remove(o); });
  if (mesh) mesh.visible = true;
  $('xrayLegend').hidden = true;
}
async function refreshXray() {
  const seq = ++xraySeq;
  await guarded(async () => {
    status('X-ray: building the real printed parts…');
    const buf = await api('/api/xray', { project, settings });
    if (seq !== xraySeq || !xrayOn) return;
    const dv = new DataView(buf);
    const hl = dv.getUint32(0, true);
    const head = JSON.parse(new TextDecoder().decode(new Uint8Array(buf, 4, hl)));
    let off = 4 + hl;
    clearXray();
    const legend = [];
    for (const p of head.parts) {
      const pos = new Float32Array(buf.slice(off, off + p.nv * 12)); off += p.nv * 12;
      const idx = new Uint32Array(buf.slice(off, off + p.nf * 12)); off += p.nf * 12;
      const g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
      g.setIndex(new THREE.BufferAttribute(idx, 1));
      g.computeVertexNormals();
      const isShell = p.kind === 'base';
      const mat = isShell
        ? new THREE.MeshLambertMaterial({ color: new THREE.Color(p.color), transparent: true, opacity: 0.16, depthWrite: false, side: THREE.DoubleSide })
        : new THREE.MeshLambertMaterial({ color: new THREE.Color(p.color), emissive: new THREE.Color(p.color).multiplyScalar(0.25), side: THREE.DoubleSide });
      const m = new THREE.Mesh(g, mat);
      m.renderOrder = isShell ? 2 : 1;
      xrayGroup.add(m);
      legend.push(`<div><span class="sw" style="background:${p.color}"></span>${esc(p.name)}${isShell ? ' (see-through)' : ''}</div>`);
    }
    if (mesh) mesh.visible = false;
    $('xrayLegend').innerHTML = '<b>X-ray</b> — real printed parts<br>' + legend.join('') + (head.notes.length ? `<div class="warn">${head.notes.map(esc).join('\n')}</div>` : '');
    $('xrayLegend').hidden = false;
    status('X-ray ready. Rotate the view to see how deep each color goes. Press X to go back.');
  }, 'X-ray');
}
$('xrayBtn').onclick = toggleXray;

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
  $('printer').value = settings.printer || 'bambu';
  const bc = $('baseColor'); bc.innerHTML = '';
  slots.forEach((s, i) => { const o = document.createElement('option'); o.value = s[1]; o.textContent = slotName(i); bc.appendChild(o); });
  if (!project.base_color || !slots.some(s => s[1].toUpperCase() === project.base_color.toUpperCase())) project.base_color = slots[slots.length - 1][1];
  bc.value = project.base_color;
}
function readSlotRows() {   // keep unsaved edits when adding/removing rows
  const rows = [...$('slots').children];
  slots = rows.map(r => [r.querySelector('input:not([type=color])').value.trim() || 'color', r.querySelector('input[type=color]').value.toUpperCase()]);
}
$('addSlot').onclick = () => {
  readSlotRows();
  if (slots.length >= MAX_SLOTS) return;
  const palette = ['#E02020', '#20A040', '#F08020', '#8030C0', '#F070B0', '#808080', '#20C0E0', '#D4AF37', '#FFFFFF', '#151515', '#F0D020', '#2050E0'];
  const used = new Set(slots.map(s => s[1].toUpperCase()));
  const c = palette.find(p => !used.has(p)) || '#808080';
  slots.push([{ '#E02020': 'red', '#20A040': 'green', '#F08020': 'orange', '#8030C0': 'purple', '#F070B0': 'pink', '#808080': 'gray', '#20C0E0': 'cyan', '#D4AF37': 'gold' }[c] || 'color', c]);
  renderSlots(); status('Added a slot - set its color and click Save colors.');
};
$('printer').onchange = () => { settings.printer = $('printer').value; saveSettings(); readSlotRows(); renderSlots(); renderProps(); };
$('saveSlots').onclick = () => guarded(async () => {
  const rows = [...$('slots').children];
  const colors = rows.map(r => r.querySelector('input[type=color]').value.toUpperCase());
  const names = rows.map(r => r.querySelector('input:not([type=color])').value.trim() || 'slot');
  const oldBase = slotOf(baseColor());
  const r = await api('/api/slots', { colors, names });
  slots = r.slots; shapes = {};
  project.base_color = slots[Math.min(oldBase, slots.length - 1)][1];
  for (const d of project.decals) await ensureShapes(d);
  renderSlots(); markAll(); changed(); status('Slot colors saved.');
}, 'Save slots');
$('baseColor').onchange = () => { project.base_color = $('baseColor').value; markAll(); changed(); };
function updateBase() { if (project.base_color) material.uniforms.baseColor.value.set(project.base_color); }
function renderSettings() {
  [...$('holeMode').children].forEach(b => b.classList.toggle('on', b.dataset.mode === settings.hole_mode));
  [...$('rimMode').children].forEach(b => b.classList.toggle('on', b.dataset.rim === settings.rim_mode));
  $('clearance').value = settings.clearance;
  $('layerH').value = settings.layer_height; $('defDepth').value = settings.default_depth;
  $('askFinish').checked = settings.ask_finish;
  $('depthHelp').textContent = `${settings.default_depth} mm of color = ${layersOf(settings.default_depth)} layers. More layers = stronger, more solid color.`;
  $('holeHelp').textContent = settings.hole_mode === 'cut'
    ? ({ around: 'Designs run across the whole shell, leaving holes and their raised rims blank.',
         color: 'Designs run across the whole shell and color the raised rims; only the holes are left blank.',
         inside: 'Designs color raised rims and continue down the inside wall of those holes to the bottom edge (not under the shell). Other holes keep the gap.' }[settings.rim_mode])
    : 'Designs over a hole get a red dashed outline and a warning; nothing is removed.';
}
async function settingChanged(refetchViews) {
  renderSettings(); saveSettings();
  if (refetchViews) await guarded(async () => { for (const v of Object.keys(viewInfo)) await ensureView(v, true); });
  markAll(); scheduleCheck();
  if (xrayOn) scheduleXray();
}
[...$('holeMode').children].forEach(b => b.onclick = () => { settings.hole_mode = b.dataset.mode; settingChanged(false); });
[...$('rimMode').children].forEach(b => b.onclick = () => { settings.rim_mode = b.dataset.rim; settingChanged(true); });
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
$('exportPath').addEventListener('change', () => { project.export_path = $('exportPath').value.trim().replace(/^"|"$/g, ''); changed(); });

// ------------------------------------------------------------------ autosave + checks
let saveTimer = null, checkTimer = null;
function changed() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => api('/api/save', { project }).catch(() => {}), 600);
  scheduleCheck();
  if (xrayOn) scheduleXray();
}
function saveSettings() { api('/api/save', { settings }).catch(() => {}); }
function scheduleXray() { clearTimeout(xrayTimer); xrayTimer = setTimeout(refreshXray, 700); }
function scheduleCheck() {
  clearTimeout(checkTimer);
  checkTimer = setTimeout(async () => {
    if (!hasModel || !project.decals.length) { checks = {}; renderList(); return; }
    try {
      checks = await api('/api/check', { project, settings });
      renderList(); renderProps();
      if (settings.hole_mode === 'warn') for (const v of Object.keys(viewTex)) viewTex[v].dirty = true;
    } catch (e) { /* transient */ }
  }, 450);
}

// ------------------------------------------------------------------ export
let lastExport = null;
$('exportBtn').onclick = () => guarded(async () => {
  if (!hasModel) throw new Error('Import a shell first.');
  const warnN = project.decals.filter(d => !d.hidden && ((checks[d.id] || {}).overlap_mm2 || 0) > 0.05).length;
  if (settings.hole_mode === 'warn' && warnN &&
      !confirm(`${warnN} design(s) cross a hole. Export anyway? (Anything over an opening won't print.)`)) return;
  status('Building the 3MF… (a few seconds)');
  const r = await api('/api/export', { project, settings });
  lastExport = r.saved;
  const rows = r.objects.flatMap(o => o.parts).map(p => `<tr><td><span class="sw" style="display:inline-block;width:12px;height:12px;border-radius:3px;background:${p.color}"></span> ${esc(p.part)}</td><td>${esc(slotName(p.slot - 1))}</td></tr>`).join('');
  const notes = [...(r.notes || []), ...(r.warnings || [])];
  $('exportBody').innerHTML = `<div>Saved to <code>${esc(r.saved)}</code></div>
    <table><tr><th>Part</th><th>Prints with</th></tr>${rows}</table>
    ${notes.length ? '<div class="warn">' + notes.map(esc).join('\n') + '</div>' : ''}
    <div class="muted small">Open it in your slicer (Anycubic Slicer Next, Orca, Bambu Studio) — every part is already on its filament slot.</div>`;
  $('exportDlg').showModal();
  status('Exported ' + r.saved);
}, 'Export');
$('closeDlg').onclick = () => $('exportDlg').close();
$('showFolder').onclick = () => lastExport && api('/api/open_folder', { path: lastExport }).catch(() => {});

// ------------------------------------------------------------------ boot
(async function boot() {
  resize();
  requestAnimationFrame(frameLoop);
  const st = await api('/api/state');
  slots = st.slots; settings = { ...settings, ...st.settings }; library = st.library;
  project = { ...project, ...(st.project || {}) };
  renderSlots(); renderSettings(); renderLibrary(); updateBase();
  $('exportPath').value = project.export_path || '';
  renderList(); renderProps();
  if (st.model) {
    $('modelPath').value = st.model;
    await guarded(async () => afterModelLoaded({ loaded: st.model, project: st.project, bodies: [] }), 'Reopen model');
  } else if (library.length) $('libBox').open = true;
})();

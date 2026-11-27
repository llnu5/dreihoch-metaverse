import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { DRACOLoader } from 'three/addons/loaders/DRACOLoader.js';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { OBJLoader } from 'three/addons/loaders/OBJLoader.js';
import { MTLLoader } from 'three/addons/loaders/MTLLoader.js';
import { Rhino3dmLoader } from 'three/addons/loaders/3DMLoader.js';
import { Reflector } from 'three/addons/objects/Reflector.js';

// ---------------------------------------------------------------------------
//  Szene, Kamera, Renderer
// ---------------------------------------------------------------------------
const app = document.getElementById('app');
const scene = new THREE.Scene();
scene.background = new THREE.Color(0x0b0d10);

const camera = new THREE.PerspectiveCamera(70, window.innerWidth / window.innerHeight, 0.02, 2000);

const renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance' });
renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
renderer.setSize(window.innerWidth, window.innerHeight);
renderer.outputColorSpace = THREE.SRGBColorSpace;
// Unbeleuchtete, fotografisch gebackene Texturen -> ohne Tone-Mapping
// werden die Original-Farben des Scans am genauesten wiedergegeben.
renderer.toneMapping = THREE.NoToneMapping;
app.appendChild(renderer.domElement);
renderer.domElement.tabIndex = 0;

// ---------------------------------------------------------------------------
//  Licht – Matterport-Texturen sind bereits "gebacken", daher kräftiges
//  Ambient-Licht damit alles gut sichtbar ist.
// ---------------------------------------------------------------------------
const baseHemi = new THREE.HemisphereLight(0xffffff, 0x404550, 2.2); baseHemi.name = 'baselight';
const dir = new THREE.DirectionalLight(0xffffff, 1.1); dir.position.set(5, 12, 8); dir.name = 'baselight';
const dir2 = new THREE.DirectionalLight(0xffffff, 0.5); dir2.position.set(-8, 6, -6); dir2.name = 'baselight';
scene.add(baseHemi, dir, dir2);

// ---------------------------------------------------------------------------
//  Zustand
// ---------------------------------------------------------------------------
let model = null;
let modelCenter = new THREE.Vector3();
let modelRadius = 10;
let modelBox = new THREE.Box3();
let litModel = false;          // true bei Rhino/CAD (beleuchtet) -> Daylight-Panel
let projectData = null;        // geladene Projekt-Zeile (inkl. settings)
const home = { pos: new THREE.Vector3(), target: new THREE.Vector3() };
let mode = 'walk';            // 'walk' | 'orbit'

// --- Brennweite (Focal length): 35-mm-Vollformat, vertikales FOV ---
let lensMM = 40;
const lensToFov = (mm) => 2 * Math.atan(12 / mm) * 180 / Math.PI;
function applyLens(mm) {
  lensMM = Math.max(12, Math.min(150, mm));
  camera.fov = lensToFov(lensMM);
  camera.updateProjectionMatrix();
}

// ---------------------------------------------------------------------------
//  Modell laden – je nach Projekt: Standard-GLB / Matterport-ZIP / Rhino-.3dm
// ---------------------------------------------------------------------------
const loaderEl = document.getElementById('loader');
const barfill = document.getElementById('barfill');
const pctEl = document.getElementById('pct');
const subEl = loaderEl ? loaderEl.querySelector('.sub') : null;

let scanGroup = null, cadGroup = null;   // Rhino: Layer "3D_Scan" vs. restliche Geometrie (CAD)
let scanViewMode = null;                 // null = kein Scan-Switch; sonst 'cad' | 'scan' (für Annotations-Filter)
let scanStartMode = 'cad';               // Start-Ansicht: 'scan' bei reinen Scan-Projekten (sonst bliebe es leer)

function setProgress(loaded, total) {
  if (total) { const p = Math.min(100, Math.round((loaded / total) * 100)); barfill.style.width = p + '%'; pctEl.innerHTML = p + '&nbsp;%'; }
  else { pctEl.innerHTML = (loaded / 1048576).toFixed(1) + '&nbsp;MB'; }
}
function loadError(msg) { console.error(msg); const e = document.getElementById('err'); e.style.display = 'block'; e.textContent = msg; }

// Unbeleuchtete, doppelseitige Materialien (Matterport: Licht ist gebacken)
function applyUnlit(root) {
  root.traverse((o) => {
    if (!o.isMesh) return;
    o.frustumCulled = true;
    const mats = Array.isArray(o.material) ? o.material : [o.material];
    const conv = mats.map((m) => {
      if (!m) return m;
      const map = m.map || null;
      if (map) map.colorSpace = THREE.SRGBColorSpace;
      const b = new THREE.MeshBasicMaterial({ map, color: map ? 0xffffff : (m.color || new THREE.Color(0xcccccc)), side: THREE.DoubleSide });
      m.dispose?.();
      return b;
    });
    o.material = Array.isArray(o.material) ? conv : conv[0];
  });
}

// Einfaches Daylight-Modell (Himmel + Sonne) für Rhino/CAD
function addDaylight() {
  scene.children.filter((o) => o.name === 'baselight').forEach((o) => scene.remove(o));
  scene.background = new THREE.Color(0xdfe7ef);
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.0;
  const hemi = new THREE.HemisphereLight(0xdfeaff, 0x9a8f80, 1.2); hemi.name = 'daylight';
  const sun = new THREE.DirectionalLight(0xfff3e2, 2.4); sun.position.set(8, 16, 6); sun.name = 'daylight';
  const fill = new THREE.DirectionalLight(0xbfd4ff, 0.5); fill.position.set(-10, 6, -8); fill.name = 'daylight';
  scene.add(hemi, sun, fill);
}

// Robuste Bounding-Box: ignoriert weit entfernte Ausreißer (z. B. 2D-Pläne,
// Planköpfe, Logos), die sonst die Start-Kamera extrem weit weg schieben.
function robustModelBox(root) {
  root.updateMatrixWorld(true);
  const centers = [], boxes = [];
  root.traverse((o) => {
    if (!o.isMesh || o.visible === false) return;     // ausgeblendete (Off-Layer) nicht mitrahmen
    const b = new THREE.Box3().setFromObject(o);
    if (!b.isEmpty()) { boxes.push(b); centers.push(b.getCenter(new THREE.Vector3())); }
  });
  if (boxes.length === 0) return new THREE.Box3().setFromObject(root);
  const med = (arr) => { const s = [...arr].sort((a, b) => a - b); return s[Math.floor(s.length / 2)]; };
  const mc = new THREE.Vector3(med(centers.map((c) => c.x)), med(centers.map((c) => c.y)), med(centers.map((c) => c.z)));
  const dist = centers.map((c) => c.distanceTo(mc)).sort((a, b) => a - b);
  const p75 = dist[Math.floor(dist.length * 0.75)] || 0;
  const thr = p75 * 1.5 + 1;
  const box = new THREE.Box3();
  boxes.forEach((b, i) => { if (centers[i].distanceTo(mc) <= thr) box.union(b); });
  return box.isEmpty() ? new THREE.Box3().setFromObject(root) : box;
}

function finishLoad(root) {
  model = root;
  model.updateMatrixWorld(true);
  scene.add(model);
  const box = robustModelBox(model);
  modelBox = box.clone();
  box.getCenter(modelCenter);
  const size = box.getSize(new THREE.Vector3());
  modelRadius = Math.max(size.x, size.y, size.z) * 0.5 || 5;
  const eyeHeight = box.min.y + Math.min(1.7, size.y * 0.5);
  home.pos.set(modelCenter.x + modelRadius * 0.85, eyeHeight + modelRadius * 0.45, modelCenter.z + modelRadius * 0.85);
  home.target.set(modelCenter.x, eyeHeight, modelCenter.z);
  // Gespeicherte Rhino-Startkamera (aus dem Plugin) bevorzugen
  try {
    const cam = projectData && projectData.settings && projectData.settings.start_camera;
    if (cam && cam.pos && cam.target) {
      home.pos.set(cam.pos[0], cam.pos[1], cam.pos[2]);
      home.target.set(cam.target[0], cam.target[1], cam.target[2]);
      // Brennweite NICHT aus der Aufnahme – Start immer 40 mm (per Slider änderbar)
    }
  } catch (e) {}
  applyLens(40);                 // Start-Brennweite immer 40 mm
  setupLensControl();
  // Near-Clipping an Modellgröße koppeln (max 40 cm) -> kleine Modelle/Scans werden nicht weggeclippt
  camera.near = Math.min(0.4, Math.max(0.005, modelRadius * 0.01));
  camera.far = modelRadius * 60;
  camera.updateProjectionMatrix();
  resetView();
  loaderEl.classList.add('hidden');
  setTimeout(() => (loaderEl.style.display = 'none'), 700);
  renderer.domElement.focus();
  window.dispatchEvent(new CustomEvent('viewer-ready'));
}

// --- Standard-GLB / Matterport-GLB ---
const draco = new DRACOLoader();
draco.setDecoderPath('https://cdn.jsdelivr.net/npm/three@0.160.0/examples/jsm/libs/draco/');
const gltfLoader = new GLTFLoader(); gltfLoader.setDRACOLoader(draco);
function loadGLB(url) {
  litModel = false;
  gltfLoader.load(url, (g) => { const r = g.scene; r.rotateX(-Math.PI / 2); applyUnlit(r); finishLoad(r); },
    (x) => setProgress(x.loaded, x.lengthComputable ? x.total : 0),
    () => loadError('Failed to load the model. Please open over HTTPS, not via double-click.'));
}

// --- Matterport-ZIP (OBJ + Texturen direkt im Browser) ---
const baseName = (p) => p.split(/[\\/]/).pop().toLowerCase();
async function loadMatterportZip(url) {
  litModel = false;
  try {
    if (subEl) subEl.textContent = 'Loading & unpacking scan …';
    const res = await fetch(url);
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const total = +res.headers.get('content-length') || 0;
    const reader = res.body.getReader(); const chunks = []; let loaded = 0;
    for (;;) { const { done, value } = await reader.read(); if (done) break; chunks.push(value); loaded += value.length; setProgress(loaded, total); }
    const JSZip = (await import('https://cdn.jsdelivr.net/npm/jszip@3.10.1/+esm')).default;
    const zip = await JSZip.loadAsync(await new Blob(chunks).arrayBuffer());
    const files = Object.values(zip.files).filter((f) => !f.dir);
    const objFile = files.find((f) => f.name.toLowerCase().endsWith('.obj'));
    const mtlFile = files.find((f) => f.name.toLowerCase().endsWith('.mtl'));
    if (!objFile) throw new Error('No .obj file found in the ZIP.');
    if (subEl) subEl.textContent = 'Loading textures …';
    const texUrls = {};
    for (const f of files) if (/\.(jpe?g|png)$/i.test(f.name)) texUrls[baseName(f.name)] = URL.createObjectURL(await f.async('blob'));
    const manager = new THREE.LoadingManager();
    manager.setURLModifier((u) => texUrls[baseName(u)] || u);
    let materials = null;
    if (mtlFile) { const mtl = new MTLLoader(manager).parse(await mtlFile.async('text'), ''); mtl.preload(); materials = mtl; }
    const objLoader = new OBJLoader(manager);
    if (materials) objLoader.setMaterials(materials);
    const root = objLoader.parse(await objFile.async('text'));
    root.rotateX(-Math.PI / 2);
    applyUnlit(root);
    finishLoad(root);
  } catch (e) { loadError('Could not load 3D Scan: ' + e.message); }
}

// --- Rhino .3dm ---
// Neuer Weg: vorkonvertiertes GLB (gzip), schnell für Kunden, Metadaten gebacken
async function loadRhinoGLB(url, has2d) {
  if (subEl) subEl.textContent = 'Loading model …';
  try {
    const res = await fetch(url);
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const total = +res.headers.get('content-length') || 0;
    const reader = res.body.getReader(); const chunks = []; let loaded = 0;
    for (;;) { const { done, value } = await reader.read(); if (done) break; chunks.push(value); loaded += value.length; setProgress(loaded, total); }
    let buf = await new Blob(chunks).arrayBuffer();
    if (/\.gz(\?|$)/i.test(url)) {
      if (subEl) subEl.textContent = 'Unpacking model …';
      const ds = new DecompressionStream('gzip'); const w = ds.writable.getWriter(); w.write(new Uint8Array(buf)); w.close();
      buf = await new Response(ds.readable).arrayBuffer();
    }
    gltfLoader.parse(buf, '', async (gltf) => {
      try {
        const info = gltf.scene.userData && gltf.scene.userData.dreihoch;
        if (info && info.baked) {
          bakedInfo = info; await applyBakedLightmaps(gltf);
          if (info.world) { try { bakedWorld = await loadBakedWorld(gltf, info.world); } catch (e) { console.warn('[baked] world panorama failed', e); } }
        }
        processRhinoGLB(gltf.scene, has2d);
      } catch (e) { console.error(e); loadError('Could not process model: ' + e.message); }
    }, (e) => { console.error(e); loadError('Could not load GLB model.'); });
  } catch (e) { loadError('Could not load model: ' + e.message); }
}

// ---------------------------------------------------------------------------
//  Gebackene Projekte (Blender-Plugin): Licht steckt als Lightmap im GLB
//  (material.extras.lm = { tex, uv, scale }). Die Lightmap liefert NUR diffuse
//  Bestrahlung; Glanz/Spiegelung bleibt Echtzeit -> Metall bleibt Metall.
// ---------------------------------------------------------------------------
let bakedInfo = null;
// Planar-Spiegel: Flaechen mit Material "Spiegel"/"Mirror", die eben und gross genug sind (vom
// Blender-Plugin erkannt, max. 3). Jede rendert die Szene einmal gespiegelt -> exakt und scharf.
let bakedMirrors = [];
let mirrorBusy = false;      // keine Spiegel-im-Spiegel-Kaskade (wuerde die Renderzahl vervielfachen)
function buildBakedMirrors(root, list) {
  const dpr = renderer.getPixelRatio();
  const tw = Math.min(2048, Math.round(window.innerWidth * dpr * 0.75)), th = Math.min(2048, Math.round(window.innerHeight * dpr * 0.75));
  for (const m of list.slice(0, 3)) {
    try {
      const t = m.tris || []; if (t.length < 6) continue;
      const pos = new Float32Array((t.length / 2) * 3), nor = new Float32Array((t.length / 2) * 3);
      for (let i = 0, j = 0; i < t.length; i += 2, j += 3) { pos[j] = t[i]; pos[j + 1] = t[i + 1]; pos[j + 2] = 0; nor[j + 2] = 1; }
      const g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.BufferAttribute(pos, 3)); g.setAttribute('normal', new THREE.BufferAttribute(nor, 3));
      g.computeBoundingSphere(); g.computeBoundingBox();
      const r = new Reflector(g, { textureWidth: tw, textureHeight: th, clipBias: 0.003 });
      r.material.side = THREE.DoubleSide;
      // Standard-Reflector mischt ein (im linearen Farbraum zu dunkles) Grau hinein -> Spiegelbild direkt
      // ausgeben, nur leicht abgedunkelt wie ein echter Spiegel
      r.material.fragmentShader = r.material.fragmentShader.replace('gl_FragColor = vec4( blendOverlay( base.rgb, color ), 1.0 );', 'gl_FragColor = vec4( base.rgb * 0.93, 1.0 );');
      // Der Spiegel liegt 4 mm vor der Original-Flaeche. Mit Post-Processing ist der Tiefenpuffer nur
      // 16 Bit genau -> ab ~2 m gewann die Original-Flaeche (Probe-Spiegelung). Polygon-Offset zieht
      // den Spiegel in der Tiefe verlaesslich nach vorn, unabhaengig von der Entfernung.
      r.material.polygonOffset = true; r.material.polygonOffsetFactor = -2; r.material.polygonOffsetUnits = -16;
      r.material.needsUpdate = true;
      const U = new THREE.Vector3(...m.u), V = new THREE.Vector3(...m.v), N = new THREE.Vector3(...m.n);
      const O = new THREE.Vector3(...m.origin).addScaledVector(N, 0.004);      // 4 mm vor der Spiegelflaeche
      r.matrix.makeBasis(U, V, N).setPosition(O); r.matrixAutoUpdate = false;
      r.name = 'dh-mirror'; r.userData.isMirror = true;
      const inner = r.onBeforeRender;
      r.onBeforeRender = function (rn, sc, cam) {
        if (mirrorBusy) return;
        mirrorBusy = true;
        try { inner.call(this, rn, sc, cam); } finally { mirrorBusy = false; }
      };
      root.add(r); bakedMirrors.push(r);
    } catch (e) { console.warn('[baked] mirror failed', e); }
  }
}
let bakedWorld = null;       // Blender-Welt (HDRI/Himmel) als HDR-Equirect -> Hintergrund + Spiegelungen
// Panorama ist log-kodiert im GLB (wie die Lightmap) -> hier zu einer HDR-Textur dekodieren
async function loadBakedWorld(gltf, w) {
  const t = await gltf.parser.getDependency('texture', w.tex);
  const im = t.image, W = im.width, H = im.height;
  const cv = document.createElement('canvas'); cv.width = W; cv.height = H;
  const g = cv.getContext('2d', { willReadFrequently: true }); g.drawImage(im, 0, 0);
  const px = g.getImageData(0, 0, W, H).data;
  const c = w.c || 256, n = Math.log2(1 + c * (w.k || 16));
  const lut = new Uint16Array(256);
  for (let i = 0; i < 256; i++) lut[i] = THREE.DataUtils.toHalfFloat((Math.pow(2, (i / 255) * n) - 1) / c);
  const one = THREE.DataUtils.toHalfFloat(1), out = new Uint16Array(W * H * 4);
  for (let y = 0; y < H; y++) {                       // Zeilen spiegeln: DataTexture beginnt unten
    const src = (H - 1 - y) * W * 4, dst = y * W * 4;
    for (let x = 0; x < W * 4; x += 4) { out[dst + x] = lut[px[src + x]]; out[dst + x + 1] = lut[px[src + x + 1]]; out[dst + x + 2] = lut[px[src + x + 2]]; out[dst + x + 3] = one; }
  }
  const tex = new THREE.DataTexture(out, W, H, THREE.RGBAFormat, THREE.HalfFloatType);
  tex.mapping = THREE.EquirectangularReflectionMapping; tex.colorSpace = THREE.LinearSRGBColorSpace;
  tex.minFilter = THREE.LinearFilter; tex.magFilter = THREE.LinearFilter; tex.wrapS = THREE.RepeatWrapping; tex.needsUpdate = true;
  return tex;
}
// Diffuses Umgebungslicht (IBL) abschalten - das steckt schon in der Lightmap. Spiegelung bleibt.
const BAKED_LIGHT_CHUNK = THREE.ShaderChunk.lights_fragment_maps.replace('iblIrradiance += getIBLIrradiance( geometryNormal );', '');
function patchBakedMaterial(m, lm) {
  // Lightmap ist log-kodiert (HDR in 8 Bit): L = (2^(y * log2(1 + C*K)) - 1) / C
  const c = (lm.c || 256).toFixed(1), n = Math.log2(1 + (lm.c || 256) * (lm.k || 16)).toFixed(6);
  const chunk = lm.enc === 'log'
    ? BAKED_LIGHT_CHUNK.replace('vec3 lightMapIrradiance = lightMapTexel.rgb * lightMapIntensity;',
        `vec3 lightMapIrradiance = ( exp2( lightMapTexel.rgb * ${n} ) - 1.0 ) / ${c} * lightMapIntensity;`)
    : BAKED_LIGHT_CHUNK;
  m.onBeforeCompile = (sh) => { sh.fragmentShader = sh.fragmentShader.replace('#include <lights_fragment_maps>', chunk); };
  m.customProgramCacheKey = () => 'dh-baked-' + (lm.enc || 'srgb') + c + n;
  m.needsUpdate = true;
}
// Dichte Kleinteile: Licht steckt pro Vertex in COLOR_0 (HDR, E/pi) statt in der Lightmap.
function patchVertexLit(m) {
  m.vertexColors = true;
  m.onBeforeCompile = (sh) => {
    sh.fragmentShader = sh.fragmentShader
      .replace('#include <color_fragment>', '')                         // Vertexfarbe ist LICHT, nicht Materialfarbe
      .replace('#include <lights_fragment_maps>', BAKED_LIGHT_CHUNK + '\n#ifdef USE_COLOR\n\tirradiance += vColor.rgb * PI;\n#endif\n');
  };
  m.customProgramCacheKey = () => 'dh-baked-vertex';
  m.needsUpdate = true;
}
async function applyBakedLightmaps(gltf) {
  if (subEl) subEl.textContent = 'Preparing baked lighting …';
  const cache = new Map(); const jobs = []; const seen = new Set();
  gltf.scene.traverse((o) => {
    if (!o.isMesh) return;
    (Array.isArray(o.material) ? o.material : [o.material]).forEach((m) => {
      if (!m || seen.has(m)) return; seen.add(m);
      const lm = m.userData && m.userData.lm;
      if (m.userData && m.userData.vl) { patchVertexLit(m); return; }
      if (!lm) return;
      jobs.push((async () => {
        const key = lm.tex + ':' + (lm.uv || 0);
        if (!cache.has(key)) cache.set(key, gltf.parser.getDependency('texture', lm.tex).then((t) => {
          const c = t.clone(); c.channel = lm.uv || 0; c.colorSpace = lm.enc === 'log' ? THREE.NoColorSpace : THREE.SRGBColorSpace;
          c.generateMipmaps = false; c.minFilter = THREE.LinearFilter; c.magFilter = THREE.LinearFilter; c.needsUpdate = true;
          return c;
        }));
        m.lightMap = await cache.get(key);
        // Lightmap = Cycles "Diffuse Direct+Indirect" (= E/pi) -> zurueck auf Bestrahlung
        m.lightMapIntensity = (lm.enc === 'log' ? 1 : (lm.scale || 1)) * Math.PI;
        patchBakedMaterial(m, lm);
      })());
    });
  });
  await Promise.all(jobs);
}
function processRhinoGLB(root, has2d) {
  const glassMat = new THREE.MeshPhysicalMaterial({ color: 0xbfe0ee, metalness: 0, roughness: 0.06, transmission: 0.0, transparent: true, opacity: 0.26, side: THREE.DoubleSide, depthWrite: false });
  if (bakedInfo) patchBakedMaterial(glassMat, {});     // gebacken: Glas nur spiegeln, kein diffuses Umgebungslicht
  const sc = [], cd = [];
  root.traverse((o) => {
    if (!o.isMesh) return;
    o.frustumCulled = true;
    const isGlass = o.userData && o.userData.gmat === 'glass';
    const isScan = o.userData && o.userData.grp === 'scan';
    if (isGlass) { o.material = glassMat; o.userData.isGlass = true; o.renderOrder = 2; }
    else if (isScan) {
      // Scan = fotogetreu -> unlit (wie Matterport): Beleuchtung/AO/IBL ignorieren, Textur 1:1 zeigen
      const toUnlit = (m) => new THREE.MeshBasicMaterial({ map: m && m.map ? m.map : null, vertexColors: !!(m && m.vertexColors), color: (m && (m.map || m.vertexColors)) ? 0xffffff : (m && m.color ? m.color.clone() : new THREE.Color(0xcccccc)), side: THREE.DoubleSide });
      o.material = Array.isArray(o.material) ? o.material.map(toUnlit) : toUnlit(o.material);
    }
    (isScan ? sc : cd).push(o);
  });
  scanGroup = null; cadGroup = null;
  // Nur gruppieren, wenn ein 3D_Scan existiert (Gruppen ZUERST anhängen, dann erst rotieren -> keine Doppel-Rotation)
  if (has2d && sc.length > 0) {
    scanGroup = new THREE.Group(); cadGroup = new THREE.Group();
    root.add(scanGroup, cadGroup);
    sc.forEach((o) => scanGroup.attach(o));
    cd.forEach((o) => cadGroup.attach(o));
    // Reines Scan-Projekt (keine CAD-Geometrie) -> Scan direkt zeigen, sonst bleibt der Viewer leer
    scanStartMode = (cd.length === 0) ? 'scan' : 'cad';
    const showScan = scanStartMode === 'scan';
    cadGroup.visible = !showScan; scanGroup.visible = showScan;
  }
  if (bakedInfo && Array.isArray(bakedInfo.mirrors) && bakedInfo.mirrors.length) buildBakedMirrors(root, bakedInfo.mirrors);
  root.rotateX(-Math.PI / 2);          // einmalige Drehung (Rhino Z-up -> Y-up), NACH dem Umhängen
  finishLoad(root);
  if (scanGroup) setupScanSwitch();
}

function loadRhino(url, has2d) {
  litModel = true;
  if (subEl) subEl.textContent = 'Loading Rhino model …';
  addDaylight();
  if (/\.glb(\.gz)?(\?|$)/i.test(url)) { loadRhinoGLB(url, has2d); return; }   // konvertierte GLB-Projekte (ggf. gzip)
  const rl = new Rhino3dmLoader();
  rl.setLibraryPath('https://cdn.jsdelivr.net/npm/rhino3dm@8.4.0/');
  rl.load(url, (root) => {
    root.rotateX(-Math.PI / 2);
    postProcessRhino(root);
    if (has2d) splitByScanLayer(root);
    finishLoad(root);
    if (has2d && scanGroup) setupScanSwitch();
  }, (x) => setProgress(x.loaded, x.lengthComputable ? x.total : 0),
     () => loadError('Could not load Rhino file (.3dm).'));
}

function rhinoLayerName(obj, layers) {
  const idx = obj.userData && obj.userData.attributes ? obj.userData.attributes.layerIndex : null;
  if (idx == null || !layers || !layers[idx]) return null;
  const l = layers[idx];
  return typeof l === 'string' ? l : (l.name || null);
}

function rhinoLayers(root) {
  return (root.userData && (root.userData.layers || (root.userData.document && root.userData.document.layers))) || null;
}
const isScanLayerName = (name) => !!name && (/3d[\s_-]?scan/i.test(name) || /^\s*scan\s*$/i.test(name));

// Rhino-Nachbearbeitung:
//  - Linien/Kurven/Punkte NICHT zeichnen (z. B. Pläne/Planköpfe, Bemaßung)
//  - Glas-Material auf Layern, deren Name "glas"/"glass" enthält
function postProcessRhino(root) {
  const layers = rhinoLayers(root);
  const glassMat = new THREE.MeshPhysicalMaterial({
    color: 0xbfe0ee, metalness: 0, roughness: 0.06, transmission: 0.0,
    transparent: true, opacity: 0.26, side: THREE.DoubleSide, depthWrite: false,
  });
  const remove = [];
  root.traverse((o) => {
    if (o.isLine || o.isLineSegments || o.isPoints) { remove.push(o); return; }
    if (!o.isMesh) return;
    const idx = o.userData && o.userData.attributes ? o.userData.attributes.layerIndex : null;
    const layer = (layers && idx != null) ? layers[idx] : null;
    const name = layer ? (typeof layer === 'string' ? layer : (layer.name || '')) : '';
    const ln = name.toLowerCase();
    const isGlass = ln.includes('glas') || ln.includes('glaß');
    if (isGlass) {
      o.material = glassMat;
      o.userData.isGlass = true;
      o.renderOrder = 2;
    } else if (isScanLayerName(name)) {
      // Scan-Layer NICHT ausblenden, auch wenn er in Rhino aus ist -> kommt mit
    } else if (layer && (layer.visible === false || ln === 'hide')) {
      o.visible = false;          // Layer in Rhino ausgeblendet (oder Layer heißt "hide")
    }
  });
  remove.forEach((o) => { if (o.parent) o.parent.remove(o); o.geometry && o.geometry.dispose(); });
}
function splitByScanLayer(root) {
  const layers = (root.userData && (root.userData.layers
    || (root.userData.document && root.userData.document.layers))) || null;
  scanGroup = new THREE.Group(); cadGroup = new THREE.Group();
  const sc = [], cd = [];
  root.traverse((o) => {
    if (!o.isMesh && !o.isLine && !o.isPoints) return;
    const n = rhinoLayerName(o, layers);
    const scan = isScanLayerName(n);
    if (scan && o.isMesh) {       // Scan unlit (fotogetreu, wie Matterport)
      const m = Array.isArray(o.material) ? o.material[0] : o.material;
      o.material = new THREE.MeshBasicMaterial({ map: m && m.map ? m.map : null, vertexColors: !!(m && m.vertexColors), color: (m && (m.map || m.vertexColors)) ? 0xffffff : (m && m.color ? m.color.clone() : new THREE.Color(0xcccccc)), side: THREE.DoubleSide });
    }
    (scan ? sc : cd).push(o);
  });
  sc.forEach((o) => scanGroup.attach(o));
  cd.forEach((o) => cadGroup.attach(o));
  root.add(scanGroup, cadGroup);
  cadGroup.visible = true; scanGroup.visible = false;     // Standard: CAD-Ansicht
  if (scanGroup.children.length === 0) scanGroup = null;   // kein Scan erkennbar -> kein Switch
}
let lensUiDone = false;
function setupLensControl() {
  if (lensUiDone) return; lensUiDone = true;
  const topbar = document.getElementById('topbar');
  if (!topbar) return;
  const css = document.createElement('style');
  css.textContent = `
    #lens-pop { position:fixed; display:none; z-index:30; width:230px; padding:13px 15px;
      background:var(--mat-2); -webkit-backdrop-filter:var(--blur); backdrop-filter:var(--blur);
      border:1px solid var(--hairline); border-radius:14px; box-shadow:var(--shadow); color:var(--label); }
    #lens-pop.open { display:block; }
    #lens-pop .row { display:flex; justify-content:space-between; align-items:center; font-size:12.5px; color:var(--label2); margin-bottom:9px; }
    #lens-pop .row b { color:var(--label); font-variant-numeric:tabular-nums; font-weight:600; }
    #lens-slider { width:100%; accent-color:var(--blue); }
    #lens-pop .ticks { position:relative; height:13px; font-size:10px; color:var(--label3); margin-top:4px; }
    #lens-pop .ticks span { position:absolute; top:0; white-space:nowrap; }`;
  document.head.appendChild(css);

  const sep = document.createElement('div'); sep.className = 'sep';
  const btn = document.createElement('button'); btn.className = 'btn'; btn.id = 'lens-btn';
  btn.setAttribute('data-tip', 'Focal length'); btn.setAttribute('aria-label', 'Focal length');
  btn.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3.3"/><path d="M12 3v2.5M12 18.5V21M3 12h2.5M18.5 12H21"/></svg><span>Lens</span>';
  topbar.append(sep, btn);

  const LMIN = 12, LMAX = 150;
  // Ticks nach echtem Wert positionieren (Slider ist linear!) + ~14px Daumenbreite kompensieren
  const tickHtml = [12, 35, 85, 150].map((v) => {
    const pct = (v - LMIN) / (LMAX - LMIN) * 100;
    const off = ((0.5 - pct / 100) * 14).toFixed(1);
    const tx = v === LMIN ? '0' : v === LMAX ? '-100%' : '-50%';
    return '<span style="left:calc(' + pct + '% + ' + off + 'px);transform:translateX(' + tx + ')">' + v + '</span>';
  }).join('');
  const pop = document.createElement('div'); pop.id = 'lens-pop';
  pop.innerHTML = '<div class="row"><span>Focal length</span><b id="lens-val">40 mm</b></div>' +
    '<input id="lens-slider" type="range" min="' + LMIN + '" max="' + LMAX + '" step="1" value="40">' +
    '<div class="ticks">' + tickHtml + '</div>';
  document.body.appendChild(pop);
  const slider = pop.querySelector('#lens-slider'), valEl = pop.querySelector('#lens-val');
  slider.addEventListener('input', () => { const mm = +slider.value; applyLens(mm); valEl.textContent = mm + ' mm'; });
  btn.addEventListener('click', (e) => {
    e.stopPropagation();
    const open = pop.classList.toggle('open'); btn.classList.toggle('active', open);
    if (open) {
      const r = btn.getBoundingClientRect();
      pop.style.left = Math.min(window.innerWidth - 240, Math.max(8, r.left + r.width / 2 - 115)) + 'px';
      pop.style.top = (r.bottom + 10) + 'px';
      slider.value = Math.round(lensMM); valEl.textContent = Math.round(lensMM) + ' mm';
    }
  });
  document.addEventListener('click', (e) => { if (pop.classList.contains('open') && !pop.contains(e.target) && e.target !== btn) { pop.classList.remove('open'); btn.classList.remove('active'); } });
}

function setupScanSwitch() {
  const startScan = scanStartMode === 'scan';
  scanViewMode = startScan ? 'scan' : 'cad';   // Scan-Switch existiert -> Annotationen nach Modus gefiltert
  const topbar = document.getElementById('topbar');
  const sep = document.createElement('div'); sep.className = 'sep';
  const seg = document.createElement('div'); seg.className = 'seg'; seg.id = 'scan-switch';
  const ICN_CAD = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2.5l8.5 4.75v9.5L12 21.5l-8.5-4.75v-9.5z"/><path d="M3.7 7.3l8.3 4.7 8.3-4.7M12 12v9.5"/></svg>`;
  const ICN_SCAN = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h3l1.4-2h7.2L17 7h3v12H4z"/><circle cx="12" cy="13" r="3.4"/></svg>`;
  seg.innerHTML = `<button class="btn${startScan ? '' : ' active'}" data-v="cad" data-tip="3D Model (CAD)" aria-label="CAD">${ICN_CAD}<span>CAD</span></button>
                   <button class="btn${startScan ? ' active' : ''}" data-v="scan" data-tip="3D Scan" aria-label="Scan">${ICN_SCAN}<span>Scan</span></button>`;
  topbar.append(sep, seg);
  seg.querySelectorAll('button').forEach((b) => b.addEventListener('click', () => {
    const scan = b.dataset.v === 'scan';
    scanGroup.visible = scan; cadGroup.visible = !scan;
    scanViewMode = scan ? 'scan' : 'cad';
    seg.querySelectorAll('button').forEach((x) => x.classList.toggle('active', x === b));
    // Scan-Modus: flach/unlit auf weiß, kein Post-Processing. CAD: normal gerendert.
    window.dispatchEvent(new CustomEvent('scan-mode', { detail: { scan, mode: scanViewMode } }));
  }));
  // Initial: Start-Modus bekanntgeben (reine Scan-Projekte starten im Scan-Modus, sonst leer)
  window.dispatchEvent(new CustomEvent('scan-mode', { detail: { scan: startScan, mode: scanViewMode } }));
}

// --- Entscheiden, was geladen wird ---
function showNoProject() {
  const h1 = loaderEl.querySelector('h1'); if (h1) h1.textContent = 'No project selected';
  if (subEl) subEl.textContent = 'Open a project via its link.';
  const bar = loaderEl.querySelector('.bar'); if (bar) bar.style.display = 'none';
  if (pctEl) pctEl.innerHTML = '<a href="./admin.html" style="color:var(--blue);text-decoration:none">Open admin page →</a>';
}

function startLoad() {
  const pid = window.PROJECT_ID;
  // Entwickler-Test: lokales GLB direkt laden (nur auf localhost), z. B. ?local=_local/model.glb
  const localFile = new URLSearchParams(location.search).get('local');
  if (!pid && localFile && /^(localhost|127\.0\.0\.1)$/.test(location.hostname) && /^[\w./-]+\.glb(\.gz)?$/.test(localFile) && !localFile.includes('..')) {
    projectData = { name: 'Local test', type: 'rhino', settings: {} };
    document.title = 'Local test · 3D Walkthrough';
    loadRhino('./' + localFile + '?t=' + Date.now(), false);
    return;
  }
  if (!pid) { showNoProject(); return; }   // no default model anymore
  fetch(`${window.SUPABASE_URL}/rest/v1/projects?id=eq.${pid}&select=*`, {
    headers: { apikey: window.SUPABASE_ANON_KEY, Authorization: 'Bearer ' + window.SUPABASE_ANON_KEY },
  }).then((r) => r.json()).then((rows) => {
    const p = rows && rows[0];
    if (!p) { loadError('Project not found.'); return; }
    // Streaming-Projekte (Blender live aus der Cloud) haben eine eigene Seite
    if (p.type === 'stream') { location.replace('./stream.html' + location.search); return; }
    projectData = p;
    document.title = p.name + ' · 3D Walkthrough';
    // Versions-Query bricht den CDN-/Browser-Cache nach einem Update auf
    const url = window.STORAGE_BASE + p.file_path + '?v=' + (p.version || 1);
    if (p.type === 'rhino') loadRhino(url, !!p.has_2d_scan);
    else loadMatterportZip(url);
  }).catch((e) => loadError('Could not load project: ' + e.message));
}
startLoad();

// ---------------------------------------------------------------------------
//  Orbit-Controls (für "Umkreisen"-Modus)
// ---------------------------------------------------------------------------
const orbit = new OrbitControls(camera, renderer.domElement);
orbit.enableDamping = true;
orbit.dampingFactor = 0.08;
orbit.enabled = false;

// ---------------------------------------------------------------------------
//  Fly-Controls (Unity-Style: rechte Maustaste halten + WASD)
// ---------------------------------------------------------------------------
const keys = Object.create(null);
let looking = false;
// Fluggeschwindigkeit: 4 feste, realistische Stufen (Twinmotion-Stil, Tasten 1–4).
// Absolute m/s – nicht mehr an die Modellgröße gekoppelt.
const SPEED_PRESETS = [
  { name: 'Slow',    v: 0.7 },   // 1 – langsam, Details betrachten
  { name: 'Walking', v: 1.5 },   // 2 – normales Gehtempo (Standard)
  { name: 'Fast',    v: 4.0 },   // 3 – zügig durch den Raum
  { name: 'Fly',     v: 10.0 },  // 4 – Überflug / große Distanzen
];
const DEFAULT_SPEED = 1;
let speedIdx = DEFAULT_SPEED;
const euler = new THREE.Euler(0, 0, 0, 'YXZ');

const dom = renderer.domElement;

dom.addEventListener('contextmenu', (e) => e.preventDefault());

dom.addEventListener('mousedown', (e) => {
  if (mode !== 'walk') return;
  if (e.button === 2) {                 // rechte Maustaste -> umsehen
    looking = true;
    document.body.classList.add('looking');
    dom.requestPointerLock?.();
  }
});

window.addEventListener('mouseup', (e) => {
  if (e.button === 2 && looking) {
    looking = false;
    document.body.classList.remove('looking');
    if (document.pointerLockElement) document.exitPointerLock();
  }
});

document.addEventListener('pointerlockchange', () => {
  if (!document.pointerLockElement && looking) {
    looking = false;
    document.body.classList.remove('looking');
  }
});

const PITCH_LIMIT = Math.PI / 2 - 0.01;
// zentraler Umsehen-Helfer (für Rechtsklick, Linksklick-Ziehen und Pfeiltasten)
function applyLook(dYaw, dPitch) {
  euler.setFromQuaternion(camera.quaternion);
  euler.y -= dYaw;
  euler.x -= dPitch;
  euler.x = Math.max(-PITCH_LIMIT, Math.min(PITCH_LIMIT, euler.x));
  camera.quaternion.setFromEuler(euler);
}

// Rechtsklick (Pointer-Lock): umsehen über movementX/Y
dom.addEventListener('mousemove', (e) => {
  if (!looking || mode !== 'walk') return;
  applyLook((e.movementX || 0) * 0.0022, (e.movementY || 0) * 0.0022);
});

// Linksklick gedrückt ziehen = umsehen (trackpad-/mausfrei-freundlich).
// Nur im Fly-Modus und wenn kein Platzierungs-Werkzeug aktiv ist.
let dragLook = null;
dom.addEventListener('pointerdown', (e) => {
  if (mode !== 'walk' || e.button !== 0) return;
  if (document.body.classList.contains('cmt-placing') || document.body.classList.contains('meas-measuring')) return;
  dragLook = { x: e.clientX, y: e.clientY };
});
window.addEventListener('pointermove', (e) => {
  if (!dragLook) return;
  const dx = e.clientX - dragLook.x, dy = e.clientY - dragLook.y;
  dragLook.x = e.clientX; dragLook.y = e.clientY;
  applyLook(dx * 0.004, dy * 0.004);
});
window.addEventListener('pointerup', () => { dragLook = null; });

// Mausrad im Fly-Modus: nichts (Tempo läuft über die Stufen 1–4). Orbit zoomt selbst.
dom.addEventListener('wheel', (e) => { if (mode === 'walk') e.preventDefault(); }, { passive: false });

// Tastatureingaben in Textfeldern (Kommentare) dürfen die Kamera NICHT bewegen.
function isTyping() {
  const a = document.activeElement;
  return !!a && (a.tagName === 'INPUT' || a.tagName === 'TEXTAREA' || a.isContentEditable);
}

window.addEventListener('keydown', (e) => {
  if (isTyping()) return;
  keys[e.code] = true;
  if (e.code === 'KeyR') resetView();
  // Tasten 1–4 (auch Ziffernblock) -> Geschwindigkeitsstufe
  const m = /^(?:Digit|Numpad)([1-4])$/.exec(e.code);
  if (m) { e.preventDefault(); setSpeed(+m[1] - 1); }
});
window.addEventListener('keyup', (e) => { keys[e.code] = false; });
window.addEventListener('blur', () => { for (const k in keys) keys[k] = false; });

// ---------------------------------------------------------------------------
//  Modus-Umschaltung & UI
// ---------------------------------------------------------------------------
const btnWalk = document.getElementById('mode-walk');
const btnOrbit = document.getElementById('mode-orbit');
const speedBadge = document.getElementById('speedbadge');

// Geschwindigkeitsstufe setzen (Tasten 1–4 oder Klick im Controls-Panel)
function setSpeed(i) {
  speedIdx = Math.max(0, Math.min(SPEED_PRESETS.length - 1, i));
  const p = SPEED_PRESETS[speedIdx];
  const val = document.getElementById('speedval');
  if (val) val.textContent = `${p.name} · ${p.v.toFixed(1)} m/s`;
  document.querySelectorAll('#hud-speed .spd').forEach((b, n) => b.classList.toggle('on', n === speedIdx));
}
// Stufen im Controls-Panel anklickbar
document.querySelectorAll('#hud-speed .spd').forEach((b, n) => {
  b.addEventListener('click', (e) => { e.stopPropagation(); setSpeed(n); renderer.domElement.focus(); });
});

function setMode(m) {
  mode = m;
  const walk = m === 'walk';
  btnWalk.classList.toggle('active', walk);
  btnOrbit.classList.toggle('active', !walk);
  document.getElementById('hud-walk').style.display = walk ? '' : 'none';
  document.getElementById('hud-orbit').style.display = walk ? 'none' : '';
  speedBadge.style.display = walk ? '' : 'none';
  orbit.enabled = !walk;
  if (!walk) {
    orbit.target.copy(modelCenter);
    orbit.update();
  } else {
    renderer.domElement.focus();
  }
}
btnWalk.addEventListener('click', () => setMode('walk'));
btnOrbit.addEventListener('click', () => setMode('orbit'));

function resetView() {
  camera.position.copy(home.pos);
  camera.lookAt(home.target);
  setSpeed(DEFAULT_SPEED);
  if (mode === 'orbit') { orbit.target.copy(modelCenter); orbit.update(); }
}
document.getElementById('btn-reset').addEventListener('click', resetView);

// HUD ein-/ausklappen
const hud = document.getElementById('hud');
document.getElementById('hud-title').addEventListener('click', () => {
  hud.classList.toggle('collapsed');
  hud.querySelector('.toggle').textContent = hud.classList.contains('collapsed') ? 'show' : 'hide';
});

// ---------------------------------------------------------------------------
//  API für das Kommentar-/Annotationsmodul (comments.js)
// ---------------------------------------------------------------------------
const up = new THREE.Vector3(0, 1, 0);
const _ray = new THREE.Raycaster();
const frameCallbacks = [];      // werden jeden Frame aufgerufen (Pins, Mess-Labels…)
let tween = null;               // sanftes Anfliegen einer Stelle
let renderHook = null;          // optionales Rendering (Postprocessing/Pfadtracer)
let cameraMoved = false;        // Kamera hat sich diesen Frame bewegt (für Pfadtracer)
const _prevCamPos = new THREE.Vector3();
const _prevCamQuat = new THREE.Quaternion();

// Objekt + alle Eltern wirklich sichtbar? (Raycast trifft sonst versteckte Gruppen, z. B. Scan im CAD-Modus)
function _allVisible(o) {
  while (o) { if (o.visible === false) return false; o = o.parent; }
  return true;
}

// NDC (-1..1) -> Treffer auf SICHTBARER Modell-Geometrie oder null
function raycastModel(ndcX, ndcY) {
  if (!model) return null;
  _ray.setFromCamera({ x: ndcX, y: ndcY }, camera);
  const hits = _ray.intersectObject(model, true);
  for (let i = 0; i < hits.length; i++) { if (_allVisible(hits[i].object)) return hits[i]; }
  return null;
}

// 3D-Weltpunkt -> Bildschirmkoordinaten (px) + Sichtbarkeit
function worldToScreen(v) {
  const p = v.clone().project(camera);
  return {
    x: (p.x * 0.5 + 0.5) * window.innerWidth,
    y: (-p.y * 0.5 + 0.5) * window.innerHeight,
    behind: p.z > 1,
  };
}

// Ist der Punkt von der Kamera aus durch Geometrie verdeckt?
function isOccluded(point) {
  if (!model) return false;
  const dir = point.clone().sub(camera.position);
  const len = dir.length();
  if (len < 0.001) return false;
  dir.divideScalar(len);
  _ray.set(camera.position, dir);
  const hits = _ray.intersectObject(model, true);
  for (let i = 0; i < hits.length; i++) {
    if (!_allVisible(hits[i].object)) continue;     // versteckte Geometrie (Scan im CAD-Modus) ignorieren
    return hits[i].distance < len - 0.18;
  }
  return false;
}

// Kamera sanft zu einer Stelle bewegen und sie anschauen
function flyTo(point) {
  const dist = Math.min(3.0, Math.max(1.2, modelRadius * 0.4));
  const dir = new THREE.Vector3();
  camera.getWorldDirection(dir);
  const toPos = point.clone().add(dir.multiplyScalar(-dist));
  const m = new THREE.Matrix4().lookAt(toPos, point, up);
  const toQuat = new THREE.Quaternion().setFromRotationMatrix(m);
  tween = {
    fromPos: camera.position.clone(), toPos,
    fromQuat: camera.quaternion.clone(), toQuat,
    target: point.clone(), t: 0, dur: 0.7,
  };
  if (mode === 'orbit') orbit.target.copy(point);
}

// Kamera-Pose (Position + Blickrichtung) erfassen / animiert anfliegen (Bookmarks)
function getPose() {
  return { pos: camera.position.clone(), quat: camera.quaternion.clone() };
}
function flyToPose(pos, quat, dur) {
  setMode('walk');
  tween = {
    fromPos: camera.position.clone(), toPos: pos.clone(),
    fromQuat: camera.quaternion.clone(), toQuat: quat.clone(),
    target: null, t: 0, dur: dur || 1.2,
  };
}

function updateTween(dt) {
  tween.t += dt / tween.dur;
  const x = Math.min(1, tween.t);
  const k = x < 0.5 ? 2 * x * x : 1 - Math.pow(-2 * x + 2, 2) / 2; // easeInOutQuad
  camera.position.lerpVectors(tween.fromPos, tween.toPos, k);
  camera.quaternion.slerpQuaternions(tween.fromQuat, tween.toQuat, k);
  if (tween.t >= 1) tween = null;
}

// Öffentliche Schnittstelle
window.viewer = {
  THREE, scene, camera, renderer, domElement: dom,
  getModel: () => model,
  isWalkMode: () => mode === 'walk',
  isLooking: () => looking,
  isTweening: () => !!tween,                               // laeuft gerade ein Kameraflug (Bookmark, Kommentar)?
  raycastModel, worldToScreen, isOccluded, flyTo, flyToPose, getPose,
  addFrameCallback: (fn) => { frameCallbacks.push(fn); },
  setFrameCallback: (fn) => { frameCallbacks.push(fn); }, // additiv (Rückwärtskompatibilität)
  isLit: () => litModel,
  isBaked: () => bakedInfo,
  getBakedMirrors: () => bakedMirrors,                     // Planar-Spiegel (Reflector-Meshes)
  getBakedWorld: () => bakedWorld,                         // HDR-Equirect der Blender-Welt oder null                                // gebackenes Blender-Projekt (Lightmaps) oder null
  getBounds: () => ({ center: modelCenter.clone(), radius: modelRadius, box: modelBox.clone() }),
  getProject: () => projectData,
  getScanMode: () => scanViewMode,                         // null | 'cad' | 'scan' (für Annotations-Filter)
  setRenderHook: (fn) => { renderHook = fn; },             // null = Standard-Rendering
  getCameraMoved: () => cameraMoved,                       // für Pfadtracer-Reset
};

// ---------------------------------------------------------------------------
//  Render-Loop
// ---------------------------------------------------------------------------
const clock = new THREE.Clock();
const fwd = new THREE.Vector3();
const right = new THREE.Vector3();
const move = new THREE.Vector3();

function animate() {
  requestAnimationFrame(animate);
  const dt = Math.min(clock.getDelta(), 0.1);

  if (tween) updateTween(dt);

  if (mode === 'walk' && model && !isTyping() && !tween) {
    let speed = SPEED_PRESETS[speedIdx].v;
    if (keys['ShiftLeft'] || keys['ShiftRight']) speed *= 3.0;
    if (keys['ControlLeft'] || keys['ControlRight']) speed *= 0.3;

    // Pfeiltasten = umsehen (tastaturfreundlich, ohne Maus)
    const lr = 1.6 * dt;
    let dYaw = 0, dPitch = 0;
    if (keys['ArrowLeft']) dYaw -= lr;
    if (keys['ArrowRight']) dYaw += lr;
    if (keys['ArrowUp']) dPitch -= lr;
    if (keys['ArrowDown']) dPitch += lr;
    if (dYaw || dPitch) applyLook(dYaw, dPitch);

    camera.getWorldDirection(fwd);
    right.crossVectors(fwd, up).normalize();
    move.set(0, 0, 0);

    if (keys['KeyW']) move.add(fwd);
    if (keys['KeyS']) move.sub(fwd);
    if (keys['KeyD']) move.add(right);
    if (keys['KeyA']) move.sub(right);
    if (keys['KeyE'] || keys['Space']) move.add(up);
    if (keys['KeyQ']) move.sub(up);

    if (move.lengthSq() > 0) {
      move.normalize().multiplyScalar(speed * dt);
      camera.position.add(move);
    }
  } else if (mode === 'orbit' && !tween) {
    orbit.update();
  }

  cameraMoved = !_prevCamPos.equals(camera.position) || !_prevCamQuat.equals(camera.quaternion);
  _prevCamPos.copy(camera.position); _prevCamQuat.copy(camera.quaternion);

  for (let i = 0; i < frameCallbacks.length; i++) frameCallbacks[i]();
  if (renderHook) renderHook(dt); else renderer.render(scene, camera);
}
animate();

// ---------------------------------------------------------------------------
//  Resize
// ---------------------------------------------------------------------------
window.addEventListener('resize', () => {
  camera.aspect = window.innerWidth / window.innerHeight;
  camera.updateProjectionMatrix();
  renderer.setSize(window.innerWidth, window.innerHeight);
});

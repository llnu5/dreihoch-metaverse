// Dreihoch Metaverse – Handy-Bedienung im Viewer.
// "Fenster in den Raum": der Lagesensor steuert die Blickrichtung (gyro.js), dazu ein Lauf-Knopf.
// Wischen dreht den Raum weiter, "Recenter" stellt die Richtung vom Einschalten wieder her.
const v = window.viewer, G = window.DHGyro;

if (v && G && G.touchUI) {
  const T = v.THREE, cam = v.camera;
  const fwd = new T.Vector3();
  const WALK_SPEED = 1.4;                    // m/s, normales Gehen
  let baseHeading = 0, walking = false, wasTween = false, last = performance.now(), drag = null;

  // Richtung in der Grundriss-Ebene, gleiche Zaehlung wie gyro.js (gegen den Uhrzeigersinn)
  const heading = () => { cam.getWorldDirection(fwd); return Math.atan2(-fwd.z, fwd.x); };

  G.mountBar({
    onStart: () => { baseHeading = heading(); G.align(baseHeading); },       // Raum stabilisieren
    onRecenter: () => { G.align(baseHeading); },
    onWalk: (on) => { walking = on; },
  });

  // Wischen: solange das Handy den Blick steuert, dreht ein Fingerzug den Raum um die Hochachse
  const dom = v.domElement;
  dom.addEventListener('pointerdown', (e) => { if (e.pointerType !== 'mouse' || G.active) drag = { x: e.clientX }; });
  window.addEventListener('pointermove', (e) => {
    if (!drag || !G.active) return;
    const d = -(e.clientX - drag.x) * 0.004; drag.x = e.clientX;
    G.addYaw(d); baseHeading += d;
  });
  window.addEventListener('pointerup', () => { drag = null; });
  window.addEventListener('pointercancel', () => { drag = null; });

  v.addFrameCallback(() => {
    const now = performance.now(), dt = Math.min(0.1, (now - last) / 1000); last = now;
    if (!v.isWalkMode()) { wasTween = false; return; }
    const tw = v.isTweening ? v.isTweening() : false;
    if (G.active && !tw) {
      if (wasTween) { baseHeading = heading(); G.align(baseHeading); }      // nach einem Kameraflug dessen Richtung uebernehmen
      const g = G.get();
      if (g) cam.quaternion.set(g.q[0], g.q[1], g.q[2], g.q[3]);
    }
    wasTween = tw;
    if (walking && !tw) {                                                    // gehen: waagerecht in Blickrichtung
      cam.getWorldDirection(fwd); fwd.y = 0;
      if (fwd.lengthSq() > 1e-6) cam.position.addScaledVector(fwd.normalize(), WALK_SPEED * dt);
    }
  });
}

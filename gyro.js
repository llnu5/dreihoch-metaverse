/* Dreihoch Metaverse – "Fenster in den Raum" fuers Handy.
 *
 * Der Lagesensor des Handys steuert die Blickrichtung: dreht oder neigt man das Geraet, schaut man
 * wie durch ein Fenster in den Raum. Gemeinsam genutzt vom Viewer (mobile.js) und von stream.html.
 *
 *   DHGyro.touchUI     Geraet mit Touch-Bedienung (Leiste anzeigen)
 *   DHGyro.supported   Lagesensor grundsaetzlich vorhanden
 *   DHGyro.start()     -> 'ok' | 'denied' | 'nosensor'   (muss aus einem Tipp heraus aufgerufen werden: iOS fragt nach Erlaubnis)
 *   DHGyro.stop()
 *   DHGyro.align(h)    "Raum stabilisieren": die aktuelle Handy-Richtung entspricht ab jetzt der Blickrichtung h
 *   DHGyro.addYaw(d)   Raum um die Hochachse weiterdrehen (Wischen)
 *   DHGyro.get()       -> { q:[x,y,z,w], yaw, pitch } oder null
 *                         q    = Kamera-Quaternion wie in three.js (Y oben, Kamera schaut entlang -Z)
 *                         yaw  = Richtung in der Grundriss-Ebene, gegen den Uhrzeigersinn (wie Blender: atan2(y, x))
 *                         pitch= Neigung nach oben (+) / unten (-)
 *   DHGyro.mountBar({onStart, onStop, onRecenter, onWalk}) -> Bedienleiste unten in der Mitte
 *
 * Zum Testen am Rechner: ?gyro=1 an die Adresse haengen.
 */
(function () {
  'use strict';
  var forced = /[?&]gyro=1\b/.test(location.search);
  var coarse = !!(window.matchMedia && matchMedia('(pointer: coarse)').matches);
  var touchUI = coarse || forced;
  var supported = ('DeviceOrientationEvent' in window) && touchUI;

  var D = Math.PI / 180, H = Math.SQRT1_2;
  var active = false, raw = null, offset = 0, pendingAlign = null;

  function mul(a, b) {
    return [a[3] * b[0] + a[0] * b[3] + a[1] * b[2] - a[2] * b[1],
            a[3] * b[1] - a[0] * b[2] + a[1] * b[3] + a[2] * b[0],
            a[3] * b[2] + a[0] * b[1] - a[1] * b[0] + a[2] * b[3],
            a[3] * b[3] - a[0] * b[0] - a[1] * b[1] - a[2] * b[2]];
  }
  function rot(q, v) {
    var x = q[0], y = q[1], z = q[2], w = q[3];
    var ix = w * v[0] + y * v[2] - z * v[1], iy = w * v[1] + z * v[0] - x * v[2], iz = w * v[2] + x * v[1] - y * v[0], iw = -x * v[0] - y * v[1] - z * v[2];
    return [ix * w - iw * x - iy * z + iz * y, iy * w - iw * y - iz * x + ix * z, iz * w - iw * z - ix * y + iy * x];
  }
  // Sensorwinkel (Grad) -> Kamera-Quaternion (gleiche Rechnung wie die DeviceOrientationControls von three.js)
  function deviceQuat(alpha, beta, gamma, orient) {
    var x = beta * D / 2, y = alpha * D / 2, z = -gamma * D / 2;
    var c1 = Math.cos(x), c2 = Math.cos(y), c3 = Math.cos(z), s1 = Math.sin(x), s2 = Math.sin(y), s3 = Math.sin(z);
    var q = [s1 * c2 * c3 + c1 * s2 * s3, c1 * s2 * c3 - s1 * c2 * s3, c1 * c2 * s3 - s1 * s2 * c3, c1 * c2 * c3 + s1 * s2 * s3];   // Euler 'YXZ'
    q = mul(q, [-H, 0, 0, H]);                               // die Kamera schaut aus der Rueckseite des Geraets, nicht aus der Oberkante
    var o = -orient * D / 2;
    return mul(q, [0, 0, Math.sin(o), Math.cos(o)]);         // Hoch-/Querformat
  }
  function headingOf(q) { var f = rot(q, [0, 0, -1]); return Math.atan2(-f[2], f[0]); }

  function onOrient(e) {
    if (e.alpha == null || e.beta == null || e.gamma == null) return;
    var o = (screen.orientation && typeof screen.orientation.angle === 'number') ? screen.orientation.angle : (window.orientation || 0);
    var q = deviceQuat(e.alpha, e.beta, e.gamma, o);
    if (!raw) raw = q;
    else {                                                   // leicht glaetten (Sensorrauschen)
      var k = 0.45, s = (raw[0] * q[0] + raw[1] * q[1] + raw[2] * q[2] + raw[3] * q[3]) < 0 ? -1 : 1, n = 0, i;
      for (i = 0; i < 4; i++) { raw[i] += (s * q[i] - raw[i]) * k; n += raw[i] * raw[i]; }
      n = Math.sqrt(n) || 1; for (i = 0; i < 4; i++) raw[i] /= n;
    }
    if (pendingAlign != null) { offset = pendingAlign - headingOf(raw); pendingAlign = null; }
  }

  function start() {
    if (active) return Promise.resolve('ok');
    var ask = (window.DeviceOrientationEvent && typeof DeviceOrientationEvent.requestPermission === 'function')
      ? DeviceOrientationEvent.requestPermission().catch(function () { return 'denied'; }) : Promise.resolve('granted');
    return ask.then(function (r) {
      if (r !== 'granted') return 'denied';
      raw = null; active = true;
      window.addEventListener('deviceorientation', onOrient, true);
      return new Promise(function (res) {                    // kommt ueberhaupt ein Messwert?
        var t0 = Date.now();
        (function chk() {
          if (raw) return res('ok');
          if (Date.now() - t0 > 1500) { stop(); return res('nosensor'); }
          setTimeout(chk, 50);
        })();
      });
    });
  }
  function stop() { active = false; raw = null; pendingAlign = null; window.removeEventListener('deviceorientation', onOrient, true); }
  function align(h) { if (raw) offset = h - headingOf(raw); else pendingAlign = h; }
  function addYaw(d) { offset += d; }
  function get() {
    if (!active || !raw) return null;
    var q = mul([0, Math.sin(offset / 2), 0, Math.cos(offset / 2)], raw);
    var f = rot(q, [0, 0, -1]);
    return { q: q, yaw: Math.atan2(-f[2], f[0]), pitch: Math.asin(Math.max(-1, Math.min(1, f[1]))) };
  }

  // ------------------------------------------------------------------ Bedienleiste
  var CSS = '' +
    '#dh-mbar{position:fixed;left:50%;transform:translateX(-50%);bottom:calc(18px + env(safe-area-inset-bottom,0px));z-index:40;display:flex;align-items:center;gap:10px;' +
      'font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",Roboto,Helvetica,Arial,sans-serif;-webkit-user-select:none;user-select:none;-webkit-touch-callout:none;touch-action:none}' +
    '#dh-mbar button{border:1px solid rgba(255,255,255,.16);background:rgba(28,28,30,.74);-webkit-backdrop-filter:saturate(180%) blur(22px);backdrop-filter:saturate(180%) blur(22px);' +
      'color:#fff;border-radius:99px;height:46px;padding:0 16px;font:600 13.5px/1 inherit;display:flex;align-items:center;gap:8px;box-shadow:0 10px 30px rgba(0,0,0,.4);cursor:pointer;white-space:nowrap;-webkit-tap-highlight-color:transparent}' +
    '#dh-mbar button svg{width:20px;height:20px;flex:none}' +
    '#dh-mbar .dh-gyro.on{background:#0a84ff;border-color:#0a84ff;padding:0;width:46px;justify-content:center}' +
    '#dh-mbar .dh-gyro.on span{display:none}' +
    '#dh-mbar .dh-walk{width:58px;height:58px;padding:0;justify-content:center}' +
    '#dh-mbar .dh-walk svg{width:26px;height:26px}' +
    '#dh-mbar .dh-walk.down{background:#0a84ff;border-color:#0a84ff;transform:scale(.94)}' +
    '#dh-mbar [hidden]{display:none}' +
    '#dh-mmsg{position:fixed;left:50%;transform:translateX(-50%);bottom:calc(92px + env(safe-area-inset-bottom,0px));z-index:40;max-width:86vw;padding:9px 14px;border-radius:14px;' +
      'background:rgba(28,28,30,.86);color:#fff;font:500 12.5px/1.35 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;text-align:center;box-shadow:0 10px 30px rgba(0,0,0,.4)}';
  var ICON_PHONE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="7.5" y="3" width="9" height="18" rx="2.2"/><path d="M2.5 9.5c-1 1.6-1 3.4 0 5M21.5 9.5c1 1.6 1 3.4 0 5"/></svg>';
  var ICON_WALK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M5.5 11.5 12 5l6.5 6.5"/></svg>';

  var ICON_HOME = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 11l8-7 8 7"/><path d="M6.5 9.5V20h11V9.5"/></svg>';

  function mountBar(opts) {
    opts = opts || {};
    if (!touchUI || document.getElementById('dh-mbar')) return null;
    var st = document.createElement('style'); st.textContent = CSS; document.head.appendChild(st);
    document.body.classList.add('dh-touch');
    var bar = document.createElement('div'); bar.id = 'dh-mbar';
    bar.innerHTML = (supported ? '<button class="dh-gyro" type="button">' + ICON_PHONE + '<span>Look around</span></button>' +
                                 '<button class="dh-rec" type="button" hidden>Recenter</button>' : '') +
                    (opts.onHome ? '<button class="dh-home" type="button" aria-label="Back to the start view" style="padding:0;width:46px;justify-content:center">' + ICON_HOME + '</button>' : '') +
                    '<button class="dh-walk" type="button" aria-label="Hold to walk">' + ICON_WALK + '</button>';
    document.body.appendChild(bar);
    var msg = document.createElement('div'); msg.id = 'dh-mmsg'; msg.hidden = true; document.body.appendChild(msg);
    var msgT = 0;
    function say(t) { msg.textContent = t; msg.hidden = false; clearTimeout(msgT); msgT = setTimeout(function () { msg.hidden = true; }, 3800); }

    var bG = bar.querySelector('.dh-gyro'), bR = bar.querySelector('.dh-rec'), bW = bar.querySelector('.dh-walk');
    function ui() { if (!bG) return; bG.classList.toggle('on', active); bR.hidden = !active; bG.setAttribute('aria-label', active ? 'Stop looking around with the phone' : 'Move phone to look around'); }
    if (bG) {
      bG.addEventListener('click', function () {
        if (active) { stop(); ui(); if (opts.onStop) opts.onStop(); return; }
        start().then(function (r) {
          ui();
          if (r === 'ok') { if (opts.onStart) opts.onStart(); say('Hold the phone up like a window and turn around.'); }
          else say(r === 'denied' ? 'Motion access was not allowed. Allow "Motion & Orientation" for this site and try again.' : 'This device does not report its orientation.');
        });
      });
      bR.addEventListener('click', function () { if (opts.onRecenter) opts.onRecenter(); });
    }
    var bH = bar.querySelector('.dh-home');
    if (bH) bH.addEventListener('click', function () { opts.onHome(); });
    function walk(on) { bW.classList.toggle('down', on); if (opts.onWalk) opts.onWalk(on); }
    bW.addEventListener('pointerdown', function (e) { e.preventDefault(); try { bW.setPointerCapture(e.pointerId); } catch (x) {} walk(true); });
    ['pointerup', 'pointercancel', 'lostpointercapture'].forEach(function (n) { bW.addEventListener(n, function () { walk(false); }); });
    bW.addEventListener('contextmenu', function (e) { e.preventDefault(); });
    window.addEventListener('blur', function () { walk(false); });
    return { el: bar, say: say, refresh: ui };
  }

  window.DHGyro = {
    touchUI: touchUI, supported: supported,
    start: start, stop: stop, align: align, addYaw: addYaw, get: get, mountBar: mountBar,
    get active() { return active; },
  };
})();

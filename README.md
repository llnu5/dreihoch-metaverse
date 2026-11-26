# Prinzenstraße 85 – 3D Rundgang

Interaktiver 3D-Rundgang durch den Matterport-Scan, als statische Web-App (Three.js).
Texturen sind in `model.glb` (Draco-komprimiert) eingebettet.

## Bedienung
- **Fliegen (WASD):** Rechte Maustaste halten + Maus = umsehen · `W A S D` bewegen · `Q/E` hoch/runter · `Shift` schneller · Mausrad = Tempo.
- **Umkreisen:** Linke Maustaste drehen · rechte Maustaste verschieben · Mausrad zoomen.
- **Reset** oder Taste `R` setzt die Ansicht zurück.

## Dateien
- `index.html` – Oberfläche/UI
- `main.js` – Viewer-Logik (Three.js via CDN)
- `model.glb` – das 3D-Modell mit Texturen (~54 MB)

## Lokal testen
Muss über einen Webserver laufen (nicht per Doppelklick), z. B.:
```
python -m http.server 8777
```
Dann http://localhost:8777 öffnen.

## Hosting
Als statische Seite über GitHub Pages (Branch `main`, Ordner `/root`).

## Blender-Addon (Cycles-Bake)

`blender_addon/dreihoch_publisher/` – backt das Licht einer Blender-Szene mit Cycles und
veröffentlicht sie in dieselben Projekte wie das Rhino-Plugin.

**Installation:** Ordner `dreihoch_publisher` nach
`%APPDATA%\Blender Foundation\Blender\<Version>\scripts\addons\` kopieren, in Blender unter
*Edit › Preferences › Add-ons* „Dreihoch Metaverse Publisher" aktivieren.
Panel: **3D-Viewport › Sidebar (N) › Tab „Dreihoch"**.

**Benutzung:** Projekt wählen (neu oder bestehendes ersetzen) › Qualität › *Bake & Publish*.
Exportiert wird alles, was rendert (Kamera-Icon). Start-Ansicht = aktueller Viewport bzw.
aktive Kamera. Der Bake läuft in einem Hintergrund-Blender auf einer Kopie – die offene Szene
wird nicht verändert und Blender bleibt bedienbar.

**Prinzip:** Gebacken wird nur das *diffuse* Licht (Lightmap, bei kleinteiligen Meshes pro
Vertex). Spiegelungen bleiben Echtzeit (Reflection-Probe im Viewer), dadurch behalten Metalle
ihren Charakter. Prozedurale Materialien werden als Albedo/Roughness in den Atlas gebacken.

**Test ohne Upload:** `blender -b szene.blend --python bake_worker.py -- config.json`,
dann lokal `index.html?local=_local/model.glb`.

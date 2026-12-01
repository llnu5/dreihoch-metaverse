// ===========================================================================
//  Supabase-Zugangsdaten (selbst gehostet auf Hetzner / dreihoch-ops)
//  Diese Werte sind ÖFFENTLICH und durch Row-Level-Security geschützt –
//  sie dürfen im Quelltext stehen.
//  Backend: Supabase self-hosted (Docker) hinter Caddy, HTTPS via Let's Encrypt.
// ===========================================================================
window.SUPABASE_URL = 'https://static.63.89.13.49.clients.your-server.de';
window.SUPABASE_ANON_KEY = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoiYW5vbiIsImlzcyI6InN1cGFiYXNlIiwiaWF0IjoxNzkyNDA2NDM4LCJleHAiOjE5NTAwODY0Mzh9.Muyz13I6F-ZRs3Waez3lGAEqtBjM41QZhumgr5A-CSY';

// Current project from the URL (?p=…). NULL = default project.
window.PROJECT_ID = new URLSearchParams(location.search).get('p') || null;
// Base URL for public storage files
window.STORAGE_BASE = window.SUPABASE_URL + '/storage/v1/object/public/models/';
// Blender-Streaming (stream.html): WebSocket der Modal-App "dreihoch-stream" (cloud/stream_app.py)
window.STREAM_WS = 'wss://linus-36749--dreihoch-stream-live.eu-west.modal.run/ws';
// Stream ueber den Blender-Viewport (schneller, wie lokal). stream.html?...&vp=1 erzwingt ihn, &f12=1 den alten Weg.
window.STREAM_WS_VIEW = 'wss://linus-36749--dreihoch-stream-view.eu-west.modal.run/ws';
window.STREAM_VIEWPORT_DEFAULT = true;
// Kartenwahl im Stream: derselbe Stream mit genau einem Kartentyp, und die Verfuegbarkeits-Probe (siehe cloud/stream_app.py)
window.STREAM_WS_GPU = {
  pro: 'wss://linus-36749--dreihoch-stream-view-pro.eu-west.modal.run/ws',
  l40s: 'wss://linus-36749--dreihoch-stream-view-l40s.eu-west.modal.run/ws',
  a10: 'wss://linus-36749--dreihoch-stream-view-a10.eu-west.modal.run/ws',
};
window.STREAM_GPU_CHECK = 'https://linus-36749--dreihoch-stream-gpus.eu-west.modal.run/';

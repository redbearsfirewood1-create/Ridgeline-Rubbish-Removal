"""
pwa.py — makes the app installable on phones ("Add to Home Screen") and app-like:
manifest, icons, offline screen, and the small service worker that shows it.

Pages are NEVER cached — every screen always loads live data. The service worker
only steps in when there's no internet, to show a friendly offline page.

This file is identical in the Ridgeline and Red Bears Firewood apps.
"""
import json
from flask import Response, render_template, request

SW_VERSION = 'v1'

_SW_JS = """
const CACHE = 'app-shell-%s';
const OFFLINE = '/offline';
self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll([OFFLINE, '/static/icons/apple-touch-icon.png'])));
  self.skipWaiting();
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))));
  self.clients.claim();
});
// Only page loads are handled: try the network, and show the offline page if there's no connection.
self.addEventListener('fetch', e => {
  if (e.request.mode === 'navigate') {
    e.respondWith(fetch(e.request).catch(() => caches.match(OFFLINE)));
  }
});
""" % SW_VERSION


def install_pwa(app, name, short_name, theme='#111111', accent='#3d8b3d', background='#0d0d0d',
                start_for_path=None, allowed_starts=('/',)):
    """
    start_for_path(path) -> the screen the installed app should open on for someone who
    installed it from `path` (e.g. cleaners -> /checklist). Must return one of allowed_starts.
    """
    allowed = set(allowed_starts)

    def _start(path):
        s = start_for_path(path) if start_for_path else '/'
        return s if s in allowed else '/'

    @app.context_processor
    def _pwa_context():
        try:
            start = _start(request.path)
        except RuntimeError:
            start = '/'
        return {'pwa': {'name': name, 'short_name': short_name, 'theme': theme,
                        'accent': accent, 'start': start}}

    @app.route('/manifest.webmanifest')
    def pwa_manifest():
        start = request.args.get('start', '/')
        start = start if start in allowed else '/'
        data = {
            'name': name, 'short_name': short_name, 'id': start,
            'start_url': start, 'scope': '/', 'display': 'standalone',
            'background_color': background, 'theme_color': theme,
            'icons': [
                {'src': '/static/icons/icon-192.png', 'sizes': '192x192', 'type': 'image/png'},
                {'src': '/static/icons/icon-512.png', 'sizes': '512x512', 'type': 'image/png'},
                {'src': '/static/icons/maskable-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
            ],
        }
        return Response(json.dumps(data), mimetype='application/manifest+json',
                        headers={'Cache-Control': 'no-cache'})

    @app.route('/sw.js')
    def pwa_service_worker():
        return Response(_SW_JS, mimetype='application/javascript',
                        headers={'Cache-Control': 'no-cache', 'Service-Worker-Allowed': '/'})

    @app.route('/offline')
    def pwa_offline():
        return render_template('offline.html')

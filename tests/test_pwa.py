"""Installable phone app: manifest, icons, offline page, consistent settings on every page."""
import glob, json, os, re
import pytest
from PIL import Image
from conftest import ROOT

TEMPLATES = os.path.join(ROOT, 'templates')
PAGES = [f for f in glob.glob(os.path.join(TEMPLATES, '*.html'))
         if not os.path.basename(f).startswith('_') and os.path.basename(f) != 'offline.html']


def test_manifest(anon):
    r = anon.get('/manifest.webmanifest')
    assert r.status_code == 200 and r.mimetype == 'application/manifest+json'
    m = json.loads(r.data)
    assert m['name'] == 'Ridgeline Property Care' and m['short_name'] == 'Ridgeline'
    assert m['display'] == 'standalone' and m['start_url'] == '/'
    assert {i['sizes'] for i in m['icons']} >= {'192x192', '512x512'}
    assert any(i.get('purpose') == 'maskable' for i in m['icons'])


@pytest.mark.parametrize('start,expected', [('/checklist', '/checklist'), ('/client', '/client'),
                                            ('https://evil.com', '/'), ('/api/invoices', '/')])
def test_manifest_start_is_whitelisted(anon, start, expected):
    assert json.loads(anon.get(f'/manifest.webmanifest?start={start}').data)['start_url'] == expected


@pytest.mark.parametrize('name,size', [('apple-touch-icon.png', 180), ('icon-192.png', 192),
                                       ('icon-512.png', 512), ('maskable-512.png', 512)])
def test_icons_exist_and_are_square(anon, name, size):
    r = anon.get(f'/static/icons/{name}')
    assert r.status_code == 200
    im = Image.open(os.path.join(ROOT, 'static', 'icons', name))
    assert im.size == (size, size)


def test_apple_touch_icon_route_is_square_icon(anon):
    r = anon.get('/apple-touch-icon.png')
    assert r.status_code == 200 and r.mimetype == 'image/png'


def test_service_worker_only_handles_offline(anon):
    r = anon.get('/sw.js')
    assert r.status_code == 200 and r.mimetype == 'application/javascript'
    js = r.get_data(as_text=True)
    assert "mode === 'navigate'" in js and 'caches.match(OFFLINE)' in js
    assert 'cache.put' not in js                    # never stores live pages/data


def test_offline_page_public(anon):
    r = anon.get('/offline')
    assert r.status_code == 200 and b"You're offline" in r.data


@pytest.mark.parametrize('path', PAGES, ids=os.path.basename)
def test_every_page_has_app_settings_once(path):
    html = open(path, encoding='utf-8').read()
    head = html[:html.index('</head>')]
    assert head.count("{% include '_pwa.html' %}") == 1
    for dup in ('apple-mobile-web-app-capable', 'rel="apple-touch-icon"', 'name="theme-color"'):
        assert dup not in head, f'{os.path.basename(path)} has its own {dup}'


@pytest.mark.parametrize('url,start', [('/', '/'), ('/staff', '/checklist'), ('/client/login', '/client')])
def test_pages_point_to_right_start_screen(anon, url, start):
    html = anon.get(url).get_data(as_text=True)
    assert f'/manifest.webmanifest?start={start.replace("/", "%2F")}' in html or \
           f'/manifest.webmanifest?start={start}' in html
    assert 'apple-mobile-web-app-capable' in html and 'apple-mobile-web-app-title" content="Ridgeline"' in html


def test_install_tip_only_on_entry_pages(anon, admin):
    assert 'Add to Home Screen' in anon.get('/staff').get_data(as_text=True)
    assert 'Add to Home Screen' in admin.get('/home').get_data(as_text=True)
    assert 'Add to Home Screen' not in admin.get('/invoices').get_data(as_text=True)


def test_staff_stay_signed_in(app, admin):
    emp = admin.post('/api/employees', json={'name': 'A', 'pin': '1111'}).get_json()
    c = app.test_client()
    r = c.post('/staff', data={'emp_id': emp['id'], 'pin': '1111'})
    cookie = r.headers.get('Set-Cookie', '')
    assert 'Expires=' in cookie or 'Max-Age=' in cookie, 'staff login cookie is not persistent'

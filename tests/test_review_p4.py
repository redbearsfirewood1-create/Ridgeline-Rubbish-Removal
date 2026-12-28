"""Review phase 4: one shared look — brand stylesheet on every page, line icons, readable text, one menu."""
import glob
import os
import re
import pytest
from conftest import ROOT

T = os.path.join(ROOT, 'templates')
PAGES = [f for f in glob.glob(os.path.join(T, '*.html')) if not os.path.basename(f).startswith('_')]


def _read(p):
    return open(p, encoding='utf-8').read()


def test_brand_stylesheet_exists_and_sets_the_basics():
    css = _read(os.path.join(ROOT, 'static', 'brand.css'))
    for bit in ('--brand:', '--font:', 'system-ui', '.topbar, .top-bar, .header', ':focus-visible', '.ico'):
        assert bit in css


def test_brand_stylesheet_loads_on_every_page():
    assert '/static/brand.css' in _read(os.path.join(T, '_pwa.html'))
    for p in PAGES:
        if os.path.basename(p) == 'offline.html':
            continue
        assert "{% include '_pwa.html' %}" in _read(p), os.path.basename(p)


def test_brand_stylesheet_served(anon):
    r = anon.get('/static/brand.css')
    assert r.status_code == 200 and b'--brand' in r.data


@pytest.mark.parametrize('p', PAGES, ids=os.path.basename)
def test_no_dark_grey_text_or_tiny_fonts(p):
    if p.endswith('invoice_builder.html'):
        pytest.skip('printed invoice is on white paper')
    s = _read(p)
    assert not re.search(r'(^|[^-\w])color\s*:\s*#(444|555|666)\b', s, re.M), 'dark grey text on black'
    assert not re.search(r'font-size\s*:\s*(9|10)px', s), 'text smaller than 11px'


def test_home_tiles_use_line_icons():
    html = _read(os.path.join(T, 'home.html'))
    assert "{% from '_icons.html' import icon %}" in html and html.count('{{ icon("') >= 7
    assert not re.search(r'<div class="tile-icon">[^<{]+</div>', html), 'emoji tile icon left'


def test_home_renders_icons(admin):
    assert admin.get('/home').get_data(as_text=True).count('<svg class="ico"') >= 7


def test_headers_use_the_clear_logo_mark(anon, admin):
    assert anon.get('/static/logo-mark.png').status_code == 200
    for path in ('/home', '/invoices', '/sites', '/dashboard', '/roster'):
        assert '/static/logo-mark.png' in admin.get(path).get_data(as_text=True), path

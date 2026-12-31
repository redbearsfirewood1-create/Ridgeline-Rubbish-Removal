"""iPhone / Desktop sign-in choice and the live map.

Rules being protected:
  * The login page offers two sign-in buttons: iPhone (current layout) and Desktop (DFS-style).
  * The choice is remembered on the device (cookie) and only 'iphone' / 'desktop' are accepted.
  * iPhone view pages are exactly as before: no desktop class, no sidebar.
  * Desktop view adds the 'desk' class, and the sidebar only for the signed-in office.
  * /view/<mode> switches layout and only ever redirects back inside the app.
  * The live map lists every site on now, with a state and a map position when known.
"""
import json
import os
import app as appmod


def _login(app, view):
    c = app.test_client()
    r = c.post('/', data={'username': 'admin', 'password': 'test-pass', 'view': view})
    assert r.status_code == 302
    return c, r


def test_login_page_has_both_buttons(anon):
    html = anon.get('/').get_data(as_text=True)
    assert 'name="view" value="iphone"' in html and 'name="view" value="desktop"' in html


def test_desktop_login_sets_cookie_and_sidebar(app):
    c, r = _login(app, 'desktop')
    assert 'view=desktop' in r.headers.get('Set-Cookie', '')
    html = c.get('/home').get_data(as_text=True)
    assert "classList.add('desk')" in html and 'dk-side' in html


def test_iphone_login_keeps_current_layout(app):
    c, r = _login(app, 'iphone')
    assert 'view=iphone' in r.headers.get('Set-Cookie', '')
    html = c.get('/home').get_data(as_text=True)
    assert "classList.add('desk')" not in html and 'dk-side' not in html


def test_unknown_view_value_is_ignored(app):
    c, r = _login(app, '<script>')
    assert 'view=' not in r.headers.get('Set-Cookie', '')


def test_no_sidebar_for_staff_or_signed_out(app, employee):
    emp_client, _ = employee
    emp_client.set_cookie('view', 'desktop')
    assert 'dk-side' not in emp_client.get('/checklist').get_data(as_text=True)
    anon = app.test_client(); anon.set_cookie('view', 'desktop')
    html = anon.get('/').get_data(as_text=True)
    assert "classList.add('desk')" in html and 'dk-side' not in html


def test_switch_view_only_redirects_inside_the_app(admin):
    r = admin.get('/view/desktop?next=/sites')
    assert r.status_code == 302 and r.headers['Location'].endswith('/sites')
    assert 'view=desktop' in r.headers.get('Set-Cookie', '')
    for bad in ('https://evil.example', '//evil.example', '/\\evil.example'):
        r = admin.get('/view/iphone', query_string={'next': bad})
        assert r.headers['Location'].endswith('/home'), bad


def test_live_map_page_and_data(admin, make_site):
    s = make_site(name='Penrith Maccas')
    admin.put(f"/api/sites/{s['id']}", json={'start_time': '00:00', 'finish_time': '23:59',
                                             'address': '1 High St, Penrith NSW'})
    with open(appmod.GEOCACHE_FILE, 'w') as f:
        json.dump({'1 High St, Penrith NSW': {'lat': -33.75, 'lng': 150.69}}, f)
    assert admin.get('/live').status_code == 200
    d = admin.get('/api/live-map').get_json()
    site = next(x for x in d['sites'] if x['id'] == s['id'])
    assert (site['lat'], site['lng']) == (-33.75, 150.69)
    assert site['state'] in ('late', 'due', 'on_site', 'upcoming', 'done')
    assert set(d['counts']) == {'late', 'due', 'on_site', 'upcoming', 'done'}


def test_live_map_unknown_address_is_not_looked_up_in_tests(admin, make_site):
    s = make_site(name='Nowhere')
    admin.put(f"/api/sites/{s['id']}", json={'address': '99 Unknown Rd'})
    site = next(x for x in admin.get('/api/live-map').get_json()['sites'] if x['id'] == s['id'])
    assert site['lat'] is None


def test_live_map_needs_office_login(anon):
    assert anon.get('/api/live-map').status_code in (302, 401)
    assert anon.get('/live').status_code in (302, 401)


def test_site_state_rules():
    st = appmod._site_state
    assert st({'employees': [{'finish_time': 'x'}], 'checkin_count': 1}) == 'done'
    assert st({'employees': [{'status': 'green'}], 'checkin_count': 1}) == 'on_site'
    assert st({'employees': [{'status': 'red'}], 'checkin_count': 0}) == 'late'
    assert st({'employees': [{'status': 'yellow'}], 'checkin_count': 0}) == 'due'
    assert st({'employees': [{'status': 'pending'}], 'checkin_count': 0}) == 'upcoming'


def test_desktop_styles_are_scoped_to_desktop_view():
    css = open(os.path.join(os.path.dirname(appmod.__file__), 'static', 'brand.css'), encoding='utf-8').read()
    skin = css.split('DESKTOP VIEW', 1)[1].split('@media screen {', 1)[1].split('\n}', 1)[0]
    for line in skin.strip().splitlines():
        if '{' in line:                                # every rule's selector line
            assert line.strip().startswith('html.desk'), line

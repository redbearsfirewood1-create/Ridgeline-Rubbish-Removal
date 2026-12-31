"""Roster: weekly pattern + per-date changes, availability clashes and staff notices.

Rules being protected:
  * The weekly pattern is the default; a change on one date affects only that date.
  * A date change really changes what the cleaner's phone shows (today's sites, this week).
  * The office can take a site off a date, add it on an extra date, and put a date back to the pattern.
  * Cleaners added or taken off get an in-app notice ("check your roster"); email/text only when chosen.
  * Text messages fall back to "text from your phone" links when no SMS service is connected.
  * Assigning someone who hasn't marked that shift available is allowed but flagged.
  * Cleaners see only their own roster and notices, and can tick "Got it".
"""
from datetime import timedelta
import json
import app as appmod


def _d(n=0):
    return (appmod.sydney_now().date() + timedelta(days=n)).isoformat()


def _site(admin, make_site, name='Penrith Maccas', start='23:30', finish='06:00', crew=None, days=None):
    s = make_site(name=name)
    body = {'start_time': start, 'finish_time': finish}
    if crew is not None: body['assigned_employees'] = crew
    if days is not None: body['assigned_days'] = days
    assert admin.put(f"/api/sites/{s['id']}", json=body).status_code == 200
    return s


def _emp(admin, name, mobile='0400000001', email=''):
    return admin.post('/api/employees', json={'name': name, 'pin': '1111', 'mobile': mobile, 'email': email}).get_json()


def _cell(admin, sid, date):
    d = admin.get(f'/api/roster?from={date}&to={date}').get_json()
    return next((c for c in d['cells'].get(date, []) if c['sid'] == sid), None)


def test_pattern_is_the_default(admin, make_site, employee):
    _, emp = employee
    s = _site(admin, make_site, crew=[emp['id']])
    c = _cell(admin, s['id'], _d(0))
    assert c['crew'] == [emp['id']] and c['changed'] is False


def test_change_one_date_only(admin, make_site, employee):
    _, emp = employee
    other = _emp(admin, 'Mia Chen')
    s = _site(admin, make_site, crew=[emp['id']])
    r = admin.put(f"/api/roster/{s['id']}/{_d(1)}", json={'crew': [other['id']]})
    assert r.status_code == 200
    assert _cell(admin, s['id'], _d(1))['crew'] == [other['id']]
    assert _cell(admin, s['id'], _d(1))['changed'] is True
    assert _cell(admin, s['id'], _d(2))['crew'] == [emp['id']]          # next day still the pattern


def test_date_change_moves_the_site_between_phones(admin, make_site, employee):
    emp_client, emp = employee
    other = _emp(admin, 'Mia Chen')
    s = _site(admin, make_site, start='00:00', finish='23:59', crew=[emp['id']])
    assert any(x['id'] == s['id'] for x in emp_client.get('/api/sites/today').get_json())
    admin.put(f"/api/roster/{s['id']}/{_d(0)}", json={'crew': [other['id']]})
    assert not any(x['id'] == s['id'] for x in emp_client.get('/api/sites/today').get_json())
    admin.put(f"/api/roster/{s['id']}/{_d(0)}", json={'reset': True})
    assert any(x['id'] == s['id'] for x in emp_client.get('/api/sites/today').get_json())


def test_take_off_and_add_extra_date(admin, make_site, employee):
    emp_client, emp = employee
    s = _site(admin, make_site, start='00:00', finish='23:59', crew=[emp['id']], days=[])
    assert _cell(admin, s['id'], _d(0)) is None                                     # not on the pattern
    admin.put(f"/api/roster/{s['id']}/{_d(0)}", json={'crew': [emp['id']]})        # extra date
    assert any(x['id'] == s['id'] for x in emp_client.get('/api/sites/today').get_json())
    admin.put(f"/api/roster/{s['id']}/{_d(0)}", json={'off': True})                # taken off
    assert _cell(admin, s['id'], _d(0))['off'] is True
    assert not any(x['id'] == s['id'] for x in emp_client.get('/api/sites/today').get_json())


def test_week_view_on_phone_follows_changes(admin, make_site, employee):
    emp_client, emp = employee
    s = _site(admin, make_site, crew=[emp['id']])
    week = appmod._this_week_dates()
    day, date = 'mon', week['mon']
    admin.put(f"/api/roster/{s['id']}/{date}", json={'off': True})
    assert not any(x['id'] == s['id'] for x in emp_client.get('/api/sites/week').get_json()[day])


def test_added_and_removed_cleaners_get_notices(admin, make_site, employee):
    emp_client, emp = employee
    other = _emp(admin, 'Mia Chen')
    s = _site(admin, make_site, crew=[other['id']])
    r = admin.put(f"/api/roster/{s['id']}/{_d(1)}", json={'crew': [emp['id']]}).get_json()
    kinds = {(n['name'], n['kind']) for n in r['notified']}
    assert kinds == {('Test Cleaner', 'assigned'), ('Mia Chen', 'removed')}
    mine = emp_client.get('/api/my-roster').get_json()
    assert mine['unseen'] == 1 and 'rostered on Penrith Maccas' in mine['notices'][0]['text']
    assert '/my-roster' in mine['notices'][0]['text']                                 # tells them to check


def test_got_it_marks_seen_and_office_sees_the_tick(admin, make_site, employee):
    emp_client, emp = employee
    s = _site(admin, make_site)
    admin.put(f"/api/roster/{s['id']}/{_d(1)}", json={'crew': [emp['id']]})
    assert _cell(admin, s['id'], _d(1))['seen'][emp['id']] is False
    nid = emp_client.get('/api/my-roster').get_json()['notices'][0]['id']
    assert emp_client.post(f'/api/notices/{nid}/seen').status_code == 200
    assert emp_client.get('/api/my-roster').get_json()['unseen'] == 0
    assert _cell(admin, s['id'], _d(1))['seen'][emp['id']] is True


def test_cleaner_cannot_tick_someone_elses_notice(app, admin, make_site, employee):
    emp_client, emp = employee
    other = _emp(admin, 'Mia Chen')
    s = _site(admin, make_site)
    admin.put(f"/api/roster/{s['id']}/{_d(1)}", json={'crew': [other['id']]})
    nid = json.load(open(appmod.NOTICES_FILE))[0]['id']
    assert emp_client.post(f'/api/notices/{nid}/seen').status_code == 404
    assert emp_client.get('/api/my-roster').get_json()['notices'] == []


def test_no_change_means_no_notice(admin, make_site, employee):
    _, emp = employee
    s = _site(admin, make_site, crew=[emp['id']])
    r = admin.put(f"/api/roster/{s['id']}/{_d(1)}", json={'crew': [emp['id']]}).get_json()
    assert r['notified'] == []


def test_email_and_text_channels(admin, make_site):
    e1 = _emp(admin, 'Has Email', email='e1@example.com')
    e2 = _emp(admin, 'No Mobile', mobile='')
    s = _site(admin, make_site)
    r = admin.put(f"/api/roster/{s['id']}/{_d(1)}", json={'crew': [e1['id'], e2['id']],
                                                          'notify': {'email': True, 'sms': True}}).get_json()
    by = {n['name']: n for n in r['notified']}
    assert by['Has Email']['email'] in ('sent', 'email not set up')   # tests never send real email
    assert by['No Mobile']['email'] == 'no email on file'
    assert by['Has Email']['sms'] == 'text from your phone'           # no SMS service connected
    assert by['No Mobile']['sms'] == 'no mobile on file'
    assert [l['name'] for l in r['sms_links']] == ['Has Email'] and 'rostered on' in r['sms_links'][0]['text']


def test_in_app_only_by_default(admin, make_site):
    e1 = _emp(admin, 'Quiet One', email='q@example.com')
    s = _site(admin, make_site)
    r = admin.put(f"/api/roster/{s['id']}/{_d(1)}", json={'crew': [e1['id']]}).get_json()
    assert r['notified'][0]['email'] == '' and r['notified'][0]['sms'] == '' and r['sms_links'] == []


def test_availability_clash_is_flagged_not_blocked(admin, make_site, employee):
    emp_client, emp = employee
    s = _site(admin, make_site)                                        # 23:30 start = night shift
    emp_client.put('/api/availability', json={'days': {_d(1): ['morning']}})
    r = admin.put(f"/api/roster/{s['id']}/{_d(1)}", json={'crew': [emp['id']]})
    assert r.status_code == 200 and r.get_json()['clash'] == ['Test Cleaner']
    assert _cell(admin, s['id'], _d(1))['clash'] == [emp['id']]
    shift = next(x for x in emp_client.get('/api/my-roster').get_json()['shifts'] if x['date'] == _d(1))
    assert shift['clash'] is True and shift['band'] == 'night'
    emp_client.put('/api/availability', json={'days': {_d(1): ['night']}})
    assert _cell(admin, s['id'], _d(1))['clash'] == []


def test_site_band_from_start_time():
    b = appmod._site_band
    assert b({'start_time': '06:00'}) == 'morning' and b({'start_time': '13:00'}) == 'day'
    assert b({'start_time': '23:30'}) == 'night' and b({'start_time': '02:00'}) == 'night' and b({}) is None


def test_pattern_crew_change_sends_in_app_notice(admin, make_site, employee):
    emp_client, emp = employee
    s = make_site(name='Office Block')
    admin.put(f"/api/sites/{s['id']}", json={'assigned_employees': [emp['id']]})
    n = emp_client.get('/api/my-roster').get_json()['notices']
    assert n and n[0]['kind'] == 'pattern' and 'regular crew for Office Block' in n[0]['text']


def test_bad_requests(admin, make_site, employee):
    s = _site(admin, make_site)
    assert admin.put(f"/api/roster/nope/{_d(1)}", json={'crew': []}).status_code == 404
    assert admin.put(f"/api/roster/{s['id']}/31-12-2026", json={'crew': []}).status_code == 400
    assert admin.put(f"/api/roster/{s['id']}/{_d(1)}", json={'crew': ['ghost']}).status_code == 400
    assert admin.put(f"/api/roster/{s['id']}/{_d(1)}", json={'crew': 'x'}).status_code == 400


def test_office_only(anon, employee, make_site, admin):
    emp_client, _ = employee
    s = _site(admin, make_site)
    for c in (anon, emp_client):
        assert c.get('/api/roster').status_code in (302, 401)
        assert c.put(f"/api/roster/{s['id']}/{_d(1)}", json={'crew': []}).status_code in (302, 401)
    assert anon.get('/api/my-roster').status_code == 401


def test_my_roster_page_and_tabs(employee):
    emp_client, emp = employee
    html = emp_client.get('/my-roster').get_data(as_text=True)
    assert 'My roster' in html and emp['name'] in html
    assert 'href="/my-roster"' in emp_client.get('/checklist').get_data(as_text=True)
    assert 'href="/my-roster"' in emp_client.get('/availability').get_data(as_text=True)


def test_my_roster_lists_own_and_open_shifts(admin, make_site, employee):
    emp_client, emp = employee
    other = _emp(admin, 'Mia Chen')
    mine = _site(admin, make_site, name='Mine', crew=[emp['id']])
    _site(admin, make_site, name='Theirs', crew=[other['id']])
    _site(admin, make_site, name='Anyone', crew=[])
    names = {x['site'] for x in emp_client.get('/api/my-roster').get_json()['shifts']}
    assert 'Mine' in names and 'Anyone' in names and 'Theirs' not in names


def test_employee_email_saved(admin):
    e = _emp(admin, 'Sam', email=' sam@example.com ')
    assert e['email'] == 'sam@example.com'
    admin.put(f"/api/employees/{e['id']}", json={'email': 'new@example.com'})
    saved = next(x for x in json.load(open(appmod.EMPLOYEES_FILE)) if x['id'] == e['id'])
    assert saved['email'] == 'new@example.com'

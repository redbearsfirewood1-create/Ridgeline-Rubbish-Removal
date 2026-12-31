"""Availability roster: each cleaner marks Morning / Day / Night per date.

Rules being protected:
  * A cleaner (PIN sign-in) sees and edits ONLY their own availability, from today onwards.
  * The office can view and edit anyone's, including past days, and sees the whole-team grid.
  * Several slots per day are allowed; an empty list means not available (and is removed).
  * Only 'morning', 'day', 'night' are accepted; bad dates/slots are rejected, nothing half-saved.
  * Staff get an Availability tab next to My sites; the office gets a tile and sidebar link.
"""
from datetime import timedelta
import json
import app as appmod


def _today():
    return appmod.sydney_now().date()


def _d(n):
    return (_today() + timedelta(days=n)).isoformat()


def test_staff_sets_and_reads_own_availability(employee):
    c, emp = employee
    r = c.put('/api/availability', json={'days': {_d(1): ['night', 'morning'], _d(2): ['day']}})
    assert r.status_code == 200 and r.get_json()['saved'] == 2
    days = c.get('/api/availability').get_json()['days']
    assert days[_d(1)] == ['morning', 'night']          # stored in a fixed order
    assert days[_d(2)] == ['day']


def test_empty_list_clears_a_day(employee):
    c, _ = employee
    c.put('/api/availability', json={'days': {_d(3): ['day']}})
    c.put('/api/availability', json={'days': {_d(3): []}})
    assert _d(3) not in c.get('/api/availability').get_json()['days']


def test_staff_cannot_touch_someone_else(admin, employee):
    c, emp = employee
    other = admin.post('/api/employees', json={'name': 'Other Cleaner', 'pin': '9999'}).get_json()
    r = c.put('/api/availability', json={'emp': other['id'], 'days': {_d(1): ['night']}})
    assert r.status_code == 200                          # 'emp' is ignored for staff...
    saved = json.load(open(appmod.AVAILABILITY_FILE))
    assert other['id'] not in saved and saved[emp['id']][_d(1)] == ['night']   # ...it saved to themselves
    assert c.get(f"/api/availability?emp={other['id']}").get_json()['emp'] == emp['id']
    assert c.get('/api/availability/team').status_code in (302, 401)


def test_staff_cannot_change_the_past_but_office_can(admin, employee):
    c, emp = employee
    assert c.put('/api/availability', json={'days': {_d(-1): ['day']}}).status_code == 403
    r = admin.put('/api/availability', json={'emp': emp['id'], 'days': {_d(-1): ['day']}})
    assert r.status_code == 200


def test_bad_input_rejected_and_nothing_saved(employee):
    c, _ = employee
    for body in ({'days': {_d(1): ['evening']}}, {'days': {'31/12/2026': ['day']}}, {'days': {_d(1): 'day'}},
                 {'days': {}}, {'days': {_d(1): [1]}}, {'days': {_d(500): ['day']}}):
        assert c.put('/api/availability', json=body).status_code in (400, 403), body
    # a batch with one bad entry saves nothing
    assert c.put('/api/availability', json={'days': {_d(1): ['day'], _d(2): ['nope']}}).status_code == 400
    assert c.get('/api/availability').get_json()['days'] == {}


def test_too_many_days_in_one_go(employee):
    c, _ = employee
    days = {_d(i): ['day'] for i in range(121)}
    assert c.put('/api/availability', json={'days': days}).status_code == 400


def test_office_edits_anyone_and_sees_team_grid(admin, employee):
    _, emp = employee
    assert admin.put('/api/availability', json={'emp': emp['id'], 'days': {_d(0): ['night']}}).status_code == 200
    t = admin.get('/api/availability/team').get_json()
    me = next(e for e in t['employees'] if e['id'] == emp['id'])
    assert me['days'][_d(0)] == ['night']
    assert t['from'] == _d(0) and t['to'] == _d(13)
    assert set(t['bands']) == {'morning', 'day', 'night'}


def test_office_needs_to_pick_a_cleaner(admin):
    assert admin.put('/api/availability', json={'days': {_d(1): ['day']}}).status_code == 400
    assert admin.put('/api/availability', json={'emp': 'nobody', 'days': {_d(1): ['day']}}).status_code == 400


def test_signed_out_gets_nothing(anon):
    assert anon.get('/api/availability').status_code == 401
    assert anon.put('/api/availability', json={'days': {_d(1): ['day']}}).status_code == 401
    assert anon.get('/availability').status_code == 302


def test_pages(admin, employee):
    c, emp = employee
    html = c.get('/availability').get_data(as_text=True)
    assert 'Availability' in html and 'data-s="morning"' in html and 'data-s="night"' in html
    assert 'href="/availability"' in c.get('/checklist').get_data(as_text=True)      # staff tab
    assert 'Team availability' in admin.get('/availability').get_data(as_text=True)
    assert emp['name'] in admin.get(f"/availability?emp={emp['id']}").get_data(as_text=True)
    assert 'href="/availability"' in admin.get('/home').get_data(as_text=True)        # office tile


def test_range_reads_only_requested_dates(employee):
    c, _ = employee
    c.put('/api/availability', json={'days': {_d(1): ['day'], _d(30): ['night']}})
    d = c.get(f'/api/availability?from={_d(0)}&to={_d(7)}').get_json()['days']
    assert _d(1) in d and _d(30) not in d

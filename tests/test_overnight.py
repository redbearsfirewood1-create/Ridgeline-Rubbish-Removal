"""
Overnight shifts, e.g. a McDonald's clean from 11:30 pm Monday to 6:00 am Tuesday.

Rules being protected:
  * A site has a start AND finish time; finish earlier than start = overnight.
  * An overnight shift belongs to the night it STARTS (tick "Mon" = Monday night).
  * After midnight the crew still sees last night's store (until finish + 4 h, never past midday),
    and everything they record (arrival, checklist) is dated to the shift night.
  * The same store is never shown twice.
  * The live monitor judges lateness against the shift's real start (yesterday 11:30 pm).
"""
import os
from datetime import datetime
import pytest
import app as appmod
from conftest import ROOT

MON = '2026-12-28'   # a Monday
TUE = '2026-12-29'


@pytest.fixture
def clock(monkeypatch):
    state = {}
    def set_time(iso):
        state['now'] = datetime.fromisoformat(iso).replace(tzinfo=appmod.SYDNEY_TZ)
    set_time(f'{MON}T12:00')
    monkeypatch.setattr(appmod, 'sydney_now', lambda: state['now'])
    return set_time


@pytest.fixture
def maccas(admin, make_site):
    """Overnight store, Monday nights only."""
    s = make_site(name='Penrith Maccas')
    assert admin.put(f"/api/sites/{s['id']}", json={
        'start_time': '23:30', 'finish_time': '06:00', 'assigned_days': ['mon'],
        'address': '1 High St, Penrith NSW'}).status_code == 200
    return s


def _today(client):
    r = client.get('/api/sites/today')
    assert r.status_code == 200
    return r.get_json()


def _site(admin, sid):
    return next(s for s in admin.get('/api/sites').get_json() if s['id'] == sid)


# ── Setting times ─────────────────────────────────────────────────────────────
def test_finish_time_saved_and_overnight_detected(admin, maccas):
    s = _site(admin, maccas['id'])
    assert (s['start_time'], s['finish_time'], s['overnight']) == ('23:30', '06:00', True)


def test_day_shift_is_not_overnight(admin, make_site):
    s = make_site(name='Office')
    admin.put(f"/api/sites/{s['id']}", json={'start_time': '09:00', 'finish_time': '17:00'})
    assert _site(admin, s['id'])['overnight'] is False


@pytest.mark.parametrize('raw,saved', [('7:05', '07:05'), ('25:00', ''), ('rubbish', ''), ('', '')])
def test_times_are_cleaned(admin, make_site, raw, saved):
    s = make_site(name='X')
    admin.put(f"/api/sites/{s['id']}", json={'start_time': raw})
    assert _site(admin, s['id'])['start_time'] == saved


def test_times_can_be_set_when_creating(admin, make_site):
    s = make_site(name='New Store', start_time='23:00', finish_time='05:30')
    assert _site(admin, s['id'])['overnight'] is True


# ── What the crew sees ────────────────────────────────────────────────────────
@pytest.mark.parametrize('now,visible', [
    (f'{MON}T20:00', True),    # Monday evening — tonight's shift
    (f'{MON}T23:45', True),    # shift underway
    (f'{TUE}T01:30', True),    # after midnight — still Monday's shift
    (f'{TUE}T05:59', True),
    (f'{TUE}T09:59', True),    # within 4 h of finish
    (f'{TUE}T10:01', False),   # done — Tuesday isn't a Maccas night
    (f'{TUE}T23:00', False),   # Tuesday night isn't ticked
])
def test_overnight_store_visible_at(clock, employee, maccas, now, visible):
    clock(now)
    c, _ = employee
    ids = [s['id'] for s in _today(c)]
    assert (maccas['id'] in ids) is visible


def test_after_midnight_the_store_keeps_its_monday_date(clock, employee, maccas):
    clock(f'{TUE}T01:30')
    s = next(x for x in _today(employee[0]) if x['id'] == maccas['id'])
    assert s['shift_date'] == MON and s['shift_day'] == 'mon'
    assert s['carried_over'] is True and s['overnight'] is True
    assert (s['start_time'], s['finish_time']) == ('23:30', '06:00')


def test_early_monday_shows_tonights_shift_not_sunday(clock, employee, maccas):
    clock(f'{MON}T01:00')                      # Sunday night isn't ticked, so nothing carried over
    s = next(x for x in _today(employee[0]) if x['id'] == maccas['id'])
    assert s['shift_date'] == MON and s['carried_over'] is False


def test_every_night_store_never_shows_twice(clock, admin, employee, maccas):
    admin.put(f"/api/sites/{maccas['id']}", json={'assigned_days': list(appmod._DAY_NAMES)})
    clock(f'{TUE}T01:30')
    rows = [s for s in _today(employee[0]) if s['id'] == maccas['id']]
    assert len(rows) == 1 and rows[0]['shift_date'] == MON
    clock(f'{TUE}T10:30')                      # last night done → tonight's shift appears
    rows = [s for s in _today(employee[0]) if s['id'] == maccas['id']]
    assert len(rows) == 1 and rows[0]['shift_date'] == TUE and rows[0]['carried_over'] is False


def test_day_sites_do_not_carry_over(clock, admin, employee, make_site):
    s = make_site(name='Office')
    admin.put(f"/api/sites/{s['id']}", json={'start_time': '09:00', 'finish_time': '17:00', 'assigned_days': ['mon']})
    clock(f'{TUE}T01:00')
    assert s['id'] not in [x['id'] for x in _today(employee[0])]


def test_week_view_shows_finish_and_overnight(employee, maccas):
    mon = employee[0].get('/api/sites/week').get_json()['mon']
    s = next(x for x in mon if x['id'] == maccas['id'])
    assert s['finish_time'] == '06:00' and s['overnight'] is True


# ── Recording the clean ───────────────────────────────────────────────────────
def _arrive(c, sid, shift_date):
    r = c.post('/api/arrivals', data={'site_id': sid, 'shift_date': shift_date})
    assert r.status_code == 201
    return r.get_json()['id']


def _submit(c, sid, date, arrival_id=''):
    r = c.post('/api/checklist', json={'site_id': sid, 'site_name': 'Penrith Maccas', 'date': date, 'day': 'mon',
                                       'daily_items': {'Dining': {'Mop': True}}, 'arrival_id': arrival_id})
    assert r.status_code == 201
    return r.get_json()['id']


def test_full_overnight_shift_is_filed_on_monday(clock, admin, employee, maccas):
    c, emp = employee
    clock(f'{MON}T23:40'); aid = _arrive(c, maccas['id'], MON)
    clock(f'{TUE}T05:45'); _submit(c, maccas['id'], MON, aid)

    cl = admin.get('/api/checklist').get_json()[0]
    assert cl['date'] == MON and cl['submitted_at'].startswith(TUE)

    # Live monitor at 5:45 am Tuesday: Maccas still there, crew green and finished
    live = admin.get('/api/live-status').get_json()
    site = next(s for s in live['sites'] if s['id'] == maccas['id'])
    me = next(e for e in site['employees'] if e['id'] == emp['id'])
    assert me['status'] == 'green' and me['finish_time'].startswith(TUE) and me['done_tasks'] == 1

    # Attendance files the whole shift under Monday
    att = admin.get('/api/attendance?month=2026-12').get_json()['data']
    assert MON in att and TUE not in att


def test_arrival_after_midnight_still_counts_for_monday(clock, admin, employee, maccas):
    c, emp = employee
    clock(f'{TUE}T00:20'); _arrive(c, maccas['id'], MON)      # running late
    live = admin.get('/api/live-status').get_json()
    me = next(e for s in live['sites'] if s['id'] == maccas['id'] for e in s['employees'] if e['id'] == emp['id'])
    assert me['status'] == 'green'


@pytest.mark.parametrize('now,status', [
    (f'{MON}T20:00', 'pending'),   # before start
    (f'{MON}T23:50', 'yellow'),    # 20 min late
    (f'{TUE}T00:45', 'red'),       # 75 min late — across midnight
])
def test_lateness_measured_from_shift_start(clock, admin, employee, maccas, now, status):
    clock(now)
    live = admin.get('/api/live-status').get_json()
    emp = employee[1]
    me = next(e for s in live['sites'] if s['id'] == maccas['id'] for e in s['employees'] if e['id'] == emp['id'])
    assert me['status'] == status


def test_cannot_backdate_a_clean(clock, admin, employee, maccas):
    clock(f'{TUE}T05:00')
    _submit(employee[0], maccas['id'], '2026-01-01')
    assert admin.get('/api/checklist').get_json()[0]['date'] == TUE


def test_overnight_clean_counts_in_the_week_it_started(clock, admin, employee, maccas):
    admin.put(f"/api/sites/{maccas['id']}", json={'assigned_days': ['sun'], 'pricing': {
        'dining_weekly': 700, 'kitchen_weekly': 0, 'dining_cleaner_rate': 50, 'kitchen_cleaner_rate': 0, 'days_per_week': 1}})
    clock('2027-01-04T05:30')                          # Monday morning, finishing Sunday night's shift
    _submit(employee[0], maccas['id'], '2027-01-03')
    rev = admin.get('/api/revenue-summary').get_json()
    assert rev['week_actual_revenue'] == 0            # belongs to last week (Sunday night)


# ── Screens ──────────────────────────────────────────────────────────────────
def test_site_editor_has_finish_time():
    html = open(os.path.join(ROOT, 'templates', 'employees.html'), encoding='utf-8').read()
    assert 'siteFinish-' in html and 'finish_time:' in html and 'Overnight shift' in html


def test_staff_screen_files_clean_on_shift_date():
    js = open(os.path.join(ROOT, 'templates', 'checklist.html'), encoding='utf-8').read()
    assert 'date:               shiftDate()' in js
    assert "fd.append('shift_date', shiftDate())" in js
    assert '`rl_cl_${shiftDate()}' in js           # half-done checklist survives midnight
    assert 'date:               TODAY' not in js

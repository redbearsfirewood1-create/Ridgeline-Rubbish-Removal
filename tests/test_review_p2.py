"""Review phase 2 (Ridgeline): Sites page, Today strip, invoice overview, clean timing, weekly roster."""
import os
from datetime import datetime, timedelta
import pytest
import app as appmod
from conftest import ROOT


def _tpl(name):
    return open(os.path.join(ROOT, 'templates', name), encoding='utf-8').read()


@pytest.fixture
def clock(monkeypatch):
    state = {'now': datetime(2026, 12, 28, 23, 50, tzinfo=appmod.SYDNEY_TZ)}   # Monday night
    monkeypatch.setattr(appmod, 'sydney_now', lambda: state['now'])
    return state


# ── M1: Sites page ───────────────────────────────────────────────────────────
@pytest.mark.parametrize('path,title', [('/sites', 'Sites'), ('/employees', 'Staff')])
def test_sites_and_staff_pages(admin, path, title):
    html = admin.get(path).get_data(as_text=True)
    assert f'<div class="topbar-name">{title}</div>' in html and '← Home' in html


def test_sites_page_opens_on_sites_with_compact_rows(admin):
    html = admin.get('/sites').get_data(as_text=True)
    assert "showTab('sites');" in html
    assert 'siteSummaryHtml' in html and 'toggleSiteEdit' in html and 'id="addSiteBox" style="display:none' in html


def test_sites_need_login(anon):
    assert anon.get('/sites').status_code == 302


# ── M2: Today strip ──────────────────────────────────────────────────────────
@pytest.fixture
def night_store(admin, make_site):
    s = make_site(name='Maccas')
    admin.put(f"/api/sites/{s['id']}", json={'start_time': '23:30', 'finish_time': '06:00', 'assigned_days': ['mon']})
    for other in admin.get('/api/sites').get_json():          # built-in example stores off, so counts are exact
        if other['id'] != s['id']:
            admin.put(f"/api/sites/{other['id']}", json={'enabled': False})
    return s


def test_today_summary_counts_tonight(clock, admin, employee, night_store):
    t = admin.get('/api/today-summary').get_json()
    assert t['stores_now'] == 1 and t['stores_started'] == 1
    assert t['checked_in'] == 0 and t['not_checked_in'] == 1 and t['cleans_done'] == 0
    c, _ = employee
    aid = c.post('/api/arrivals', data={'site_id': night_store['id'], 'shift_date': '2026-12-28'}).get_json()['id']
    clock['now'] += timedelta(minutes=40)
    c.post('/api/checklist', json={'site_id': night_store['id'], 'date': '2026-12-28', 'arrival_id': aid, 'daily_items': {}})
    t = admin.get('/api/today-summary').get_json()
    assert (t['checked_in'], t['not_checked_in'], t['cleans_done']) == (1, 0, 1)


def test_today_summary_overdue(clock, admin):
    admin.post('/api/invoices', json={'id': 'o1', 'status': 'sent', 'emailed_at': '2026-12-01', 'due_date': '2026-12-10',
                                      'line_items': [{'total': 100}], 'gst_rate': 10})
    t = admin.get('/api/today-summary').get_json()
    assert t['overdue_count'] == 1 and t['overdue_amount'] == 110.0


def test_home_is_built_around_tonight(admin):
    html = admin.get('/home').get_data(as_text=True)
    assert 'id="today"' in html and '/api/today-summary' in html
    for tile in ('href="/sites"', 'href="/roster"', 'href="/monitor"', 'Rubbish Removal'):
        assert tile in html
    assert html.index('href="/sites"') < html.index('href="/quote"')        # cleaning first, removal grouped after
    assert 'Total Quotes' not in html and 'empKpiGrid' not in html


# ── M3: invoice overview ─────────────────────────────────────────────────────
def test_invoice_overview_states_totals_and_order(clock, admin):
    def inv(i, num, **kw):
        admin.post('/api/invoices', json={'id': i, 'invoice_number': num, 'line_items': [{'total': 100}], **kw})
    inv('a', 'RRR-INV-0110', status='paid', paid_at='2026-12-05')
    inv('b', 'RRR-INV-0112', status='sent', emailed_at='2026-12-01', due_date='2026-12-20')   # overdue
    inv('c', 'RRR-INV-0111', status='sent', emailed_at='2026-12-27', due_date='2027-01-05')   # unpaid
    inv('d', 'RPC-INV-0116', status='draft')
    d = admin.get('/api/invoices/overview').get_json()
    assert [r['number'] for r in d['invoices']] == ['RPC-INV-0116', 'RRR-INV-0112', 'RRR-INV-0111', 'RRR-INV-0110']
    assert {r['number']: r['state'] for r in d['invoices']} == {
        'RPC-INV-0116': 'draft', 'RRR-INV-0112': 'overdue', 'RRR-INV-0111': 'unpaid', 'RRR-INV-0110': 'paid'}
    t = d['totals']
    assert (t['outstanding'], t['overdue'], t['paid_month']) == (200.0, 100.0, 100.0)


def test_mark_paid_and_undo(clock, admin):
    admin.post('/api/invoices', json={'id': 'x', 'invoice_number': 'RPC-INV-0120', 'status': 'sent',
                                      'emailed_at': '2026-12-20', 'line_items': [{'total': 50}]})
    assert admin.post('/api/invoices/x/mark-paid', json={}).status_code == 200
    assert appmod._load_invoices()['x']['status'] == 'paid'
    assert admin.post('/api/invoices/x/mark-unpaid').status_code == 200
    inv = appmod._load_invoices()['x']
    assert inv['status'] == 'sent' and 'paid_at' not in inv
    assert admin.post('/api/invoices/nope/mark-paid', json={}).status_code == 404


def test_invoice_page_has_strip_filters_and_menu():
    html = _tpl('invoices.html')
    for bit in ('/api/invoices/overview', 'Outstanding', 'Overdue', 'Paid this month', 'data-f="overdue"', 'Actions ▾', '← Home'):
        assert bit in html


# ── M4: clean timing ─────────────────────────────────────────────────────────
@pytest.mark.parametrize('mins,short', [(4, True), (14, True), (15, False), (52, False)])
def test_clean_duration_and_short_flag(clock, admin, employee, night_store, mins, short):
    c, _ = employee
    aid = c.post('/api/arrivals', data={'site_id': night_store['id'], 'shift_date': '2026-12-28'}).get_json()['id']
    clock['now'] += timedelta(minutes=mins)
    t = c.get(f'/api/checklist/timing?arrival_id={aid}').get_json()
    assert t['minutes'] == mins and t['short'] is short
    c.post('/api/checklist', json={'site_id': night_store['id'], 'date': '2026-12-28', 'arrival_id': aid, 'daily_items': {}})
    cl = admin.get('/api/checklist').get_json()[0]
    assert cl['duration_mins'] == mins and cl['short_clean'] is short


def test_short_flag_not_shown_to_clients(clock, admin, employee, night_store, app):
    admin.post('/api/clients', json={'name': 'C', 'username': 'cc', 'password': 'pw', 'sites': [night_store['id']]})
    c, _ = employee
    aid = c.post('/api/arrivals', data={'site_id': night_store['id'], 'shift_date': '2026-12-28'}).get_json()['id']
    c.post('/api/checklist', json={'site_id': night_store['id'], 'date': '2026-12-28', 'arrival_id': aid, 'daily_items': {}})
    cl = app.test_client()
    cl.post('/client/login', data={'username': 'cc', 'password': 'pw'})
    rows = cl.get('/api/client/checklists').get_json()
    assert rows and 'short_clean' not in rows[0] and 'duration_mins' not in rows[0]


def test_staff_app_asks_before_short_submit_and_office_sees_flag():
    assert '/api/checklist/timing' in _tpl('checklist.html')
    assert 'Short clean' in _tpl('checklists.html')


# ── M5: roster ───────────────────────────────────────────────────────────────
def test_roster_page(admin, anon):
    assert anon.get('/roster').status_code == 302
    html = admin.get('/roster').get_data(as_text=True)
    assert 'Roster' in html and '/api/roster' in html and 'Month' in html and 'Week' in html


def test_last_nights_morning_records_do_not_count_for_tonight(clock, admin, employee, night_store):
    """Old records dated by calendar day (a 7 am finish) must not make tonight's shift look done."""
    c, _ = employee
    appmod.save_json(appmod.ARRIVALS_FILE, [{'id': 'old', 'employee_id': 'x', 'site_id': night_store['id'],
                                             'arrived_at': '2026-12-28T06:40:00+11:00'}])            # no shift_date
    appmod.save_json(appmod.CHECKLISTS_FILE, [{'id': 'oldc', 'employee_id': 'x', 'site_id': night_store['id'],
                                               'date': '2026-12-28', 'submitted_at': '2026-12-28T07:10:00+11:00'}])
    clock['now'] = datetime(2026, 12, 28, 20, 0, tzinfo=appmod.SYDNEY_TZ)       # Monday 8 pm, shift starts 11:30 pm
    t = admin.get('/api/today-summary').get_json()
    assert (t['stores_now'], t['stores_started'], t['checked_in'], t['cleans_done']) == (1, 0, 0, 0)
    assert t['next_start'] == '23:30'
    live = admin.get('/api/live-status').get_json()
    site = next(s for s in live['sites'] if s['id'] == night_store['id'])
    assert site['checkin_count'] == 0

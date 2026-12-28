"""Review phase 1 (quick wins): one staff sign-in, honest weekly count, RPC invoice numbers,
one place to add clients, no empty removal sections."""
import os
import app as appmod
from conftest import ROOT


def _tpl(name):
    return open(os.path.join(ROOT, 'templates', name), encoding='utf-8').read()


# ── Q1: one staff sign-in screen ─────────────────────────────────────────────
def test_checklist_without_cleaner_goes_to_staff_sign_in(anon, admin):
    for c in (anon, admin):                     # admin starting a checklist picks the cleaner too
        r = c.get('/checklist')
        assert r.status_code == 302 and r.headers['Location'].endswith('/staff')


def test_old_sign_in_address_forwards(anon):
    r = anon.get('/checklist/login?id=abc')
    assert r.status_code == 302 and '/staff' in r.headers['Location'] and 'id=abc' in r.headers['Location']


def test_wrong_pin_shows_staff_sign_in(app, admin):
    emp = admin.post('/api/employees', json={'name': 'Pat', 'pin': '4321'}).get_json()
    r = app.test_client().post('/checklist/login', data={'id': emp['id'], 'pin': '0000'})
    assert r.status_code == 401 and b'Wrong PIN' in r.data and b'Staff Login' in r.data


def test_signed_in_cleaner_still_gets_checklist(employee):
    assert employee[0].get('/checklist').status_code == 200


def test_staff_screen_uses_current_name():
    html = _tpl('checklist.html')
    assert 'Ridgeline Cleaning' not in html and 'Ridgeline Property Care' in html


# ── Q2: "this week" is this week ─────────────────────────────────────────────
def test_week_count_only_counts_this_week(admin, employee, make_site):
    s = make_site(name='Shop')
    c, _ = employee
    c.post('/api/checklist', json={'site_id': s['id'], 'site_name': 'Shop', 'date': '', 'daily_items': {}})
    cls = appmod.load_json(appmod.CHECKLISTS_FILE)
    cls.append({**cls[0], 'id': 'old', 'date': '2025-01-06'})          # last year
    appmod.save_json(appmod.CHECKLISTS_FILE, cls)
    k = admin.get('/api/cleaning-kpis').get_json()
    assert k['total_sites_cleaned'] == 2 and k['week_sites_cleaned'] == 1


def test_dashboard_labels_are_honest():
    html = _tpl('dashboard.html')
    assert 'Cleaning Performance (This Week)' not in html
    assert 'kpis.week_sites_cleaned' in html and 'Cleaned This Week' in html
    assert 'total_sites_cleaned' not in _tpl('home.html')        # Home no longer shows the all-time count


# ── Q3: new invoice numbers ──────────────────────────────────────────────────
def test_new_invoices_continue_sequence_with_rpc(admin):
    admin.post('/api/invoices', json={'id': 'a', 'invoice_number': 'RRR-INV-0115', 'line_items': []})
    assert appmod._next_inv_number() == 'RPC-INV-0116'
    admin.post('/api/invoices', json={'id': 'b', 'invoice_number': 'RPC-INV-0116', 'line_items': []})
    assert appmod._next_inv_number() == 'RPC-INV-0117'


def test_first_invoice_number(admin):
    assert appmod._next_inv_number() == 'RPC-INV-0103'


# ── Q4: clients set up in one place ──────────────────────────────────────────
def test_add_user_points_clients_to_clients_page():
    html = _tpl('employees.html')
    assert 'onclick="selectRole(\'client\')"' not in html
    assert 'href="/clients"' in html


# ── Q5: empty removal sections hidden ────────────────────────────────────────
def test_recent_quotes_hidden_when_empty():
    html = _tpl('dashboard.html')
    assert 'id="recentWrap" style="display:none"' in html
    assert "recentWrap').style.display = recent.length ? '' : 'none'" in html

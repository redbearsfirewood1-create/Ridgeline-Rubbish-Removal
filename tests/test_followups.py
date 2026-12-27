"""Automatic payment follow-ups for Ridgeline invoices (owner alert, popup answers, reminder, OVERDUE notice)."""
import smtplib
from datetime import date, timedelta
import pytest
from conftest import appmod

SENT = []


class FakeSMTP:
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def ehlo(self): pass
    def starttls(self): pass
    def login(self, u, p): pass
    def send_message(self, msg): SENT.append(msg)


@pytest.fixture(autouse=True)
def fake_smtp(monkeypatch):
    SENT.clear()
    monkeypatch.setattr(smtplib, 'SMTP', FakeSMTP)
    monkeypatch.setenv('SMTP_USER', 'ridgelinesupport1@gmail.com')
    monkeypatch.setenv('SMTP_PASS', 'abcdefghijklmnop')


DUE = date(2027, 3, 15)
FU = lambda: appmod.followups


def _sent_invoice(admin, inv_id='i1', email='boss@maccas.com'):
    admin.post('/api/invoices', json={'id': inv_id, 'invoice_number': 'RRR-INV-0103', 'status': 'draft',
               'due_date': '2027-01-01', 'bill_to': {'company': 'Maccas Penrith', 'contact': 'Jane', 'email': email},
               'line_items': [{'description': 'Weekly clean', 'qty': '1', 'total': 1000}], 'gst_rate': 10})
    r = admin.post(f'/api/invoices/{inv_id}/email', json={'to_email': email, 'html': '<p>Invoice</p>',
                                                          'invoice_number': 'RRR-INV-0103', 'due_date': DUE.isoformat()})
    assert r.status_code == 200, r.data
    SENT.clear()
    return f'inv:{inv_id}'


def _html(m):
    return (m.get_body(('html',)) or m.get_body(('plain',))).get_content()


def test_email_sets_due_date(admin):
    _sent_invoice(admin)
    inv = admin.get('/api/invoices').get_json()[0]
    assert inv['due_date'] == DUE.isoformat() and inv['status'] == 'sent'


def test_full_flow_no_then_no(admin):
    key = _sent_invoice(admin)
    FU().run_daily(today=DUE - timedelta(days=1), force=True)
    assert SENT[0]['To'] == 'ridgelinesupport1@gmail.com' and '$1,100.00' in _html(SENT[0])
    assert admin.get('/api/followups/pending').get_json()[0]['stage'] == 'before'
    SENT.clear()
    assert admin.post(f'/api/followups/{key}/answer', json={'paid': False}).get_json()['result'] == 'reminder'
    assert SENT[-1]['To'] == 'boss@maccas.com' and 'Ridgeline Rubbish Removal' in SENT[-1]['From']
    SENT.clear()
    FU().run_daily(today=DUE + timedelta(days=1), force=True)
    assert admin.get('/api/followups/pending').get_json()[0]['stage'] == 'after'
    assert admin.post(f'/api/followups/{key}/answer', json={'paid': False}).get_json()['result'] == 'overdue'
    od = SENT[-1]
    assert od['Subject'].startswith('OVERDUE') and 'font-size:54px' in _html(od) and '#d32f2f' in _html(od)


def test_yes_marks_invoice_paid_and_counts_as_revenue(admin):
    key = _sent_invoice(admin)
    FU().run_daily(today=DUE - timedelta(days=1), force=True)
    assert admin.post(f'/api/followups/{key}/answer', json={'paid': True}).get_json()['result'] == 'paid'
    inv = admin.get('/api/invoices').get_json()[0]
    assert inv['status'] == 'paid' and inv['paid_at']
    assert admin.get('/api/followups/pending').get_json() == []


def test_drafts_never_emailed_are_ignored(admin):
    admin.post('/api/invoices', json={'id': 'd1', 'status': 'draft', 'due_date': DUE.isoformat(),
               'bill_to': {'email': 'x@y.com'}, 'line_items': [{'total': 50}]})
    FU().run_daily(today=DUE - timedelta(days=1), force=True)
    assert not SENT and admin.get('/api/followups/pending').get_json() == []


def test_staff_and_clients_blocked(app, seeded):
    staff = seeded['emp_client']
    assert staff.get('/api/followups/pending').status_code == 302
    assert staff.post('/api/followups/inv:x/answer', json={'paid': True}).status_code == 302
    c = app.test_client()
    c.post('/client/login', data={'username': 'jane', 'password': 'clientpw'})
    assert c.get('/api/followups/pending').status_code == 302


def test_manual_run_endpoint(admin):
    _sent_invoice(admin)
    assert admin.post('/api/followups/run').status_code == 200


def test_popup_on_admin_pages(admin):
    for url in ('/home', '/dashboard', '/invoices'):
        assert 'checkFollowups' in admin.get(url).get_data(as_text=True), url
    assert 'id="emailDue"' in admin.get('/invoices/new').get_data(as_text=True)


def test_scheduler_not_started_in_tests():
    import threading
    assert not any(t.name == 'followups' for t in threading.enumerate())


def _has_logo(m):
    html = m.get_body(('html',))
    return bool(html) and 'cid:brandlogo' in html.get_content() and \
        any(p.get('Content-ID') == '<brandlogo>' for p in m.walk())


def test_logo_in_all_ridgeline_emails(admin, seeded):
    key = _sent_invoice(admin)
    FU().run_daily(today=DUE - timedelta(days=1), force=True)
    admin.post(f'/api/followups/{key}/answer', json={'paid': False})
    admin.post(f"/api/clients/{seeded['client']['id']}/email", json={'subject': 'Hi', 'message': 'Hello'})
    admin.post(f"/api/checklist/{seeded['checklist']['id']}/email-report", json={})
    admin.post('/api/email/test', json={'to': 'me@x.com'})
    assert len(SENT) == 5 and all(_has_logo(m) for m in SENT)


def test_builder_template_uses_logo(admin):
    assert 'cid:brandlogo' in admin.get('/invoices/new').get_data(as_text=True)

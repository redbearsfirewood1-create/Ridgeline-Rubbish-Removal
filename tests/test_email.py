"""Email: invoices, client messages, cleaning reports, status/test. A fake mail server is used — nothing is really sent."""
import smtplib
import pytest
from conftest import appmod, read_data

SENT = []


class FakeSMTP:
    fail_auth = False
    def __init__(self, host, port, timeout=None): self.host, self.port = host, port
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def ehlo(self): pass
    def starttls(self): pass
    def login(self, u, p):
        if FakeSMTP.fail_auth: raise smtplib.SMTPAuthenticationError(535, b'bad')
        self.user = u
    def send_message(self, msg): SENT.append(msg)


@pytest.fixture(autouse=True)
def fake_smtp(monkeypatch):
    SENT.clear(); FakeSMTP.fail_auth = False
    monkeypatch.setattr(smtplib, 'SMTP', FakeSMTP)
    monkeypatch.setenv('SMTP_USER', 'ridgelinesupport1@gmail.com')
    monkeypatch.setenv('SMTP_PASS', 'abcd efgh ijkl mnop')
    yield


def _attachments(msg):
    return [(p.get_filename(), p.get_content_type(), p.get_content()) for p in msg.iter_attachments()]


# ── Status & test ───────────────────────────────────────────────────────────
def test_status_ready(admin):
    s = admin.get('/api/email/status').get_json()
    assert s['configured'] and s['from'] == 'ridgelinesupport1@gmail.com'


def test_status_not_switched_on(admin, monkeypatch):
    monkeypatch.setenv('SMTP_PASS', '')
    s = admin.get('/api/email/status').get_json()
    assert not s['configured'] and 'SMTP_PASS' in s['message']


def test_send_test_email(admin):
    r = admin.post('/api/email/test', json={'to': 'me@example.com'})
    assert r.status_code == 200 and SENT[0]['To'] == 'me@example.com'
    assert 'Ridgeline Rubbish Removal' in SENT[0]['From']


def test_not_configured_gives_friendly_error_and_sends_nothing(admin, monkeypatch):
    monkeypatch.setenv('SMTP_PASS', '')
    r = admin.post('/api/email/test', json={'to': 'me@example.com'})
    assert r.status_code == 400 and 'SMTP_PASS' in r.get_json()['error'] and not SENT


def test_wrong_app_password_explained(admin):
    FakeSMTP.fail_auth = True
    r = admin.post('/api/email/test', json={'to': 'me@example.com'})
    assert r.status_code == 400 and 'App Password' in r.get_json()['error']


@pytest.mark.parametrize('bad', ['', 'not-an-email', 'a@b', 'x@y.com\nBcc: evil@z.com'])
def test_bad_addresses_rejected(admin, bad):
    assert admin.post('/api/email/test', json={'to': bad}).status_code == 400 or bad == ''
    assert not [m for m in SENT if 'evil' in str(m)]


# ── Contact a client ────────────────────────────────────────────────────────
def test_email_client_uses_their_address_and_greets_them(admin, seeded):
    cid = seeded['client']['id']
    r = admin.post(f'/api/clients/{cid}/email', json={'subject': 'Christmas hours', 'message': 'We are closed 25th.'})
    assert r.status_code == 200
    m = SENT[0]
    assert m['To'] == 'jane@example.com' and m['Subject'] == 'Christmas hours'
    body = m.get_body(('plain',)).get_content()
    assert body.startswith('Hi Jane,') and 'We are closed 25th.' in body
    assert m['Reply-To'] == 'ridgelinesupport1@gmail.com'


def test_email_client_needs_subject_and_message(admin, seeded):
    cid = seeded['client']['id']
    assert admin.post(f'/api/clients/{cid}/email', json={'subject': '', 'message': 'x'}).status_code == 400
    assert admin.post(f'/api/clients/{cid}/email', json={'subject': 'x', 'message': ''}).status_code == 400
    assert not SENT


def test_subject_line_breaks_cannot_inject_headers(admin, seeded):
    cid = seeded['client']['id']
    admin.post(f'/api/clients/{cid}/email', json={'subject': 'Hi\r\nBcc: evil@z.com', 'message': 'x'})
    assert SENT and SENT[0]['Bcc'] is None and '\n' not in SENT[0]['Subject']


def test_email_unknown_client_404(admin):
    assert admin.post('/api/clients/nope/email', json={'subject': 'a', 'message': 'b'}).status_code == 404


# ── Invoices ────────────────────────────────────────────────────────────────
def test_invoice_email_marks_invoice_sent(admin):
    inv = admin.post('/api/invoices', json={'invoice_number': 'INV-7', 'status': 'draft'}).get_json()['id']
    r = admin.post(f'/api/invoices/{inv}/email', json={'to_email': 'boss@co.com', 'invoice_number': 'INV-7',
                                                         'html': '<h1>Invoice</h1><p>Total $100</p>'})
    assert r.status_code == 200
    m = SENT[0]
    assert m['Subject'] == 'Invoice INV-7 — Ridgeline Rubbish Removal'
    assert m.get_body(('html',)) is not None and 'Total $100' in m.get_body(('plain',)).get_content()
    saved = admin.get('/api/invoices').get_json()[0]
    assert saved['status'] == 'sent' and saved['emailed_to'] == 'boss@co.com'


def test_quote_invoice_attaches_pdf(admin):
    q = admin.post('/api/quotes', json={'customer_name': 'Sam', 'address': '1 St', 'items': []}).get_json()
    r = admin.post(f"/api/quotes/{q['id']}/send-invoice", json={'email': 'sam@example.com'})
    assert r.status_code == 200, r.data
    (fname, ctype, data), = _attachments(SENT[0])
    assert ctype == 'application/pdf' and data[:4] == b'%PDF'


# ── Cleaning report ─────────────────────────────────────────────────────────
def test_cleaning_report_goes_to_site_owner_with_pdf(admin, seeded):
    r = admin.post(f"/api/checklist/{seeded['checklist']['id']}/email-report", json={})
    assert r.status_code == 200, r.data
    m = SENT[0]
    assert m['To'] == 'jane@example.com' and 'Cleaning report' in m['Subject']
    (fname, ctype, data), = _attachments(m)
    assert ctype == 'application/pdf' and data[:4] == b'%PDF'
    assert 'Test Cleaner' not in m.get_body(('plain',)).get_content()   # cleaner names stay private


def test_cleaning_report_to_other_address(admin, seeded):
    admin.post(f"/api/checklist/{seeded['checklist']['id']}/email-report", json={'to': 'ops@maccas.com'})
    assert SENT[0]['To'] == 'ops@maccas.com'


# ── History & security ──────────────────────────────────────────────────────
def test_history_records_success_and_failure(admin):
    admin.post('/api/email/test', json={'to': 'ok@example.com'})
    FakeSMTP.fail_auth = True
    admin.post('/api/email/test', json={'to': 'fail@example.com'})
    h = admin.get('/api/email/history').get_json()
    assert [e['ok'] for e in h[:2]] == [False, True]


def test_staff_and_clients_cannot_send(app, seeded):
    staff = seeded['emp_client']
    for url, body in [('/api/email/test', {'to': 'x@y.com'}),
                      (f"/api/clients/{seeded['client']['id']}/email", {'subject': 'a', 'message': 'b'}),
                      (f"/api/checklist/{seeded['checklist']['id']}/email-report", {})]:
        assert staff.post(url, json=body).status_code == 302
    assert not SENT


def test_pages_have_email_buttons(admin, seeded):
    assert 'emailClient(' in admin.get('/clients').get_data(as_text=True)
    assert 'emailReport(' in admin.get('/checklists').get_data(as_text=True)

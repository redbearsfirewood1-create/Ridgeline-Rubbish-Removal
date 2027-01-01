"""Checklist PDFs open in an in-app viewer with a Back button (the installed phone app has no browser back bar).

  * Every PDF button goes through /pdf-view, never straight to the raw PDF.
  * The viewer only shows our own checklist PDFs (no other URLs) and Back only goes inside the app.
  * Signed-out visitors are sent to sign in.
"""
import os
from conftest import ROOT

T = os.path.join(ROOT, 'templates')


def test_viewer_has_back_and_download(admin):
    r = admin.get('/pdf-view?src=/api/checklist/abc-123/pdf&back=/checklists?site=x')
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and '← Back' in html and 'href="/checklists?site=x"' in html
    assert '/api/checklist/abc-123/pdf' in html and 'download' in html


def test_client_viewer_defaults_back_to_portal(admin):
    html = admin.get('/pdf-view?src=/api/client/checklist/abc/pdf').get_data(as_text=True)
    assert 'href="/client"' in html


def test_only_checklist_pdfs_allowed(admin):
    for bad in ('https://evil.example/x.pdf', '/api/invoices/1/pdf', '/api/checklist/../../etc/pdf', ''):
        assert admin.get('/pdf-view', query_string={'src': bad}).status_code == 404, bad


def test_back_link_stays_inside_the_app(admin):
    for bad in ('https://evil.example', '//evil.example', '/\\evil.example'):
        html = admin.get('/pdf-view', query_string={'src': '/api/checklist/a/pdf', 'back': bad}).get_data(as_text=True)
        assert 'href="/checklists"' in html, bad


def test_signed_out_goes_to_sign_in(anon):
    assert anon.get('/pdf-view?src=/api/checklist/a/pdf').status_code == 302


def test_no_pdf_button_opens_the_raw_pdf():
    for f in ('checklists.html', 'client.html', 'checklist.html'):
        s = open(os.path.join(T, f), encoding='utf-8').read()
        assert '/pdf-view?src=' in s, f
        assert '/pdf" target="_blank"' not in s, f

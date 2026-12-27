"""
mailer.py — one shared, tested way to send email from the app.

Uses Gmail SMTP with an App Password (no Google API / OAuth needed).
Configure on Render → Environment:
    SMTP_USER   the Gmail address that sends (e.g. ridgelinesupport1@gmail.com)
    SMTP_PASS   a 16-character Gmail App Password (NOT the normal Gmail password)
Optional:
    SMTP_HOST   default smtp.gmail.com
    SMTP_PORT   default 587
    MAIL_REPLY_TO  where customer replies should go (defaults to SMTP_USER)

This file is identical in the Ridgeline and Red Bears Firewood apps.
"""
import os, re, json, smtplib, threading
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

_EMAIL_RE = re.compile(r'^[^@\s<>,;"]+@[^@\s<>,;"]+\.[A-Za-z]{2,}$')
_log_lock = threading.Lock()


class MailError(Exception):
    """A problem worth showing the user, in plain English."""


class Mailer:
    def __init__(self, from_name, default_user='', log_path=None):
        self.from_name    = from_name
        self.default_user = default_user
        self.log_path     = log_path

    # Read env at call time so changes on Render apply after restart and tests can patch them
    @property
    def user(self):     return (os.environ.get('SMTP_USER') or self.default_user or '').strip()
    @property
    def password(self): return (os.environ.get('SMTP_PASS') or '').replace(' ', '').strip()
    @property
    def host(self):     return os.environ.get('SMTP_HOST', 'smtp.gmail.com')
    @property
    def port(self):
        try:    return int(os.environ.get('SMTP_PORT', 587))
        except ValueError: return 587
    @property
    def reply_to(self): return (os.environ.get('MAIL_REPLY_TO') or self.user).strip()

    def is_configured(self):
        return bool(self.user and self.password)

    def status(self):
        if not self.user:
            msg = 'No sending address set. Add SMTP_USER on Render.'
        elif not self.password:
            msg = 'Not switched on yet. Add SMTP_PASS (Gmail App Password) on Render.'
        else:
            msg = f'Ready — emails send from {self.user}'
        return {'configured': self.is_configured(), 'from': self.user, 'message': msg}

    @staticmethod
    def valid_address(addr):
        return bool(addr) and bool(_EMAIL_RE.match(addr.strip()))

    @staticmethod
    def _clean_header(v):
        # Stop header injection: no line breaks allowed in subject/name fields
        return re.sub(r'[\r\n]+', ' ', str(v or '')).strip()

    def send(self, to, subject, text, html=None, attachments=None, reply_to=None, kind='email'):
        """
        Send an email. attachments = [(filename, bytes, 'application/pdf'), ...]
        Returns {'sent': True, 'to': to}. Raises MailError with a friendly message.
        """
        to = (to or '').strip()
        if not self.valid_address(to):
            raise MailError(f'"{to}" is not a valid email address.' if to else 'No email address — add one first.')
        subject = self._clean_header(subject)
        if not subject:
            raise MailError('Add a subject.')
        if not (text or '').strip() and not html:
            raise MailError('The message is empty.')
        if not self.is_configured():
            raise MailError(self.status()['message'])

        msg = EmailMessage()
        msg['From']       = formataddr((self._clean_header(self.from_name), self.user))
        msg['To']         = to
        msg['Subject']    = subject
        msg['Message-ID'] = make_msgid(domain=self.user.split('@')[-1] or None)
        rt = (reply_to or self.reply_to or '').strip()
        if rt and self.valid_address(rt):
            msg['Reply-To'] = rt
        msg.set_content(text or '')
        if html:
            msg.add_alternative(html, subtype='html')
        for fname, data, mime in (attachments or []):
            maintype, _, subtype = (mime or 'application/octet-stream').partition('/')
            msg.add_attachment(data, maintype=maintype, subtype=subtype or 'octet-stream',
                               filename=self._clean_header(fname))

        try:
            with smtplib.SMTP(self.host, self.port, timeout=20) as srv:
                srv.ehlo(); srv.starttls(); srv.ehlo()
                srv.login(self.user, self.password)
                srv.send_message(msg)
        except smtplib.SMTPAuthenticationError:
            self._log(kind, to, subject, False, 'auth')
            raise MailError('Gmail refused the login. SMTP_PASS must be a 16-character App Password '
                            '(Google Account → Security → App passwords), not your normal password.')
        except smtplib.SMTPRecipientsRefused:
            self._log(kind, to, subject, False, 'recipient refused')
            raise MailError(f'Gmail would not deliver to {to}. Check the address.')
        except (smtplib.SMTPException, OSError) as e:
            self._log(kind, to, subject, False, str(e)[:200])
            raise MailError(f'Could not reach the email server — please try again. ({e.__class__.__name__})')

        self._log(kind, to, subject, True, '')
        return {'sent': True, 'to': to}

    # ── Email history (last 500 sends) ──────────────────────────────────────
    def _log(self, kind, to, subject, ok, error):
        if not self.log_path:
            return
        entry = {'at': datetime.now().isoformat(timespec='seconds'), 'kind': kind,
                 'to': to, 'subject': subject, 'ok': ok, 'error': error}
        with _log_lock:
            try:
                with open(self.log_path) as f: log = json.load(f)
                if not isinstance(log, list): log = []
            except Exception:
                log = []
            log.insert(0, entry)
            tmp = self.log_path + '.tmp'
            try:
                os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
                with open(tmp, 'w') as f: json.dump(log[:500], f, indent=1)
                os.replace(tmp, self.log_path)
            except OSError:
                pass

    def history(self, limit=50):
        try:
            with open(self.log_path) as f: return json.load(f)[:limit]
        except Exception:
            return []

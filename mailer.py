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
    def __init__(self, from_name, default_user='', log_path=None, logo_path=None, logo_bg='#ffffff', accent='#333333'):
        self.from_name    = from_name
        self.default_user = default_user
        self.log_path     = log_path
        self.logo_path, self.logo_bg, self.accent = logo_path, logo_bg, accent
        self._logo_bytes  = None

    def brand_logo(self):
        """[(cid, bytes, mime)] for the company logo, or None."""
        if self._logo_bytes is None:
            self._logo_bytes = (self.logo_for_email(self.logo_path) if self.logo_path else None) or b''
        return [('brandlogo', self._logo_bytes, 'image/png')] if self._logo_bytes else None

    def branded_html(self, text):
        """Wrap a plain-text email in a simple branded layout with the logo."""
        import html as _h
        paras = ''.join(f'<p style="margin:0 0 14px;">{_h.escape(p).replace(chr(10), "<br>")}</p>'
                        for p in (text or '').strip().split('\n\n'))
        name = _h.escape(self.from_name)
        return (f'<!DOCTYPE html><html><body style="margin:0;background:#f4f4f4;font-family:Arial,sans-serif;">'
                f'<div style="max-width:600px;margin:24px auto;background:#fff;border-radius:8px;overflow:hidden;box-shadow:0 2px 10px rgba(0,0,0,.08);">'
                f'<div style="background:{self.logo_bg};padding:20px 30px;text-align:center;">'
                f'<img src="cid:brandlogo" alt="{name}" width="220" style="display:inline-block;width:220px;max-width:70%;height:auto;border:0;"></div>'
                f'<div style="background:{self.accent};height:6px;line-height:6px;font-size:0;">&nbsp;</div>'
                f'<div style="padding:28px 30px;color:#333;font-size:14px;line-height:1.6;">{paras}</div>'
                f'<div style="background:#f4f4f4;padding:14px 30px;text-align:center;font-size:11px;color:#999;">{name} &nbsp;|&nbsp; {_h.escape(self.user)}</div>'
                f'</div></body></html>')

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

    def send(self, to, subject, text, html=None, attachments=None, reply_to=None, kind='email', inline_images=None):
        """
        Send an email. attachments = [(filename, bytes, 'application/pdf'), ...]
        inline_images = [(content_id, bytes, 'image/png'), ...] shown in the HTML via <img src="cid:content_id">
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
        if html is None and self.brand_logo():          # give plain-text emails the company logo too
            html = self.branded_html(text)
        if html and inline_images is None and 'cid:brandlogo' in html:
            inline_images = self.brand_logo()
        if html:
            msg.add_alternative(html, subtype='html')
            if inline_images:
                html_part = msg.get_payload()[-1]
                for cid, data, mime in inline_images:
                    maintype, _, subtype = (mime or 'image/png').partition('/')
                    html_part.add_related(data, maintype=maintype, subtype=subtype or 'png',
                                          cid=f'<{cid}>', disposition='inline')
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

    @staticmethod
    def logo_for_email(path, width=480):
        """Logo bytes sized for email (small + sharp). Returns None if the file is missing."""
        try:
            from PIL import Image
            import io
            from PIL import ImageChops
            im = Image.open(path).convert('RGB')
            # Trim empty border (same colour as the corner) so the logo fills the header
            bg = Image.new('RGB', im.size, im.getpixel((0, 0)))
            box = ImageChops.difference(im, bg).convert('L').point(lambda v: 255 if v > 24 else 0).getbbox()
            if box:
                pad = round(max(box[2] - box[0], box[3] - box[1]) * 0.06)
                im = im.crop((max(0, box[0] - pad), max(0, box[1] - pad),
                              min(im.width, box[2] + pad), min(im.height, box[3] + pad)))
            if im.width > width:
                im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
            buf = io.BytesIO(); im.save(buf, 'PNG', optimize=True)
            return buf.getvalue()
        except Exception:
            try:
                with open(path, 'rb') as f: return f.read()
            except OSError:
                return None

    def history(self, limit=50):
        try:
            with open(self.log_path) as f: return json.load(f)[:limit]
        except Exception:
            return []

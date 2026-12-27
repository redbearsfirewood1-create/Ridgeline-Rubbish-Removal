"""
followups.py — automatic payment follow-ups for emailed invoices.

Flow for every invoice that was EMAILED with a payment due date and is not yet paid:

  1. 8am the day BEFORE it's due  -> owner gets an email alert ("is this paid?") + the app shows a popup
       owner answers YES -> marked paid, nothing else happens
       owner answers NO  -> client gets a friendly "payment due tomorrow" reminder
  2. 8am the day AFTER it's due   -> owner gets another alert + popup
       owner answers YES -> marked paid
       owner answers NO  -> client gets an OVERDUE notice (big red OVERDUE)

The app supplies an adapter (list of invoices + how to mark one paid + branding);
this module handles the timing, state, emails and the daily scheduler.
This file is identical in the Ridgeline and Red Bears Firewood apps.
"""
import os, json, threading, time, html as _html
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

SYDNEY = ZoneInfo('Australia/Sydney')
_state_lock = threading.Lock()


def sydney_today():
    return datetime.now(SYDNEY).date()


def _parse_date(v):
    if isinstance(v, date):
        return v
    try:
        return datetime.strptime(str(v or '')[:10], '%Y-%m-%d').date()
    except ValueError:
        return None


def _money(n):
    return f"${float(n or 0):,.2f}"


def _nice(d):
    return d.strftime('%A %-d %B %Y') if os.name != 'nt' else d.strftime('%A %#d %B %Y')


class FollowUps:
    """
    adapter = {
      'list':      fn() -> [ {key, number, customer, email, amount, due_date, paid, emailed} ],
      'mark_paid': fn(key) -> bool,
    }
    brand = {name, color, phone, app_url, bank: {name, bsb, account}}
    """

    def __init__(self, mailer, state_path, adapter, brand, send_hour=8):
        self.mailer, self.state_path = mailer, state_path
        self.adapter, self.brand, self.send_hour = adapter, brand, send_hour
        self._logo = None

    def _logo_inline(self):
        """Company logo embedded in the email (so it shows without 'display images')."""
        if self._logo is None:
            if self.brand.get('logo_path'):
                self._logo = self.mailer.logo_for_email(self.brand['logo_path']) or b''
            else:
                bl = getattr(self.mailer, 'brand_logo', lambda: None)()
                self._logo = bl[0][1] if bl else b''
        return [('brandlogo', self._logo, 'image/png')] if self._logo else None

    # ── state file ─────────────────────────────────────────────────────────
    def _load(self):
        try:
            with open(self.state_path) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save(self, d):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        tmp = self.state_path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, self.state_path)

    def _tracked(self):
        """Invoices in the follow-up flow: emailed, has a due date, not paid."""
        out = []
        for inv in self.adapter['list']():
            due = _parse_date(inv.get('due_date'))
            if inv.get('emailed') and due and not inv.get('paid'):
                inv = dict(inv, due_date=due)
                out.append(inv)
        return out

    # ── the daily job ──────────────────────────────────────────────────────
    def run_daily(self, today=None, force=False):
        """Work out which invoices need the owner's attention today. Safe to call repeatedly."""
        today = today or sydney_today()
        with _state_lock:
            st = self._load()
            if not force and st.get('_last_run') == today.isoformat():
                return {'skipped': True}
            items = st.setdefault('items', {})
            newly = []
            for inv in self._tracked():
                rec = items.setdefault(inv['key'], {'stage': 'none'})
                due = inv['due_date']
                if rec.get('due_date') and rec['due_date'] != due.isoformat():
                    rec = items[inv['key']] = {'stage': 'none'}          # due date changed -> start again
                rec['due_date'] = due.isoformat()
                stage = rec.get('stage', 'none')
                if today >= due + timedelta(days=1) and stage in ('none', 'pre_asked', 'reminded'):
                    rec.update(stage='post_asked', post_asked_at=today.isoformat()); newly.append((inv, 'post'))
                elif due - timedelta(days=1) <= today <= due and stage == 'none':
                    rec.update(stage='pre_asked', pre_asked_at=today.isoformat()); newly.append((inv, 'pre'))
            # Forget invoices that have since been paid or deleted
            live = {i['key'] for i in self._tracked()}
            for k in list(items):
                if k not in live and items[k].get('stage') not in ('overdue_sent',):
                    items.pop(k, None)
            st['_last_run'] = today.isoformat()
            self._save(st)
        sent = False
        if newly:
            try:
                self._email_owner(newly)
                sent = True
            except Exception as e:                       # alert failure never blocks the popup
                print('[followups] owner alert failed:', e)
        return {'asked': len(newly), 'owner_alert_sent': sent}

    def pending(self):
        """Invoices waiting for the owner's 'has this been paid?' answer (for the popup)."""
        st = self._load().get('items', {})
        out = []
        for inv in self._tracked():
            rec = st.get(inv['key'], {})
            if rec.get('stage') in ('pre_asked', 'post_asked'):
                out.append({
                    'key': inv['key'], 'number': inv.get('number', ''), 'customer': inv.get('customer', ''),
                    'email': inv.get('email', ''), 'amount': round(float(inv.get('amount') or 0), 2),
                    'due_date': inv['due_date'].isoformat(),
                    'stage': 'before' if rec['stage'] == 'pre_asked' else 'after',
                })
        return sorted(out, key=lambda r: r['due_date'])

    def answer(self, key, paid):
        """Owner's answer from the popup. Returns what happened."""
        inv = next((i for i in self._tracked() if i['key'] == key), None)
        with _state_lock:
            st = self._load()
            items = st.setdefault('items', {})
            rec = items.get(key)
            if not inv or not rec or rec.get('stage') not in ('pre_asked', 'post_asked'):
                return {'error': 'This invoice is not waiting for an answer'}, 404
            stage = rec['stage']
        if paid:
            if not self.adapter['mark_paid'](key):
                return {'error': 'Could not mark as paid'}, 500
            with _state_lock:
                st = self._load(); st.setdefault('items', {}).pop(key, None); self._save(st)
            return {'result': 'paid'}, 200
        kind = 'reminder' if stage == 'pre_asked' else 'overdue'
        try:
            self._email_client(inv, kind)
        except Exception as e:
            return {'error': f'Could not email the client: {e}'}, 400
        with _state_lock:
            st = self._load()
            rec = st.setdefault('items', {}).setdefault(key, {})
            rec['stage'] = 'reminded' if kind == 'reminder' else 'overdue_sent'
            rec[f'{kind}_sent_at'] = datetime.now(SYDNEY).isoformat(timespec='seconds')
            self._save(st)
        return {'result': kind, 'to': inv.get('email', '')}, 200

    # ── emails ─────────────────────────────────────────────────────────────
    def _shell(self, inner, accent):
        b = self.brand
        return f"""<!DOCTYPE html><html><body style="margin:0;background:#f4f4f4;font-family:Arial,sans-serif;">
<div style="max-width:600px;margin:24px auto;background:#fff;border-radius:8px;overflow:hidden;box-shadow:0 2px 10px rgba(0,0,0,.08);">
  {self._header(accent)}
  <div style="padding:28px 30px;color:#333;font-size:14px;line-height:1.6;">{inner}</div>
  <div style="background:#f4f4f4;padding:14px 30px;text-align:center;font-size:11px;color:#999;">{_html.escape(b['name'])} &nbsp;|&nbsp; {_html.escape(b.get('phone', ''))} &nbsp;|&nbsp; {_html.escape(self.mailer.user)}</div>
</div></body></html>"""

    def _header(self, accent):
        b = self.brand
        name = _html.escape(b['name'])
        if self._logo_inline():
            return (f'<div style="background:{b.get("logo_bg", "#ffffff")};padding:20px 30px;text-align:center;">'
                    f'<img src="cid:brandlogo" alt="{name}" width="220" style="display:inline-block;width:220px;max-width:70%;height:auto;border:0;"></div>'
                    f'<div style="background:{accent};height:6px;line-height:6px;font-size:0;">&nbsp;</div>')
        return (f'<div style="background:{accent};padding:22px 30px;color:#fff;font-size:20px;font-weight:900;'
                f'letter-spacing:.5px;">{name.upper()}</div>')

    def _bank_html(self, inv):
        bk = self.brand.get('bank') or {}
        if not bk:
            return ''
        return f"""<table cellpadding="0" cellspacing="0" style="font-size:13px;margin:16px 0;background:#fafafa;border:1px solid #eee;border-radius:6px;padding:12px 16px;">
<tr><td style="color:#888;padding:3px 16px 3px 0;">Account name</td><td><strong>{_html.escape(bk.get('name', ''))}</strong></td></tr>
<tr><td style="color:#888;padding:3px 16px 3px 0;">BSB</td><td>{_html.escape(bk.get('bsb', ''))}</td></tr>
<tr><td style="color:#888;padding:3px 16px 3px 0;">Account</td><td>{_html.escape(bk.get('account', ''))}</td></tr>
<tr><td style="color:#888;padding:3px 16px 3px 0;">Reference</td><td>{_html.escape(inv.get('number', '') or 'your invoice number')}</td></tr></table>"""

    def _email_client(self, inv, kind):
        e = _html.escape
        due, num, amt = inv['due_date'], inv.get('number', ''), _money(inv.get('amount'))
        first = (inv.get('customer') or '').split(' ')[0] or 'there'
        if kind == 'reminder':
            subject = f"Payment reminder — invoice {num} due {due.strftime('%d/%m/%Y')}".replace('  ', ' ')
            inner = f"""<p>Hi {e(first)},</p>
<p>Just a friendly reminder that invoice <strong>{e(num)}</strong> for <strong>{amt}</strong> is due for payment on <strong>{_nice(due)}</strong>.</p>
{self._bank_html(inv)}
<p>If you've already paid, thank you — please disregard this email.</p><p>Kind regards,<br>{e(self.brand['name'])}</p>"""
            text = (f"Hi {first},\n\nA friendly reminder that invoice {num} for {amt} is due on {_nice(due)}.\n\n"
                    f"If you've already paid, thank you — please disregard this email.\n\n{self.brand['name']}")
            html = self._shell(inner, self.brand['color'])
        else:
            days = (sydney_today() - due).days
            subject = f"OVERDUE — invoice {num} ({amt})".replace('  ', ' ')
            inner = f"""<div style="text-align:center;margin:4px 0 22px;">
  <div style="font-size:54px;font-weight:900;color:#d32f2f;letter-spacing:6px;line-height:1;">OVERDUE</div>
  <div style="font-size:13px;color:#d32f2f;font-weight:700;margin-top:8px;">Payment was due {_nice(due)}{f' — {days} day' + ('s' if days != 1 else '') + ' ago' if days > 0 else ''}</div>
</div>
<p>Hi {e(first)},</p>
<p>Our records show invoice <strong>{e(num)}</strong> for <strong style="color:#d32f2f;">{amt}</strong> has not been paid and is now overdue.</p>
<p>Please arrange payment as soon as possible:</p>
{self._bank_html(inv)}
<p>If you've already paid, please reply with your remittance so we can update our records.</p>
<p>Kind regards,<br>{e(self.brand['name'])}<br>{e(self.brand.get('phone', ''))}</p>"""
            text = (f"OVERDUE\n\nHi {first},\n\nInvoice {num} for {amt} was due on {_nice(due)} and is now overdue. "
                    f"Please arrange payment as soon as possible.\n\nIf you've already paid, please reply with your remittance.\n\n"
                    f"{self.brand['name']} {self.brand.get('phone', '')}")
            html = self._shell(inner, '#b71c1c')
        return self.mailer.send(inv.get('email', ''), subject, text, html=html, kind=f'auto {kind}',
                                inline_images=self._logo_inline())

    def _email_owner(self, newly):
        e = _html.escape
        url = (self.brand.get('app_url') or '').rstrip('/') + '/home?followups=1'
        rows, lines = '', []
        for inv, when in newly:
            label = 'Due tomorrow' if when == 'pre' and inv['due_date'] > sydney_today() else ('Due today' if when == 'pre' else 'Now overdue')
            colour = '#e65100' if when == 'pre' else '#d32f2f'
            rows += f"""<tr><td style="padding:10px 8px;border-bottom:1px solid #eee;"><strong>{e(inv.get('customer', ''))}</strong><br>
<span style="color:#888;font-size:12px;">{e(inv.get('number', ''))} · due {inv['due_date'].strftime('%d/%m/%Y')}</span></td>
<td style="padding:10px 8px;border-bottom:1px solid #eee;text-align:right;font-weight:800;">{_money(inv.get('amount'))}</td>
<td style="padding:10px 8px;border-bottom:1px solid #eee;text-align:right;color:{colour};font-weight:800;font-size:12px;">{label}</td></tr>"""
            lines.append(f"- {inv.get('customer', '')} {inv.get('number', '')} {_money(inv.get('amount'))} — {label}")
        total = sum(float(i.get('amount') or 0) for i, _ in newly)
        inner = f"""<p style="font-size:16px;font-weight:800;margin:0 0 6px;">Has this been paid?</p>
<p style="margin:0 0 16px;color:#666;">{len(newly)} invoice{'s' if len(newly) != 1 else ''} need{'s' if len(newly) == 1 else ''} you to confirm payment ({_money(total)}).</p>
<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:14px;">{rows}</table>
<div style="text-align:center;margin:26px 0 6px;"><a href="{e(url)}" style="background:{self.brand['color']};color:#fff;text-decoration:none;font-weight:800;padding:14px 28px;border-radius:8px;display:inline-block;">Log in and confirm →</a></div>
<p style="font-size:12px;color:#999;text-align:center;">Answer <strong>Yes</strong> to mark it paid, or <strong>No</strong> to automatically email the client {'a reminder' if all(w == 'pre' for _, w in newly) else 'a reminder / overdue notice'}.</p>"""
        text = "Has this been paid?\n\n" + "\n".join(lines) + f"\n\nLog in to confirm: {url}"
        subject = f"Has this been paid? {len(newly)} invoice{'s' if len(newly) != 1 else ''} — {_money(total)}"
        return self.mailer.send(self.mailer.user, subject, text, html=self._shell(inner, self.brand['color']),
                                kind='owner alert', inline_images=self._logo_inline())

    # ── scheduler ──────────────────────────────────────────────────────────
    def start_scheduler(self, lock_path):
        """Background check every 10 minutes; runs the daily job once per day after send_hour (Sydney)."""
        def loop():
            while True:
                try:
                    now = datetime.now(SYDNEY)
                    if now.hour >= self.send_hour:
                        self._run_locked(lock_path)
                except Exception as e:
                    print('[followups] scheduler error:', e)
                time.sleep(600)
        threading.Thread(target=loop, daemon=True, name='followups').start()

    def _run_locked(self, lock_path):
        """Only one web worker runs the daily job (file lock); others skip."""
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        with open(lock_path, 'a') as lf:
            try:
                import fcntl
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            except (ImportError, OSError):
                pass
            self.run_daily()

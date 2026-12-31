"""
sms.py — text messages (roster updates to staff). Shared with the DFS app.

Works with either provider (set the env vars on Render; nothing is sent until one is set):
    ClickSend (Australian):  CLICKSEND_USERNAME, CLICKSEND_API_KEY, optional SMS_FROM (e.g. "Ridgeline")
    Twilio:                  TWILIO_SID, TWILIO_TOKEN, TWILIO_FROM (+61… number)

Mobile numbers are normalised to +61 format. Failures never raise — the workflow carries on.
"""
import os, re, json, base64, threading, urllib.request
from datetime import datetime

_log_lock = threading.Lock()


def normalise_au(number):
    d = re.sub(r'[^\d+]', '', str(number or ''))
    if d.startswith('+61'): d = '+61' + d[3:].lstrip('0')
    elif d.startswith('61') and len(d) == 11: d = '+' + d
    elif d.startswith('04') and len(d) == 10: d = '+61' + d[1:]
    elif d.startswith('4') and len(d) == 9: d = '+61' + d
    return d if re.fullmatch(r'\+614\d{8}', d) else ''


class SMS:
    def __init__(self, log_path=None):
        self.log_path = log_path

    @property
    def provider(self):
        if os.environ.get('CLICKSEND_USERNAME') and os.environ.get('CLICKSEND_API_KEY'): return 'clicksend'
        if os.environ.get('TWILIO_SID') and os.environ.get('TWILIO_TOKEN') and os.environ.get('TWILIO_FROM'): return 'twilio'
        return ''

    def status(self):
        p = self.provider
        return {'configured': bool(p), 'provider': p,
                'message': f'Texts send via {p.title()}' if p else 'SMS not connected — add a ClickSend or Twilio key on Render'}

    def send(self, to, text, kind='sms'):
        num = normalise_au(to)
        if not num:
            self._log(kind, to, False, 'Not an Australian mobile number'); return False
        p = self.provider
        if not p:
            self._log(kind, num, False, 'SMS not connected'); return False
        text = str(text)[:612]
        try:
            if p == 'clicksend':
                body = json.dumps({'messages': [{'source': 'ridgeline-app', 'to': num, 'body': text,
                                                 'from': os.environ.get('SMS_FROM', 'Ridgeline')[:11]}]}).encode()
                auth = base64.b64encode(f"{os.environ['CLICKSEND_USERNAME']}:{os.environ['CLICKSEND_API_KEY']}".encode()).decode()
                req = urllib.request.Request('https://rest.clicksend.com/v3/sms/send', data=body, method='POST',
                                             headers={'Content-Type': 'application/json', 'Authorization': f'Basic {auth}'})
            else:
                from urllib.parse import urlencode
                sid = os.environ['TWILIO_SID']
                body = urlencode({'To': num, 'From': os.environ['TWILIO_FROM'], 'Body': text}).encode()
                auth = base64.b64encode(f"{sid}:{os.environ['TWILIO_TOKEN']}".encode()).decode()
                req = urllib.request.Request(f'https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json', data=body,
                                             method='POST', headers={'Authorization': f'Basic {auth}',
                                                                     'Content-Type': 'application/x-www-form-urlencoded'})
            with urllib.request.urlopen(req, timeout=10) as r:
                ok = 200 <= r.status < 300
            self._log(kind, num, ok, '' if ok else f'HTTP {r.status}')
            return ok
        except Exception as e:
            self._log(kind, num, False, str(e)[:200]); return False

    def _log(self, kind, to, ok, error):
        if not self.log_path: return
        with _log_lock:
            try:
                with open(self.log_path, encoding='utf-8') as f: log = json.load(f)
            except Exception:
                log = []
            log.insert(0, {'at': datetime.now().isoformat(timespec='seconds'), 'kind': kind, 'to': to, 'ok': ok, 'error': error})
            tmp = self.log_path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f: json.dump(log[:500], f, indent=1)
            os.replace(tmp, self.log_path)

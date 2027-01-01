import os, json, uuid, shutil, io, smtplib, re, fcntl, threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
SYDNEY_TZ = ZoneInfo('Australia/Sydney')
def sydney_now():
    """Return current datetime in Sydney local time (handles AEST/AEDT automatically)."""
    return datetime.now(SYDNEY_TZ)
from functools import wraps
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
from flask import (Flask, render_template, request, redirect, url_for, abort,
                   session, jsonify, send_from_directory, Response)
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash

try:
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.colors import HexColor
    from reportlab.lib.utils import ImageReader
    import base64 as _b64
    REPORTLAB = True
except ImportError:
    REPORTLAB = False

try:
    from PIL import Image as _PIL_Image
    PILLOW = True
except ImportError:
    PILLOW = False

def _safe_image_reader(path_or_buf, max_px=1600):
    """Return an ImageReader resized to max_px on the longest side.
    Falls back gracefully so a bad photo never crashes the PDF worker."""
    try:
        if PILLOW:
            img = _PIL_Image.open(path_or_buf)
            img = img.convert('RGB')   # normalise RGBA, P-mode, CMYK → RGB
            img.thumbnail((max_px, max_px), _PIL_Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format='JPEG', quality=82)
            buf.seek(0)
            return ImageReader(buf)
        else:
            return ImageReader(path_or_buf)
    except Exception:
        return None

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY') or os.urandom(32)
app.permanent_session_lifetime = 86400 * 30

# ── Config ────────────────────────────────────────────────────────────────────
USERNAME     = os.environ.get('APP_USER', 'admin')
PASSWORD     = os.environ.get('APP_PASS', 'ridgeline2024')
GOOGLE_MAPS  = os.environ.get('GOOGLE_MAPS_KEY', '')
BASE_ADDRESS = '620 Merrylands Road, Greystanes NSW 2145'
SMTP_USER    = os.environ.get('SMTP_USER', 'ridgelinesupport1@gmail.com')
SMTP_PASS    = os.environ.get('SMTP_PASS', '')   # Gmail App Password
BUSINESS_PHONE = os.environ.get('BUSINESS_PHONE', '')

# RIDGELINE_DATA_DIR lets the test suite run against a throwaway folder so real data is never touched.
DATA_DIR     = os.environ.get('RIDGELINE_DATA_DIR') or os.path.join(os.path.dirname(__file__), 'data')
PHOTOS_DIR   = os.path.join(DATA_DIR, 'photos')
from mailer import Mailer, MailError
mailer = Mailer('Ridgeline Property Care', default_user='ridgelinesupport1@gmail.com',
                log_path=os.path.join(DATA_DIR, 'email_log.json'),
                logo_path=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'logo.png'),
                logo_bg='#000000', accent='#2e6b2e')
QUOTES_FILE   = os.path.join(DATA_DIR, 'quotes.json')
INVOICES_FILE = os.path.join(DATA_DIR, 'invoices.json')
EXPENSES_FILE= os.path.join(DATA_DIR, 'expenses.json')
TRUCKS_FILE      = os.path.join(DATA_DIR, 'trucks.json')
EMPLOYEES_FILE   = os.path.join(DATA_DIR, 'employees.json')
CHECKLISTS_FILE  = os.path.join(DATA_DIR, 'checklists.json')
ALLOWED_EXT  = {'png','jpg','jpeg','gif','webp','heic'}
EMP_PHOTOS_DIR  = os.path.join(DATA_DIR, 'photos', 'emp_photos')
SITE_LOGOS_DIR  = os.path.join(DATA_DIR, 'photos', 'site_logos')

# ── Item pricing ──────────────────────────────────────────────────────────────
ITEM_PRICES = {
    'Mattress': 200,
    'Tyre':     100,
}

# ── KM brackets (same as RBF) ─────────────────────────────────────────────────
def collection_fee_for_km(km):
    if km <=  20: return 25
    if km <=  40: return 30
    if km <=  60: return 35
    if km <=  80: return 40
    if km <= 100: return 45
    return 50

def ensure_dirs():
    for d in (DATA_DIR, PHOTOS_DIR, CLIENT_LOGOS_DIR, EMP_PHOTOS_DIR, SITE_LOGOS_DIR):
        os.makedirs(d, exist_ok=True)

_json_lock = threading.Lock()

def load_json(path):
    try:
        with open(path) as f: return json.load(f)
    except: return []

def save_json(path, data):
    """Atomic write: write to .tmp then rename so a crash never corrupts the file."""
    tmp = path + '.tmp'
    with _json_lock:
        with open(tmp, 'w') as f:
            try: fcntl.flock(f, fcntl.LOCK_EX)
            except (AttributeError, OSError): pass   # Windows dev env fallback
            json.dump(data, f, indent=2, default=str)
        os.replace(tmp, path)
    # Any write to site settings must invalidate the in-memory template cache immediately
    if os.path.abspath(path) == os.path.abspath(os.path.join(DATA_DIR, 'sites_config.json')):
        global _templates_cache
        _templates_cache = None

def next_quote_number(quotes):
    nums = [int(q.get('quote_number','Q0').replace('Q','')) for q in quotes if q.get('quote_number','').startswith('Q')]
    return 'Q' + str(max(nums, default=0) + 1).zfill(4)

def _num(v):
    """Parse a price/amount safely: '', None, 'abc' -> 0.0. Never raises."""
    try:
        return float(str(v).replace('$', '').replace(',', '').strip()) if v not in (None, '') else 0.0
    except (TypeError, ValueError):
        return 0.0

def site_weekly_figures(sc, t=None):
    """
    The ONE place site pricing is calculated. Used by the dashboard, revenue summary
    and invoice auto-fill so they can never disagree.
    Returns (weekly_revenue, weekly_labour, days_per_week).
    """
    t       = t or {}
    pricing = sc.get('pricing') or {}
    stype   = sc.get('site_type', 'restaurant')
    has_k   = sc.get('has_kitchen', t.get('has_kitchen', False))
    try:    days = int(float(pricing.get('days_per_week') or 0))
    except (TypeError, ValueError): days = 0
    default_days = 1 if stype == 'residential' else 5
    days = days if 1 <= days <= 7 else default_days
    if sc.get('is_adhoc'):
        days = 1          # once-off: the client rate is the whole job, cleaner paid once
    if stype == 'restaurant':
        rev = _num(pricing.get('dining_weekly')) + (_num(pricing.get('kitchen_weekly')) if has_k else 0)
        lab = (_num(pricing.get('dining_cleaner_rate')) +
               (_num(pricing.get('kitchen_cleaner_rate')) if has_k else 0)) * days
    elif stype in ('office', 'construction', 'residential'):
        rev = _num(pricing.get(f'{stype}_weekly'))
        lab = _num(pricing.get(f'{stype}_cleaner_rate')) * days
    else:
        rev = lab = 0.0
    return rev, lab, days

def _clean_date(v):
    """Return 'YYYY-MM-DD' if v is a real date, else ''."""
    try:
        return datetime.strptime(str(v or '').strip(), '%Y-%m-%d').strftime('%Y-%m-%d')
    except ValueError:
        return ''

def allowed_file(fn):
    return '.' in fn and fn.rsplit('.',1)[1].lower() in ALLOWED_EXT

# ── Auth ──────────────────────────────────────────────────────────────────────
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def client_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('client_id'):
            return redirect(url_for('client_login'))
        return f(*args, **kwargs)
    return decorated

# ── iPhone / Desktop view (chosen with the two sign-in buttons, remembered per device) ──
VIEW_MODES = ('iphone', 'desktop')

def _with_view(resp, mode):
    """Remember the chosen layout on this device for a year. Anything else is ignored."""
    if mode in VIEW_MODES:
        resp.set_cookie('view', mode, max_age=60 * 60 * 24 * 365, samesite='Lax',
                        httponly=True, secure=bool(os.environ.get('RENDER')))
    return resp

@app.route('/view/<mode>')
def switch_view(mode):
    nxt = request.args.get('next', '')
    if not nxt.startswith('/') or nxt.startswith('//') or '\\' in nxt:
        nxt = url_for('home')
    return _with_view(redirect(nxt), mode)

# ── Routes ────────────────────────────────────────────────────────────────────
@app.route('/', methods=['GET','POST'])
def login():
    if session.get('logged_in'):
        return redirect(url_for('home'))
    error = None
    if request.method == 'POST':
        if request.form.get('username','').strip().lower() == USERNAME.lower() \
           and request.form.get('password','') == PASSWORD:
            session.permanent = True
            session['logged_in'] = True
            return _with_view(redirect(url_for('home')), request.form.get('view', ''))
        error = 'Invalid username or password'
    return render_template('login.html', error=error)

@app.route('/apple-touch-icon.png')
@app.route('/apple-touch-icon-precomposed.png')
def apple_touch_icon():
    return send_from_directory(os.path.join('static', 'icons'), 'apple-touch-icon.png', mimetype='image/png')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

# ── Installable phone app (Add to Home Screen) ────────────────────────────────
from pwa import install_pwa

def _pwa_start(path):
    if path.startswith(('/checklist', '/staff')):
        return '/checklist'                      # cleaners open straight to their checklist
    if path.startswith('/client'):
        return '/client'                         # clients open their portal
    return '/'                                   # admin: login, or home if already signed in

install_pwa(app, name='Ridgeline Property Care', short_name='Ridgeline', theme='#111111',
            accent='#3d8b3d', background='#0d0d0d', start_for_path=_pwa_start,
            allowed_starts=('/', '/checklist', '/client'))

@app.route('/home')
@login_required
def home():
    return render_template('home.html')

@app.route('/quote')
@login_required
def quote():
    return render_template('quote.html',
                           google_maps_key=GOOGLE_MAPS,
                           base_address=BASE_ADDRESS,
                           item_prices=ITEM_PRICES)

@app.route('/quotes')
@login_required
def quotes():
    return render_template('quotes.html')

@app.route('/dashboard')
@login_required
def dashboard():
    return render_template('dashboard.html')

@app.route('/expenses')
@login_required
def expenses():
    return render_template('expenses.html')

@app.route('/job/<qid>')
@login_required
def job_page(qid):
    quotes = load_json(QUOTES_FILE)
    q = next((x for x in quotes if x['id'] == qid), None)
    if not q:
        return redirect(url_for('route_page'))
    return render_template('job.html', quote=q, google_maps_key=GOOGLE_MAPS)

@app.route('/schedule')
@login_required
def schedule():
    return render_template('schedule.html', google_maps_key=GOOGLE_MAPS)

@app.route('/route')
@login_required
def route_page():
    return render_template('route.html', google_maps_key=GOOGLE_MAPS, base_address=BASE_ADDRESS)

# ── Quote APIs ────────────────────────────────────────────────────────────────
@app.route('/api/quotes', methods=['GET'])
@login_required
def api_get_quotes():
    q = load_json(QUOTES_FILE)
    q.sort(key=lambda x: x.get('created_at',''), reverse=True)
    return jsonify(q)

@app.route('/api/quotes', methods=['POST'])
@login_required
def api_create_quote():
    ensure_dirs()
    data = request.get_json()
    quotes = load_json(QUOTES_FILE)
    quote = {
        'id':             str(uuid.uuid4()),
        'quote_number':   next_quote_number(quotes),
        'created_at':     sydney_now().isoformat(),
        'customer_name':  data.get('customer_name',''),
        'mobile':         data.get('mobile',''),
        'address':        data.get('address',''),
        'distance_km':    data.get('distance_km', 0),
        'collection_fee': data.get('collection_fee', 0),
        'items':          data.get('items', []),
        'custom_items':   data.get('custom_items', []),
        'total':          data.get('total', 0),
        'notes':          data.get('notes',''),
        'photo':          data.get('photo',''),
        'status':         'pending',
    }
    quotes.insert(0, quote)
    save_json(QUOTES_FILE, quotes)
    return jsonify(quote), 201

@app.route('/api/quotes/<qid>', methods=['GET'])
@login_required
def api_get_quote(qid):
    quotes = load_json(QUOTES_FILE)
    q = next((x for x in quotes if x['id']==qid), None)
    return jsonify(q) if q else ('Not found', 404)

@app.route('/api/quotes/<qid>', methods=['PUT'])
@login_required
def api_update_quote(qid):
    quotes = load_json(QUOTES_FILE)
    idx = next((i for i,x in enumerate(quotes) if x['id']==qid), None)
    if idx is None: return ('Not found', 404)
    quotes[idx].update(request.get_json())
    save_json(QUOTES_FILE, quotes)
    return jsonify(quotes[idx])

@app.route('/api/quotes/<qid>/photo', methods=['POST'])
@login_required
def api_upload_photo(qid):
    ensure_dirs()
    if 'photo' not in request.files: return jsonify({'error':'No file'}), 400
    f = request.files['photo']
    if not allowed_file(f.filename): return jsonify({'error':'Invalid type'}), 400
    ext = f.filename.rsplit('.',1)[1].lower()
    fn  = f'{qid}.{ext}'
    f.save(os.path.join(PHOTOS_DIR, fn))
    quotes = load_json(QUOTES_FILE)
    idx = next((i for i,x in enumerate(quotes) if x['id']==qid), None)
    if idx is not None:
        quotes[idx]['photo'] = fn
        save_json(QUOTES_FILE, quotes)
    return jsonify({'photo': fn})

@app.route('/api/quotes/<qid>/photos/<photo_type>', methods=['POST'])
@login_required
def api_upload_job_photo(qid, photo_type):
    """photo_type: 'before' or 'after'"""
    ensure_dirs()
    if 'photo' not in request.files:
        return jsonify({'error': 'No file'}), 400
    f = request.files['photo']
    if not allowed_file(f.filename):
        return jsonify({'error': 'Invalid type'}), 400
    ext = f.filename.rsplit('.', 1)[1].lower()

    quotes = load_json(QUOTES_FILE)
    idx = next((i for i, x in enumerate(quotes) if x['id'] == qid), None)
    if idx is None:
        return ('Not found', 404)

    key = f'photos_{photo_type}'
    existing = quotes[idx].get(key, [])
    n = len(existing)
    fn = f'{qid}_{photo_type}_{n}.{ext}'
    f.save(os.path.join(PHOTOS_DIR, fn))
    existing.append(fn)
    quotes[idx][key] = existing
    save_json(QUOTES_FILE, quotes)
    return jsonify({'photo': fn, 'photos': existing})

@app.route('/quote-photos/<filename>')
@login_required
def quote_photo(filename):
    return send_from_directory(PHOTOS_DIR, filename)

# ── Invoice PDF ───────────────────────────────────────────────────────────────
def _build_invoice_pdf(q):
    buf = io.BytesIO()
    if not REPORTLAB:
        buf.write(b'ReportLab not installed')
        buf.seek(0)
        return buf

    W, H = A4
    M = 40
    GREEN = HexColor('#3d8b3d')
    DARK  = HexColor('#111111')
    GREY  = HexColor('#666666')

    c = rl_canvas.Canvas(buf, pagesize=A4)

    def txt(text, x, y, font='Helvetica', size=10, color=DARK, align='left'):
        c.setFont(font, size)
        c.setFillColor(color)
        if align == 'right':
            c.drawRightString(x, y, str(text))
        elif align == 'center':
            c.drawCentredString(x, y, str(text))
        else:
            c.drawString(x, y, str(text))

    y = H - M
    # Header bar
    c.setFillColor(GREEN)
    c.rect(0, H - 80, W, 80, fill=1, stroke=0)
    txt('RIDGELINE PROPERTY CARE', M, H - 30, 'Helvetica-Bold', 18, HexColor('#ffffff'))
    txt('TAX INVOICE', W - M, H - 30, 'Helvetica-Bold', 18, HexColor('#ffffff'), 'right')
    txt('620 Merrylands Road, Greystanes NSW 2145', M, H - 52, 'Helvetica', 11, HexColor('#ccffcc'))
    txt(f"Quote: {q.get('quote_number','')}", W - M, H - 52, 'Helvetica', 11, HexColor('#ccffcc'), 'right')
    issued = q.get('created_at','')[:10]
    txt(f"Date: {issued}", W - M, H - 65, 'Helvetica', 10, HexColor('#ccffcc'), 'right')

    y = H - 100

    # Bill to
    txt('Bill To:', M, y, 'Helvetica-Bold', 10, GREY)
    y -= 14
    txt(q.get('customer_name', ''), M, y, 'Helvetica-Bold', 12, DARK)
    y -= 13
    txt(q.get('address', ''), M, y, 'Helvetica', 10, GREY)
    y -= 11
    txt(q.get('mobile', ''), M, y, 'Helvetica', 10, GREY)

    y -= 24
    # Line
    c.setStrokeColor(GREEN); c.setLineWidth(1)
    c.line(M, y, W - M, y)
    y -= 16

    # Table header
    c.setFillColor(HexColor('#f0f7f0'))
    c.rect(M, y - 4, W - 2*M, 18, fill=1, stroke=0)
    txt('Item', M + 4, y + 2, 'Helvetica-Bold', 10, DARK)
    txt('Qty', W - 160, y + 2, 'Helvetica-Bold', 10, DARK)
    txt('Unit Price', W - 110, y + 2, 'Helvetica-Bold', 10, DARK)
    txt('Amount', W - M - 4, y + 2, 'Helvetica-Bold', 10, DARK, 'right')
    y -= 20

    subtotal = 0
    # Standard items
    for item in q.get('items', []):
        name  = item.get('name', '')
        qty   = int(item.get('qty', 0))
        price = float(item.get('unit_price', 0))
        total = qty * price
        subtotal += total
        txt(name, M + 4, y, 'Helvetica', 10, DARK)
        txt(str(qty), W - 160, y, 'Helvetica', 10, DARK)
        txt(f'${price:.2f}', W - 110, y, 'Helvetica', 10, DARK)
        txt(f'${total:.2f}', W - M - 4, y, 'Helvetica', 10, DARK, 'right')
        y -= 16
        c.setStrokeColor(HexColor('#eeeeee')); c.setLineWidth(0.5)
        c.line(M, y + 4, W - M, y + 4)

    # Custom items
    for item in q.get('custom_items', []):
        desc   = item.get('description', '')
        amount = float(item.get('amount', 0))
        subtotal += amount
        txt(desc, M + 4, y, 'Helvetica', 10, DARK)
        txt('1', W - 160, y, 'Helvetica', 10, DARK)
        txt(f'${amount:.2f}', W - 110, y, 'Helvetica', 10, DARK)
        txt(f'${amount:.2f}', W - M - 4, y, 'Helvetica', 10, DARK, 'right')
        y -= 16
        c.setStrokeColor(HexColor('#eeeeee')); c.setLineWidth(0.5)
        c.line(M, y + 4, W - M, y + 4)

    # Collection fee
    cf = float(q.get('collection_fee', 0))
    if cf:
        subtotal += cf
        km = q.get('distance_km', 0)
        txt(f'Collection Fee ({km} km)', M + 4, y, 'Helvetica', 10, DARK)
        txt('1', W - 160, y, 'Helvetica', 10, DARK)
        txt(f'${cf:.2f}', W - 110, y, 'Helvetica', 10, DARK)
        txt(f'${cf:.2f}', W - M - 4, y, 'Helvetica', 10, DARK, 'right')
        y -= 16

    y -= 10
    c.setStrokeColor(GREEN); c.setLineWidth(1.5)
    c.line(W - 200, y, W - M, y)
    y -= 16

    txt('TOTAL', W - 200, y, 'Helvetica-Bold', 12, DARK)
    txt(f'${subtotal:.2f}', W - M - 4, y, 'Helvetica-Bold', 14, GREEN, 'right')

    # Payment method
    pm = q.get('payment_method', '')
    if pm:
        y -= 30
        txt(f'Payment Method: {pm}', M, y, 'Helvetica', 10, GREY)

    # Notes
    notes = q.get('notes', '')
    if notes:
        y -= 20
        txt('Notes:', M, y, 'Helvetica-Bold', 10, GREY)
        y -= 13
        txt(notes, M, y, 'Helvetica', 10, GREY)

    # Footer
    c.setFillColor(HexColor('#f5f5f5'))
    c.rect(0, 0, W, 50, fill=1, stroke=0)
    txt('Thank you for choosing Ridgeline Property Care', W/2, 30,
        'Helvetica-Bold', 10, GREEN, 'center')
    txt(f'{BUSINESS_PHONE}  |  {BASE_ADDRESS}', W/2, 16,
        'Helvetica', 9, GREY, 'center')

    c.save()
    buf.seek(0)
    return buf

@app.route('/api/quotes/<qid>/invoice')
@login_required
def api_invoice_pdf(qid):
    quotes = load_json(QUOTES_FILE)
    q = next((x for x in quotes if x['id'] == qid), None)
    if not q:
        return ('Not found', 404)
    buf = _build_invoice_pdf(q)
    qnum = q.get('quote_number', qid)
    return Response(buf, mimetype='application/pdf',
                    headers={'Content-Disposition': f'inline; filename=Invoice_{qnum}.pdf'})

@app.route('/api/quotes/<qid>/send-invoice', methods=['POST'])
@login_required
def api_send_invoice(qid):
    quotes = load_json(QUOTES_FILE)
    q = next((x for x in quotes if x['id'] == qid), None)
    if not q:
        return jsonify({'error': 'Quote not found'}), 404
    data      = request.get_json() or {}
    recipient = (data.get('email') or q.get('email') or '').strip()
    qnum  = q.get('quote_number', qid)
    total = _num(q.get('total'))
    body  = (f"Hi {q.get('customer_name','')},\n\n"
             f"Please find your invoice attached.\n\n"
             f"Quote: {qnum}\n"
             f"Address: {q.get('address','')}\n"
             f"Total: ${total:.2f}\n\n"
             f"Thank you for choosing Ridgeline Property Care!\n"
             f"{BUSINESS_PHONE}")
    try:
        pdf = _build_invoice_pdf(q).read()
        return jsonify(mailer.send(recipient, f'Invoice {qnum} — Ridgeline Property Care', body,
                                   attachments=[(f'Invoice_{qnum}.pdf', pdf, 'application/pdf')],
                                   kind='quote invoice'))
    except MailError as e:
        return jsonify({'error': str(e)}), 400

# ── KM fee API ────────────────────────────────────────────────────────────────
@app.route('/api/collection-fee')
@login_required
def api_collection_fee():
    try:
        km = float(request.args.get('km', 0))
        return jsonify({'fee': collection_fee_for_km(km), 'km': km})
    except:
        return jsonify({'fee': 0, 'km': 0})

# ── Expense APIs ──────────────────────────────────────────────────────────────
@app.route('/api/expenses', methods=['GET'])
@login_required
def api_get_expenses():
    return jsonify(load_json(EXPENSES_FILE))

@app.route('/api/expenses', methods=['POST'])
@login_required
def api_create_expense():
    ensure_dirs()
    data = request.get_json() or {}
    try:
        amount = float(str(data.get('amount', '')).replace('$', '').replace(',', '').strip())
    except (TypeError, ValueError):
        return jsonify({'error': 'Amount must be a number'}), 400
    data['amount'] = amount
    expenses = load_json(EXPENSES_FILE)
    exp = {
        'id':          str(uuid.uuid4()),
        'created_at':  sydney_now().isoformat(),
        'date':        data.get('date', sydney_now().strftime('%Y-%m-%d')),
        'category':    data.get('category',''),
        'description': data.get('description',''),
        'amount':      float(data.get('amount', 0)),
    }
    expenses.insert(0, exp)
    save_json(EXPENSES_FILE, expenses)
    return jsonify(exp), 201

@app.route('/api/expenses/<eid>', methods=['DELETE'])
@login_required
def api_delete_expense(eid):
    expenses = load_json(EXPENSES_FILE)
    expenses = [e for e in expenses if e['id'] != eid]
    save_json(EXPENSES_FILE, expenses)
    return jsonify({'ok': True})

# ── Schedule API ─────────────────────────────────────────────────────────────
@app.route('/api/schedule')
@login_required
def api_schedule():
    date = request.args.get('date')
    truck_id = request.args.get('truck')
    quotes = load_json(QUOTES_FILE)
    result = [q for q in quotes if q.get('scheduled_date') == date]
    if truck_id:
        result = [q for q in result if q.get('truck_id') == truck_id]
    result.sort(key=lambda x: x.get('route_order', 999))
    return jsonify(result)

@app.route('/api/schedule/month')
@login_required
def api_schedule_month():
    """Return count of scheduled jobs per day for a given month (YYYY-MM)."""
    month = request.args.get('month', sydney_now().strftime('%Y-%m'))
    quotes = load_json(QUOTES_FILE)
    counts = {}
    for q in quotes:
        d = q.get('scheduled_date','')
        if d and d.startswith(month):
            counts[d] = counts.get(d, 0) + 1
    return jsonify(counts)

# ── Truck APIs ────────────────────────────────────────────────────────────────
DEFAULT_TRUCKS = [
    {'id': 'truck-1', 'name': 'Truck 1', 'color': '#3d8b3d'},
    {'id': 'truck-2', 'name': 'Truck 2', 'color': '#1565c0'},
]

@app.route('/api/trucks', methods=['GET'])
@login_required
def api_get_trucks():
    trucks = load_json(TRUCKS_FILE)
    if not trucks:
        trucks = DEFAULT_TRUCKS
        save_json(TRUCKS_FILE, trucks)
    return jsonify(trucks)

@app.route('/api/trucks', methods=['POST'])
@login_required
def api_create_truck():
    ensure_dirs()
    data   = request.get_json()
    trucks = load_json(TRUCKS_FILE) or DEFAULT_TRUCKS
    truck  = {
        'id':    str(uuid.uuid4()),
        'name':  data.get('name', 'New Truck'),
        'color': data.get('color', '#888888'),
    }
    trucks.append(truck)
    save_json(TRUCKS_FILE, trucks)
    return jsonify(truck), 201

@app.route('/api/trucks/<tid>', methods=['PUT'])
@login_required
def api_update_truck(tid):
    trucks = load_json(TRUCKS_FILE) or DEFAULT_TRUCKS
    idx = next((i for i,t in enumerate(trucks) if t['id']==tid), None)
    if idx is None: return ('Not found', 404)
    trucks[idx].update(request.get_json())
    save_json(TRUCKS_FILE, trucks)
    return jsonify(trucks[idx])

@app.route('/api/trucks/<tid>', methods=['DELETE'])
@login_required
def api_delete_truck(tid):
    trucks = load_json(TRUCKS_FILE) or DEFAULT_TRUCKS
    trucks = [t for t in trucks if t['id'] != tid]
    save_json(TRUCKS_FILE, trucks)
    return jsonify({'ok': True})

# ── Dashboard stats API ───────────────────────────────────────────────────────
@app.route('/api/stats')
@login_required
def api_stats():
    quotes   = load_json(QUOTES_FILE)
    expenses = load_json(EXPENSES_FILE)
    now = sydney_now()
    this_month = now.strftime('%Y-%m')
    mq = [q for q in quotes if q.get('created_at','').startswith(this_month)]
    me = [e for e in expenses if e.get('date','').startswith(this_month)]
    return jsonify({
        'total_quotes':    len(quotes),
        'month_quotes':    len(mq),
        'month_revenue':   sum(q.get('total',0) for q in mq),
        'month_expenses':  sum(e.get('amount',0) for e in me),
        'pending_quotes':  sum(1 for q in quotes if q.get('status')=='pending'),
        'accepted_quotes': sum(1 for q in quotes if q.get('status')=='accepted'),
    })

# ── Cleaning KPIs API ─────────────────────────────────────────────────────────
@app.route('/api/cleaning-kpis')
@login_required
def api_cleaning_kpis():
    from collections import Counter
    checklists = load_json(CHECKLISTS_FILE)
    arrivals   = load_json(ARRIVALS_FILE)
    employees  = load_json(EMPLOYEES_FILE)
    templates  = get_templates()          # {site_id: {has_kitchen, ...}}

    # Build arrival lookup: (employee_id, site_id, date_str) -> arrived_at ISO string
    arr_map = {}
    for a in arrivals:
        date = _arrival_shift_date(a)
        key  = (a.get('employee_id',''), a.get('site_id',''), date)
        if key not in arr_map:
            arr_map[key] = a.get('arrived_at','')

    durations_kitchen    = []
    durations_no_kitchen = []
    emp_data = {}  # employee_id -> {durations:[], days:[]}

    for cl in checklists:
        sub_at = cl.get('submitted_at','') or cl.get('date','')
        eid    = cl.get('employee_id','')
        sid    = cl.get('site_id','')
        if not sub_at or not eid or not sid:
            continue

        date = cl.get('date') or sub_at[:10]
        try:
            sub_dt = datetime.fromisoformat(sub_at)
            dow    = sub_dt.strftime('%A')
        except Exception:
            dow = None

        if eid not in emp_data:
            emp_data[eid] = {'durations': [], 'days': []}
        if dow:
            emp_data[eid]['days'].append(dow)

        arr_at = arr_map.get((eid, sid, date))
        if arr_at:
            try:
                arr_dt = datetime.fromisoformat(arr_at)
                mins   = (sub_dt - arr_dt).total_seconds() / 60
                if 1 <= mins <= 480:   # sanity: 1 min to 8 hrs
                    emp_data[eid]['durations'].append(mins)
                    has_k = templates.get(sid, {}).get('has_kitchen', False)
                    if has_k:
                        durations_kitchen.append(mins)
                    else:
                        durations_no_kitchen.append(mins)
            except Exception:
                pass

    emp_map = {e['id']: e['name'] for e in employees}
    emp_kpis = []
    for eid, data in emp_data.items():
        name = emp_map.get(eid, 'Unknown')
        avg  = round(sum(data['durations']) / len(data['durations'])) if data['durations'] else None
        day_counts = Counter(data['days'])
        all_days_ordered = ['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday']
        day_breakdown = {d: day_counts.get(d, 0) for d in all_days_ordered}
        top_days = [d for d, _ in day_counts.most_common(3)]
        emp_kpis.append({
            'id':            eid,
            'name':          name,
            'avg_mins':      avg,
            'total':         len(data['days']),
            'top_days':      top_days,
            'day_breakdown': day_breakdown,
        })
    emp_kpis.sort(key=lambda x: x['total'], reverse=True)

    return jsonify({
        'total_sites_cleaned':  len(checklists),
        'week_sites_cleaned':   sum(1 for c in checklists if (c.get('date') or '') >= _this_week_dates()['mon']),
        'avg_mins_kitchen':     round(sum(durations_kitchen)    / len(durations_kitchen))    if durations_kitchen    else None,
        'avg_mins_no_kitchen':  round(sum(durations_no_kitchen) / len(durations_no_kitchen)) if durations_no_kitchen else None,
        'employees':            emp_kpis,
    })

# ── Revenue Summary API ───────────────────────────────────────────────────────
@app.route('/api/revenue-summary')
@login_required
def api_revenue_summary():
    from datetime import timedelta
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except: scfg = {}
    templates   = get_templates()
    checklists  = load_json(CHECKLISTS_FILE)

    # Build per-site revenue model
    weekly_contracted = weekly_labor_contracted = 0.0
    site_rev_map = {}
    sites_summary = []

    for sid, t in templates.items():
        sc       = scfg.get(sid, {})
        stype    = sc.get('site_type', 'restaurant')
        has_k    = sc.get('has_kitchen', t.get('has_kitchen', False))
        w_rev, w_lab, days = site_weekly_figures(sc, t)
        is_adhoc = bool(sc.get('is_adhoc'))

        pv_rev = w_rev / days
        pv_lab = w_lab / days

        # Adhoc (once-off) jobs are not recurring income: they only count once the clean is done
        if not is_adhoc:
            weekly_contracted       += w_rev
            weekly_labor_contracted += w_lab

        entry = {
            'id': sid, 'name': sc.get('name', t['name']),
            'site_type': stype, 'has_kitchen': has_k, 'is_adhoc': is_adhoc,
            'days_per_week': days,
            'weekly_revenue': round(w_rev, 2),
            'weekly_labor':   round(w_lab, 2),
            'weekly_profit':  round(w_rev - w_lab, 2),
            'per_visit_revenue': round(pv_rev, 2),
            'per_visit_labor':   round(pv_lab, 2),
        }
        site_rev_map[sid] = entry
        sites_summary.append(entry)

    # Actual revenue/labor from completed checklists this week + this month
    now         = sydney_now()
    week_start  = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    quarter_start = month_start.replace(month=((now.month - 1) // 3) * 3 + 1)
    year_start  = month_start.replace(month=1)
    wa = ma = wl = ml = 0.0
    # Longer periods for the dashboard toggles: revenue, labour, cleans
    per = {k: {'rev': 0.0, 'lab': 0.0, 'cleans': 0} for k in ('month', 'quarter', 'year', 'all')}
    starts = {'month': month_start, 'quarter': quarter_start, 'year': year_start, 'all': None}
    first_activity = []

    for cl in checklists:
        raw = cl.get('date') or cl.get('submitted_at') or ''   # shift date: an overnight clean counts on the night it started
        if not raw: continue
        try:
            sub_dt = datetime.fromisoformat(raw.replace('Z', ''))
            if sub_dt.tzinfo is None: sub_dt = sub_dt.replace(tzinfo=SYDNEY_TZ)
        except: continue
        srv = site_rev_map.get(cl.get('site_id', ''))
        if not srv: continue
        if sub_dt >= week_start:
            wa += srv['per_visit_revenue']; wl += srv['per_visit_labor']
        if sub_dt >= month_start:
            ma += srv['per_visit_revenue']; ml += srv['per_visit_labor']
        first_activity.append(sub_dt.date().isoformat())
        for k, st in starts.items():
            if st is None or sub_dt >= st:
                per[k]['rev'] += srv['per_visit_revenue']; per[k]['lab'] += srv['per_visit_labor']; per[k]['cleans'] += 1

    # Add PAID invoices to actual revenue
    def _inv_total(inv):
        try:
            items = inv.get('line_items', [])
            sub   = sum(float(i.get('total', 0)) for i in items)
            disc  = float(inv.get('discount', 0))
            gstr  = float(inv.get('gst_rate', 0))
            after = sub - disc
            return after + (after * gstr / 100)
        except:
            return 0.0

    try:
        for inv in _load_invoices().values():
            if inv.get('status') != 'paid': continue
            d_str = inv.get('date', '')
            if not d_str: continue
            try:
                inv_dt = datetime.fromisoformat(d_str + 'T00:00:00').replace(tzinfo=SYDNEY_TZ)
            except: continue
            total = _inv_total(inv)
            if inv_dt >= week_start:  wa += total
            if inv_dt >= month_start: ma += total
            first_activity.append(d_str)
            for k, st in starts.items():
                if st is None or inv_dt >= st:
                    per[k]['rev'] += total
    except Exception:
        pass  # invoices.json missing or malformed — skip gracefully

    return jsonify({
        'weekly_contracted':        round(weekly_contracted, 2),
        'weekly_labor_contracted':  round(weekly_labor_contracted, 2),
        'weekly_profit_contracted': round(weekly_contracted - weekly_labor_contracted, 2),
        'month_contracted':         round(weekly_contracted * 52 / 12, 2),
        'week_actual_revenue':      round(wa, 2),
        'week_actual_labor':        round(wl, 2),
        'week_actual_profit':       round(wa - wl, 2),
        'month_actual_revenue':     round(ma, 2),
        'month_actual_labor':       round(ml, 2),
        'month_actual_profit':      round(ma - ml, 2),
        # Dashboard period toggles (revenue = cleans + paid invoices; labour = cleaner pay for those cleans)
        'periods': {k: {'revenue': round(v['rev'], 2), 'labor': round(v['lab'], 2), 'cleans': v['cleans'],
                        'start': starts[k].date().isoformat() if starts[k] else ''}
                    for k, v in per.items()},
        'first_activity_date': min(first_activity) if first_activity else '',
        'sites': sites_summary,
    })

# ── Checklist Templates ───────────────────────────────────────────────────────
_DAILY_COMMON = [
    {'name': 'Tables, Chairs and Sofas', 'tasks': [
        'Tables, chairs and sofas wiped',
        'All corners wiped',
        'All stone benches including front counter and condiment bar wiped',
    ]},
    {'name': 'Bins', 'tasks': [
        'Bin housing wiped all sides',
        'Bin doors wiped all sides',
        'Bin washed when needed',
    ]},
    {'name': 'Toilets, Customer and Crew', 'tasks': [
        'Doors wiped both sides',
        'Wall tiles wiped',
        'Wooden walls wiped',
        'Sinks and under sinks wiped',
        'Toilet scrubbed and bowl wiped',
        'Brush and squeegee toilet mirrors',
        'Soap holder filled and wiped',
        'Toilet paper holder filled and wiped',
    ]},
]
_CARPARK = {'name': 'Carpark', 'tasks': [
    'All rubbish removed',
    'All bins wiped all sides including mouth spout',
    'All menu boards and directional signs wiped down',
    'Spider webs cleaned',
    'Drive-through scrubbed',
    'Carpark spills washed',
]}
_STAINLESS = {'name': 'Stainless Steel', 'tasks': [
    'Buffer used on all store stainless',
    'All toilet stainless buffed including door jambs',
    'All stainless legs buffed',
]}
_WALLS = {'name': 'Walls', 'tasks': [
    'All walls wiped, especially the bottom part',
    'Drive-through wall wiped',
]}
_WINDOWS = {'name': 'Windows', 'tasks': [
    'All windows cleaned both sides',
    'All window sills wiped with a cloth',
    'Toy display glass cleaned',
]}

SITES_FILE        = os.path.join(DATA_DIR, 'sites.json')
ARRIVALS_FILE     = os.path.join(DATA_DIR, 'arrivals.json')
CLIENTS_FILE      = os.path.join(DATA_DIR, 'clients.json')
SITES_CONFIG_FILE = os.path.join(DATA_DIR, 'sites_config.json')
LOCATIONS_FILE    = os.path.join(DATA_DIR, 'locations.json')
CLIENT_LOGOS_DIR  = os.path.join(DATA_DIR, 'photos', 'client_logos')

PROOF_PHOTOS_STANDARD = [
    {'key': 'dining_in',  'label': 'Dining Area Inside'},
    {'key': 'bathroom',   'label': 'Bathroom'},
    {'key': 'dining_out', 'label': 'Dining Area Outside'},
]
PROOF_PHOTOS_KITCHEN = PROOF_PHOTOS_STANDARD + [
    {'key': 'floors',     'label': 'Floors'},
    {'key': 'equipment',  'label': 'Behind Equipment'},
]

def _int_or(v, default):
    try:    return max(0, min(20, int(v)))
    except: return default

def residential_proof_photos(t):
    """Dynamic proof photo list for residential sites: 1 per bedroom, kitchen, oven, 1 per bathroom, living room."""
    beds  = _int_or(t.get('num_rooms'), 1) or 1
    baths = _int_or(t.get('num_bathrooms'), 1) or 1
    photos = [{'key': f'bedroom_{i}', 'label': f'Bedroom {i}'} for i in range(1, beds + 1)]
    if t.get('has_kitchen', True):
        photos += [{'key': 'kitchen', 'label': 'Kitchen'},
                   {'key': 'oven',    'label': 'Oven (inside)'}]
    photos += [{'key': f'bathroom_{i}', 'label': f'Bathroom {i}'} for i in range(1, baths + 1)]
    photos.append({'key': 'living_room', 'label': 'Living Room'})
    return photos

def proof_photos_for(t):
    if t.get('site_type') == 'residential':
        return residential_proof_photos(t)
    return PROOF_PHOTOS_KITCHEN if t.get('has_kitchen') else PROOF_PHOTOS_STANDARD

_RESIDENTIAL_EOL_SECTIONS = [
    {'name': 'General / Throughout', 'tasks': [
        'Remove all rubbish and personal belongings',
        'Clean all walls — remove marks and scuffs',
        'Wipe all skirting boards',
        'Clean light switches and power points',
        'Wipe door frames, handles and hinges',
        'Clean all interior doors (both sides)',
        'Dust and clean light fittings / ceiling fans (all blades)',
        'Clean air conditioning filters and vents',
        'Remove cobwebs from all ceilings and corners',
        'Clean all windows — inside and outside (frames, tracks, sills)',
        'Wipe fly screens',
        'Vacuum and mop all hard floors',
        'Steam clean / vacuum all carpeted areas',
    ]},
    {'name': 'Kitchen', 'tasks': [
        'Clean oven inside (racks, walls, door glass) and outside',
        'Clean rangehood / exhaust — including filter (degrease)',
        'Clean cooktop / stovetop (all burners and surfaces)',
        'Clean microwave inside and outside',
        'Clean dishwasher (filter, door seals, interior)',
        'Wipe down all cabinets — inside and outside, including handles',
        'Clean benchtops and splashback tiles / surface',
        'Clean sink and taps (descale if needed)',
        'Wipe down refrigerator space / clean behind',
    ]},
    {'name': 'Bathrooms', 'tasks': [
        'Scrub and descale toilet — bowl, seat, lid, behind and base',
        'Clean shower / bath — tiles, grout, screen / curtain, taps, showerhead (descale)',
        'Clean vanity, sink and taps',
        'Polish mirrors',
        'Clean exhaust fan cover',
        'Wipe towel rails and toilet roll holder',
        'Mop floor and clean grout lines',
    ]},
    {'name': 'Laundry', 'tasks': [
        'Clean laundry tub and taps',
        'Wipe cabinets inside and outside',
        'Clean behind and under washing machine space',
        'Mop floor and wipe walls',
    ]},
    {'name': 'Bedrooms (per room)', 'tasks': [
        'Clean wardrobes — inside shelves, rails, drawers, inside doors and outside',
        'Wipe window sills and tracks',
        'Clean blinds / wipe curtain rails',
        'Dust ceiling fan / light fitting',
        'Vacuum carpet or mop hard floor',
    ]},
    {'name': 'Living / Dining Areas', 'tasks': [
        'Wipe all surfaces, shelving and entertainment units',
        'Clean windows and sliding door tracks',
        'Vacuum carpet or mop hard floor',
        'Wipe skirting boards and door frames',
    ]},
    {'name': 'Garage / Carport', 'tasks': [
        'Remove all items and rubbish',
        'Sweep and clean garage floor',
        'Wipe down walls and benches',
        'Clean garage door tracks',
    ]},
    {'name': 'Outdoor / Exterior', 'tasks': [
        'Sweep patio / balcony / alfresco',
        'Clean outdoor windows and fly screens',
        'Remove rubbish from outdoor areas',
        'Weed and tidy garden beds (if applicable)',
    ]},
]

_BASE_TEMPLATES = {
    'cambridge': {
        'name': "Cambridge Gardens McDonald's",
        'has_kitchen': True,
        'daily_sections': _DAILY_COMMON + [
            {'name': 'Dining and Patio', 'tasks': [
                'All corners swept',
                'Chairs moved and under swept',
                'All baseboards mopped',
                'Dining floor mopped',
                'Under all sofas and chairs mopped',
                'All door frames wiped',
                'Playlands cleaned',
                'Patio mopped',
            ]},
            _WINDOWS, _WALLS, _STAINLESS, _CARPARK,
            {'name': 'Corral', 'tasks': [
                'All rubbish removed',
                'Corral washed',
            ]},
            {'name': 'Kitchen Floor', 'tasks': [
                'All floors swept including under equipment',
                'Behind trolleys and fridges swept and mopped',
                'All main areas scrubbed including back corridor',
                'All drains washed',
            ]},
        ],
        'weekly_items': [
            {'task': 'Dining and patio floor scrubbed, including toilets',              'days': ['sun']},
            {'task': 'Windows cleaned to very top and behind playland equipment',       'days': ['mon','thu']},
            {'task': 'Corral scrubbed with hot water and degreaser',                   'days': ['sun','tue','thu','sat']},
            {'task': 'Crew room and crew toilets scrubbed',                             'days': ['wed']},
            {'task': 'All toilets fully bleached including crew toilets',               'days': ['wed']},
            {'task': 'Grills pulled',                                                   'days': ['sun','wed']},
            {'task': 'Vats pulled',                                                     'days': ['mon','thu']},
            {'task': 'All beverage cell machines pulled',                               'days': ['tue','fri']},
            {'task': 'All kitchen baseboards detailed with power pad or other means',   'days': ['sat']},
        ],
    },
    'blaxland': {
        'name': "Blaxland McDonald's",
        'has_kitchen': False,
        'daily_sections': _DAILY_COMMON + [
            {'name': 'Dining and Patio', 'tasks': [
                'All corners swept',
                'Chairs moved and under swept',
                'All baseboards mopped',
                'Dining floor mopped',
                'Under all sofas and chairs mopped',
                'All door frames wiped',
                'Patio mopped',
            ]},
            _WINDOWS, _WALLS, _STAINLESS, _CARPARK,
        ],
        'weekly_items': [
            {'task': 'Dining and patio floor scrubbed, including toilets',        'days': ['sun']},
            {'task': 'Windows cleaned to very top and behind playland equipment', 'days': ['mon','thu']},
            {'task': 'Crew room and crew toilets scrubbed',                       'days': ['wed']},
            {'task': 'All toilets fully bleached including crew toilets',         'days': ['wed']},
        ],
    },
}

# Day abbreviation used in templates ('sun','mon',…)
_DAY_NAMES = ['mon','tue','wed','thu','fri','sat','sun']  # weekday() 0=Mon…6=Sun

def _today_day_abbr():
    return _DAY_NAMES[sydney_now().weekday()]

def _site_runs_on(sc, cfg, day_abbr, date_str):
    """
    Is this site scheduled on the given day?
    Recurring sites follow their Active Days. Adhoc (once-off) sites appear ONLY on their job date.
    """
    if not cfg.get('enabled', True):
        return False
    if sc.get('is_adhoc'):
        return bool(sc.get('adhoc_date')) and sc.get('adhoc_date') == date_str
    return day_abbr in cfg.get('assigned_days', _DAY_NAMES)

def _this_week_dates():
    """{'mon': '2026-11-23', ...} for the current Sydney week (Mon–Sun)."""
    from datetime import timedelta
    today = sydney_now().date()
    monday = today - timedelta(days=today.weekday())
    return {d: (monday + timedelta(days=i)).isoformat() for i, d in enumerate(_DAY_NAMES)}

# ── Shift times (incl. overnight shifts, e.g. 11:30 pm → 6:00 am) ─────────────
# An overnight shift belongs to the night it STARTS: ticking "Mon" means the
# Monday-night shift that finishes Tuesday morning. Its checklist is dated Monday.
OVERNIGHT_GRACE_HOURS = 4      # keep last night's store on staff phones this long after finish
OVERNIGHT_LATEST_HOUR = 12     # …but never past midday

def _hm(value):
    """'23:30' -> (23, 30); anything invalid -> None."""
    try:
        h, m = map(int, str(value).strip().split(':')[:2])
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except Exception:
        pass
    return None

def _clean_time(value):
    hm = _hm(value)
    return f'{hm[0]:02d}:{hm[1]:02d}' if hm else ''

def _is_overnight(sc):
    st, fn = _hm(sc.get('start_time', '')), _hm(sc.get('finish_time', ''))
    return bool(st and fn and fn < st)

def _shift_times(sc):
    """Fields every site payload carries about its times."""
    return {
        'start_time':  sc.get('start_time', ''),
        'finish_time': sc.get('finish_time', ''),
        'overnight':   _is_overnight(sc),
    }

def _shift_start_dt(sc, shift_date):
    """Scheduled start as a Sydney datetime on the shift's date (None if no start time)."""
    hm = _hm(sc.get('start_time', ''))
    if not hm: return None
    d = datetime.fromisoformat(str(shift_date)[:10])
    return d.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0, tzinfo=SYDNEY_TZ)

def _overnight_still_running(sc, now):
    """Is last night's overnight shift still on (or only just finished)?"""
    from datetime import timedelta
    fn = _hm(sc.get('finish_time', ''))
    if not fn: return False
    until  = now.replace(hour=fn[0], minute=fn[1], second=0, microsecond=0) + timedelta(hours=OVERNIGHT_GRACE_HOURS)
    latest = now.replace(hour=OVERNIGHT_LATEST_HOUR, minute=0, second=0, microsecond=0)
    return now < min(until, latest)

def _in_shift(sc, shift_date, when_iso):
    """Could a record at this time belong to this shift? An overnight shift's arrival or
    checklist can't come from hours before it starts (e.g. last night's clean finishing at 7 am)."""
    from datetime import timedelta
    if not _is_overnight(sc):
        return True
    start = _shift_start_dt(sc, shift_date)
    try:
        t = datetime.fromisoformat(str(when_iso).replace('Z', ''))
        if t.tzinfo is None: t = t.replace(tzinfo=SYDNEY_TZ)
    except Exception:
        return True
    return start is None or t >= start - timedelta(hours=4)

def _arrival_shift_date(a):
    return a.get('shift_date') or (a.get('arrived_at') or '')[:10]

def _sites_in_view(now=None):
    """
    Sites the crew should see right now, each tied to its shift date
    = today's scheduled sites + last night's overnight sites that are still running.
    While last night's shift for a store is still on, tonight's shift for the same
    store is held back so staff never see the same store twice.
    """
    from datetime import timedelta
    now   = now or sydney_now()
    today = now.date()
    yday  = today - timedelta(days=1)
    all_cfg = load_all_site_configs()
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except: scfg = {}
    default = {'assigned_days': _DAY_NAMES, 'assigned_employees': [], 'enabled': True}
    ovr = _load_overrides()
    carried, normal = [], []
    for sid, t in get_templates().items():
        cfg = all_cfg.get(sid, default)
        sc  = scfg.get(sid, {})
        if _is_overnight(sc) and _overnight_still_running(sc, now):
            y_runs, y_crew, _ = _plan_for(sid, sc, cfg, yday.isoformat(), _DAY_NAMES[yday.weekday()], ovr)
            if y_runs:
                carried.append({'sid': sid, 't': t, 'cfg': cfg, 'sc': sc, 'carried': True, 'crew': y_crew,
                                'shift_date': yday.isoformat(), 'shift_day': _DAY_NAMES[yday.weekday()]})
                continue
        runs, crew, _ = _plan_for(sid, sc, cfg, today.isoformat(), _DAY_NAMES[today.weekday()], ovr)
        if runs:
            normal.append({'sid': sid, 't': t, 'cfg': cfg, 'sc': sc, 'carried': False, 'crew': crew,
                           'shift_date': today.isoformat(), 'shift_day': _DAY_NAMES[today.weekday()]})
    return carried + normal

_templates_cache = None
_templates_mtime  = 0

def get_templates():
    """Return all site templates, cached by file mtime so disk is only read when the file changes."""
    global _templates_cache, _templates_mtime
    # Key on nanosecond mtime + size + inode so back-to-back saves are never missed
    try:
        st = os.stat(SITES_CONFIG_FILE)
        mtime = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        mtime = 0
    if _templates_cache is not None and mtime == _templates_mtime:
        return _templates_cache

    try:
        with open(SITES_CONFIG_FILE) as f:
            scfg = json.load(f)
    except:
        scfg = {}

    result = {}
    # Start with base templates, applying any stored name/kitchen overrides
    for sid, t in _BASE_TEMPLATES.items():
        result[sid] = dict(t)
        if sid in scfg:
            result[sid]['name']        = scfg[sid].get('name',       t['name'])
            result[sid]['has_kitchen'] = scfg[sid].get('has_kitchen', t['has_kitchen'])

    # Add user-created sites (inherit tasks from matching base template)
    for sid, cfg in scfg.items():
        if sid not in _BASE_TEMPLATES:
            stype = cfg.get('site_type', 'restaurant')
            if stype == 'residential':
                result[sid] = {
                    'name':           cfg['name'],
                    'has_kitchen':    cfg.get('has_kitchen', True),
                    'daily_sections': _RESIDENTIAL_EOL_SECTIONS,
                    'weekly_items':   [],
                    'site_type':      'residential',
                    'num_rooms':      cfg.get('num_rooms', ''),
                    'num_bathrooms':  cfg.get('num_bathrooms', ''),
                }
            else:
                src = _BASE_TEMPLATES['cambridge'] if cfg.get('has_kitchen') else _BASE_TEMPLATES['blaxland']
                result[sid] = {
                    'name':           cfg['name'],
                    'has_kitchen':    cfg.get('has_kitchen', False),
                    'daily_sections': src['daily_sections'],
                    'weekly_items':   src['weekly_items'],
                }

    _templates_cache = result
    _templates_mtime  = mtime
    return result

# ── Employee auth ─────────────────────────────────────────────────────────────
def employee_or_admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('employee_id') and not session.get('logged_in'):
            return redirect(url_for('checklist_login'))
        return f(*args, **kwargs)
    return decorated

# ── Employees routes ──────────────────────────────────────────────────────────
@app.route('/employees')
@login_required
def employees_page():
    return render_template('employees.html', page_title='Staff', initial_tab='employees')

@app.route('/roster')
@login_required
def roster_page():
    """Weekly roster: stores down the side, nights across, crew in each cell."""
    return render_template('roster.html')

@app.route('/sites')
@login_required
def sites_page():
    """Stores: times, nights, pricing and crew — its own page (was a tab under Employees)."""
    return render_template('employees.html', page_title='Sites', initial_tab='sites')

@app.route('/monitor')
@login_required
def monitor_page():
    return render_template('monitor.html', google_maps_key=GOOGLE_MAPS)

# ── Checklist routes ──────────────────────────────────────────────────────────
@app.route('/checklist/login', methods=['GET','POST'])
def checklist_login():
    if request.method == 'POST':
        ct = request.content_type or ''
        if 'application/json' in ct:
            # Legacy JSON path (kept for any old clients)
            data   = request.get_json(force=True, silent=True) or {}
            emp_id = data.get('id','')
            pin    = str(data.get('pin','')).strip()
            emps   = load_json(EMPLOYEES_FILE)
            emp    = next((e for e in emps if e['id']==emp_id and str(e.get('pin',''))==pin and e.get('active',True)), None)
            if emp:
                session.permanent = True                 # stay signed in on the phone app
                session['employee_id']   = emp['id']
                session['employee_name'] = emp['name']
                return jsonify({'ok': True, 'name': emp['name']})
            return jsonify({'error': 'Wrong PIN'}), 401
        else:
            # Form POST path — no fetch, no JSON, no "Connection error"
            emp_id = request.form.get('id','').strip()
            pin    = str(request.form.get('pin','')).strip()
            emps   = load_json(EMPLOYEES_FILE)
            emp    = next((e for e in emps if e['id']==emp_id and str(e.get('pin',''))==pin and e.get('active',True)), None)
            if emp:
                session.permanent = True                 # stay signed in on the phone app
                session['employee_id']   = emp['id']
                session['employee_name'] = emp['name']
                return redirect(url_for('checklist_home'))
            # Wrong PIN — back to the one staff sign-in screen
            active_emps = [e for e in load_json(EMPLOYEES_FILE) if e.get('active', True)]
            return render_template('staff_login.html', employees=active_emps,
                                   error='Wrong PIN — please try again'), 401
    return redirect(url_for('staff_login', **request.args))

# ── Staff login (separate simple page, form-POST — no JSON/fetch) ─────────────
@app.route('/staff', methods=['GET','POST'])
def staff_login():
    error = ''
    if request.method == 'POST':
        emp_id = request.form.get('emp_id','').strip()
        pin    = request.form.get('pin','').strip()
        emps   = load_json(EMPLOYEES_FILE)
        emp    = next((e for e in emps if e['id']==emp_id and str(e.get('pin',''))==pin and e.get('active',True)), None)
        if emp:
            session.permanent = True                     # stay signed in on the phone app
            session['employee_id']   = emp['id']
            session['employee_name'] = emp['name']
            return redirect(url_for('checklist_home'))
        error = 'Wrong PIN — please try again'
    active_emps = [e for e in load_json(EMPLOYEES_FILE) if e.get('active', True)]
    return render_template('staff_login.html', employees=active_emps, error=error)

# ── Availability roster: each cleaner marks Morning / Day / Night per date ───
AVAILABILITY_FILE = os.path.join(DATA_DIR, 'availability.json')
AVAIL_SLOTS = ('morning', 'day', 'night')
AVAIL_BANDS = {'morning': ('05:00', '11:00'), 'day': ('11:00', '17:00'), 'night': ('17:00', '05:00')}
_avail_lock = threading.Lock()

def _load_availability():
    d = load_json(AVAILABILITY_FILE)
    return d if isinstance(d, dict) else {}

def _avail_date(v):
    """'2027-01-05' -> date, anything else -> None."""
    try:
        return datetime.strptime(str(v or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return None

def _avail_range(args, default_days=14):
    from datetime import timedelta
    today = sydney_now().date()
    start = _avail_date(args.get('from')) or today
    end   = _avail_date(args.get('to')) or (start + timedelta(days=default_days - 1))
    if end < start or (end - start).days > 400:
        end = start + timedelta(days=default_days - 1)
    return start, end

def _avail_who():
    """(employee_id the request is about, is_office). Staff can only ever act on themselves."""
    asked = (request.args.get('emp') or (request.get_json(silent=True) or {}).get('emp') or '').strip()
    if session.get('logged_in'):
        return (asked or session.get('employee_id', '')), True
    return session.get('employee_id', ''), False

def _avail_clean_slots(slots):
    if not isinstance(slots, list):
        return None
    if any(not isinstance(x, str) or x not in AVAIL_SLOTS for x in slots):
        return None
    return [s for s in AVAIL_SLOTS if s in slots]          # fixed order, no duplicates

@app.route('/availability')
@employee_or_admin_required
def availability_page():
    emp_id, office = _avail_who()
    emps = {e['id']: e for e in load_json(EMPLOYEES_FILE)}
    # Office without a specific cleaner chosen -> the whole-team grid
    if office and (request.args.get('team') or not emp_id or emp_id not in emps):
        return render_template('availability_team.html', bands=AVAIL_BANDS)
    if emp_id not in emps:
        return redirect(url_for('staff_login'))
    return render_template('availability.html', emp=emps[emp_id], office=office, bands=AVAIL_BANDS,
                           today=sydney_now().date().isoformat())

@app.route('/api/availability')
def api_availability_get():
    if not session.get('employee_id') and not session.get('logged_in'):
        return jsonify({'error': 'Not signed in'}), 401
    emp_id, _ = _avail_who()
    start, end = _avail_range(request.args, default_days=42)
    if not emp_id:                                   # office with no cleaner picked yet
        return jsonify({'emp': '', 'from': start.isoformat(), 'to': end.isoformat(), 'days': {},
                        'bands': AVAIL_BANDS, 'today': sydney_now().date().isoformat()})
    mine = _load_availability().get(emp_id, {})
    days = {d: v for d, v in mine.items() if start.isoformat() <= d <= end.isoformat()}
    return jsonify({'emp': emp_id, 'from': start.isoformat(), 'to': end.isoformat(), 'days': days,
                    'bands': AVAIL_BANDS, 'today': sydney_now().date().isoformat()})

@app.route('/api/availability', methods=['PUT'])
def api_availability_put():
    """Body: {emp?, days: {'YYYY-MM-DD': ['morning','night'], ...}}  ([] = not available)."""
    from datetime import timedelta
    if not session.get('employee_id') and not session.get('logged_in'):
        return jsonify({'error': 'Not signed in'}), 401
    emp_id, office = _avail_who()
    if not emp_id or emp_id not in {e['id'] for e in load_json(EMPLOYEES_FILE)}:
        return jsonify({'error': 'Unknown cleaner'}), 400
    body  = request.get_json(silent=True) or {}
    days  = body.get('days')
    if not isinstance(days, dict) or not days or len(days) > 120:
        return jsonify({'error': 'Send between 1 and 120 days'}), 400
    today = sydney_now().date()
    clean = {}
    for k, v in days.items():
        d, slots = _avail_date(k), _avail_clean_slots(v)
        if d is None or slots is None:
            return jsonify({'error': f'Bad entry for {k}'}), 400
        if d > today + timedelta(days=400):
            return jsonify({'error': 'That date is too far ahead'}), 400
        if d < today and not office:
            return jsonify({'error': 'Past days can only be changed by the office'}), 403
        clean[d.isoformat()] = slots
    with _avail_lock:
        allav = _load_availability()
        mine  = allav.setdefault(emp_id, {})
        for k, slots in clean.items():
            if slots: mine[k] = slots
            else:     mine.pop(k, None)
        if not mine: allav.pop(emp_id, None)
        save_json(AVAILABILITY_FILE, allav)
    return jsonify({'ok': True, 'saved': len(clean)})

@app.route('/api/availability/team')
@login_required
def api_availability_team():
    start, end = _avail_range(request.args, default_days=14)
    allav = _load_availability()
    emps  = sorted((e for e in load_json(EMPLOYEES_FILE) if e.get('active', True)), key=lambda e: e.get('name', '').lower())
    a, b  = start.isoformat(), end.isoformat()
    return jsonify({
        'from': a, 'to': b, 'today': sydney_now().date().isoformat(), 'bands': AVAIL_BANDS,
        'employees': [{'id': e['id'], 'name': e.get('name', ''),
                       'photo': f"/emp-photos/{e['photo']}" if e.get('photo') else '',
                       'days': {d: v for d, v in allav.get(e['id'], {}).items() if a <= d <= b}} for e in emps],
    })

# ── Roster: weekly pattern + per-date changes, availability clashes, staff notices ──
# A site's weekly pattern (Active Days + crew) is the default. The office can change any single
# date on the roster calendar: swap/add/remove cleaners, take the site off that date, or run it on
# an extra date. Those changes live in roster_overrides.json:  {site_id: {'YYYY-MM-DD': {'crew': [...]} | {'off': True}}}
ROSTER_OVR_FILE = os.path.join(DATA_DIR, 'roster_overrides.json')
NOTICES_FILE    = os.path.join(DATA_DIR, 'notices.json')
_roster_lock    = threading.Lock()
from sms import SMS
sms = SMS(log_path=os.path.join(DATA_DIR, 'sms_log.json'))

def _load_overrides():
    d = load_json(ROSTER_OVR_FILE)
    return d if isinstance(d, dict) else {}

def _plan_for(sid, sc, cfg, date_str, day_abbr, ovr=None):
    """(runs, crew, changed) for one site on one date. crew [] = all staff, ['none'] = nobody needed."""
    if not cfg.get('enabled', True):
        return False, [], False
    o = (ovr if ovr is not None else _load_overrides()).get(sid, {}).get(date_str)
    if o is not None:
        if o.get('off'):
            return False, [], True
        return True, list(o.get('crew', [])), True
    return _site_runs_on(sc, cfg, day_abbr, date_str), list(cfg.get('assigned_employees', [])), False

def _site_band(sc):
    """Which availability slot a shift needs, from its start time (None if no time set)."""
    hm = _hm(sc.get('start_time', ''))
    if not hm: return None
    h = hm[0]
    return 'morning' if 5 <= h < 11 else 'day' if 11 <= h < 17 else 'night'

def _clashes(crew, band, date_str, avail):
    """Crew members who haven't marked themselves available for this shift."""
    if not band: return []
    return [e for e in crew if e != 'none' and band not in avail.get(e, {}).get(date_str, [])]

def _load_notices():
    d = load_json(NOTICES_FILE)
    return d if isinstance(d, list) else []

def _nice_day(date_str):
    try:    return datetime.strptime(date_str, '%Y-%m-%d').strftime('%a %-d %b')
    except Exception: return date_str

def _fmt_shift(sc):
    def f(t):
        hm = _hm(t)
        return f"{(hm[0] % 12) or 12}:{hm[1]:02d} {'pm' if hm[0] >= 12 else 'am'}" if hm else ''
    a, b = f(sc.get('start_time', '')), f(sc.get('finish_time', ''))
    return f'{a}–{b}' if a and b else a

def _notify(emps_by_id, emp_id, kind, site_name, date_str, shift, channels, base_url):
    """Record an in-app notice and (optionally) email / text the cleaner. Never raises."""
    emp   = emps_by_id.get(emp_id) or {}
    first = (emp.get('name') or 'there').split()[0]
    link  = (base_url or '').rstrip('/') + '/my-roster'
    when  = (_nice_day(date_str) + (f', {shift}' if shift else '')) if date_str else ''
    if kind == 'assigned':
        text = f"Hi {first}, you've been rostered on {site_name} — {when}. Please check your roster in the Ridgeline app: {link}"
    elif kind == 'removed':
        text = f"Hi {first}, you're no longer rostered on {site_name} — {_nice_day(date_str)}. Check your roster: {link}"
    elif kind == 'pattern':
        text = f"Hi {first}, you've been added to the regular crew for {site_name}. Please check your roster in the Ridgeline app: {link}"
    else:
        text = f"Hi {first}, you've been taken off the regular crew for {site_name}. Check your roster: {link}"
    n = {'id': uuid.uuid4().hex[:12], 'emp_id': emp_id, 'kind': kind, 'site_name': site_name,
         'date': date_str or '', 'shift': shift or '', 'text': text,
         'created_at': sydney_now().isoformat(timespec='seconds'), 'seen_at': '',
         'email': '', 'sms': ''}
    if channels.get('email'):
        if not emp.get('email'):            n['email'] = 'no email on file'
        elif not mailer.is_configured():    n['email'] = 'email not set up'
        else:
            try:
                mailer.send(emp['email'], f'Roster update — {site_name}', text, kind='roster'); n['email'] = 'sent'
            except Exception as e:
                n['email'] = f'failed: {e}'[:120]
    if channels.get('sms'):
        if not emp.get('mobile'):           n['sms'] = 'no mobile on file'
        elif not sms.provider:              n['sms'] = 'text from your phone'
        else:                               n['sms'] = 'sent' if sms.send(emp['mobile'], text, kind='roster') else 'failed'
    return n

def _save_notices(new):
    if not new: return
    with _roster_lock:
        alln = (new + _load_notices())[:3000]
        save_json(NOTICES_FILE, alln)

def _roster_range(args):
    from datetime import timedelta
    today = sydney_now().date()
    start = _avail_date(args.get('from')) or (today - timedelta(days=today.weekday()))
    end   = _avail_date(args.get('to')) or (start + timedelta(days=6))
    if end < start or (end - start).days > 62:
        end = start + timedelta(days=6)
    return start, end

@app.route('/api/roster')
@login_required
def api_roster():
    """Every site-date in a range with its crew, changes, availability clashes and 'seen' ticks."""
    from datetime import timedelta
    start, end = _roster_range(request.args)
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except Exception: scfg = {}
    all_cfg, ovr, avail = load_all_site_configs(), _load_overrides(), _load_availability()
    default = {'assigned_days': _DAY_NAMES, 'assigned_employees': [], 'enabled': True}
    seen = {}
    for n in reversed(_load_notices()):                       # oldest -> newest, newest wins
        if n.get('kind') == 'assigned':
            seen[(n['emp_id'], n.get('site_id', ''), n['date'])] = bool(n.get('seen_at'))
    sites, cells = [], {}
    today_s = sydney_now().date().isoformat()
    for sid, t in get_templates().items():
        sc, cfg = scfg.get(sid, {}), all_cfg.get(sid, default)
        band = _site_band(sc)
        sites.append({'id': sid, 'name': t['name'], 'address': sc.get('address', ''), **_shift_times(sc),
                      'band': band, 'is_adhoc': bool(sc.get('is_adhoc')), 'enabled': cfg.get('enabled', True),
                      'pattern_days': cfg.get('assigned_days', _DAY_NAMES), 'pattern_crew': cfg.get('assigned_employees', [])})
        d = start
        while d <= end:
            ds = d.isoformat()
            runs, crew, changed = _plan_for(sid, sc, cfg, ds, _DAY_NAMES[d.weekday()], ovr)
            if runs:
                cells.setdefault(ds, []).append({
                    'sid': sid, 'crew': crew, 'changed': changed,
                    'clash': _clashes(crew, band, ds, avail) if ds >= today_s else [],   # past shifts aren't flagged
                    'seen': {e: seen.get((e, sid, ds)) for e in crew if e != 'none'}})
            elif changed:
                cells.setdefault(ds, []).append({'sid': sid, 'off': True, 'changed': True, 'crew': [], 'clash': [], 'seen': {}})
            d += timedelta(days=1)
    for ds in cells:
        cells[ds].sort(key=lambda c: next((s.get('start_time') or '99') for s in sites if s['id'] == c['sid']))
    emps = sorted((e for e in load_json(EMPLOYEES_FILE) if e.get('active', True)), key=lambda e: e.get('name', '').lower())
    a, b = start.isoformat(), end.isoformat()
    return jsonify({
        'from': a, 'to': b, 'today': sydney_now().date().isoformat(), 'sites': sites, 'cells': cells,
        'employees': [{'id': e['id'], 'name': e.get('name', ''), 'has_email': bool(e.get('email')),
                       'has_mobile': bool(e.get('mobile'))} for e in emps],
        'avail': {e['id']: {k: v for k, v in avail.get(e['id'], {}).items() if a <= k <= b} for e in emps},
        'channels': {'email': mailer.is_configured(), 'sms_auto': bool(sms.provider)},
    })

@app.route('/api/roster/<site_id>/<date_str>', methods=['PUT'])
@login_required
def api_roster_set(site_id, date_str):
    """Change one site on one date. Body: {crew:[ids]} | {off:true} | {reset:true}, plus notify:{email,sms}."""
    templates = get_templates()
    if site_id not in templates:
        return jsonify({'error': 'Unknown site'}), 404
    d = _avail_date(date_str)
    if not d:
        return jsonify({'error': 'Bad date'}), 400
    body = request.get_json(silent=True) or {}
    emps = {e['id']: e for e in load_json(EMPLOYEES_FILE)}
    try:
        with open(SITES_CONFIG_FILE) as f: sc = json.load(f).get(site_id, {})
    except Exception: sc = {}
    cfg = load_all_site_configs().get(site_id, {'assigned_days': _DAY_NAMES, 'assigned_employees': [], 'enabled': True})
    if not cfg.get('enabled', True):
        return jsonify({'error': 'This site is switched off — turn it on in Sites first'}), 400
    day = _DAY_NAMES[d.weekday()]
    if body.get('reset'):
        new = None
    elif body.get('off'):
        new = {'off': True}
    else:
        crew = body.get('crew')
        if not isinstance(crew, list) or any(not isinstance(x, str) for x in crew):
            return jsonify({'error': 'Pick the crew'}), 400
        crew = list(dict.fromkeys(crew))
        if crew != ['none'] and any(x not in emps for x in crew):
            return jsonify({'error': 'Unknown cleaner'}), 400
        new = {'crew': crew}
    with _roster_lock:
        ovr = _load_overrides()
        b_runs, b_crew, _ = _plan_for(site_id, sc, cfg, date_str, day, ovr)
        site_ovr = ovr.setdefault(site_id, {})
        if new is None: site_ovr.pop(date_str, None)
        else:           site_ovr[date_str] = new
        if not site_ovr: ovr.pop(site_id, None)
        save_json(ROSTER_OVR_FILE, ovr)
        a_runs, a_crew, _ = _plan_for(site_id, sc, cfg, date_str, day, ovr)
    real = lambda c, r: {x for x in c if x != 'none'} if r else set()
    added, removed = real(a_crew, a_runs) - real(b_crew, b_runs), real(b_crew, b_runs) - real(a_crew, a_runs)
    ch = body.get('notify') or {}
    channels = {'email': bool(ch.get('email')), 'sms': bool(ch.get('sms'))}
    name, shift = templates[site_id]['name'], _fmt_shift(sc)
    notes = []
    for e in sorted(added):
        n = _notify(emps, e, 'assigned', name, date_str, shift, channels, request.host_url); n['site_id'] = site_id; notes.append(n)
    for e in sorted(removed):
        n = _notify(emps, e, 'removed', name, date_str, shift, channels, request.host_url); n['site_id'] = site_id; notes.append(n)
    _save_notices(notes)
    clash = _clashes(a_crew if a_runs else [], _site_band(sc), date_str, _load_availability())
    return jsonify({
        'ok': True, 'runs': a_runs, 'crew': a_crew,
        'clash': [emps[e].get('name', '') for e in clash if e in emps],
        'notified': [{'name': emps[n['emp_id']].get('name', ''), 'kind': n['kind'], 'email': n['email'], 'sms': n['sms']} for n in notes],
        'sms_links': [{'name': emps[n['emp_id']].get('name', ''), 'mobile': emps[n['emp_id']].get('mobile', ''), 'text': n['text']}
                      for n in notes if n['sms'] == 'text from your phone'],
    })

@app.route('/my-roster')
def my_roster_page():
    if not session.get('employee_id'):
        return redirect(url_for('staff_login'))
    emp = next((e for e in load_json(EMPLOYEES_FILE) if e['id'] == session['employee_id']), None)
    if not emp:
        return redirect(url_for('staff_login'))
    return render_template('my_roster.html', emp=emp)

@app.route('/api/my-roster')
def api_my_roster():
    """A cleaner's own shifts for the next 4 weeks, with notices and availability clashes."""
    from datetime import timedelta
    emp_id = session.get('employee_id')
    if not emp_id:
        if session.get('logged_in'):          # office with no cleaner signed in: nothing to show
            return jsonify({'today': sydney_now().date().isoformat(), 'shifts': [], 'avail_days_next14': 0,
                            'notices': [], 'unseen': 0})
        return jsonify({'error': 'Not signed in'}), 401
    today = sydney_now().date()
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except Exception: scfg = {}
    all_cfg, ovr, avail = load_all_site_configs(), _load_overrides(), _load_availability()
    default = {'assigned_days': _DAY_NAMES, 'assigned_employees': [], 'enabled': True}
    mine = avail.get(emp_id, {})
    shifts = []
    for i in range(28):
        d = today + timedelta(days=i); ds = d.isoformat()
        for sid, t in get_templates().items():
            sc, cfg = scfg.get(sid, {}), all_cfg.get(sid, default)
            runs, crew, changed = _plan_for(sid, sc, cfg, ds, _DAY_NAMES[d.weekday()], ovr)
            if not runs or 'none' in crew or (crew and emp_id not in crew):
                continue
            band = _site_band(sc)
            shifts.append({'date': ds, 'site_id': sid, 'site': t['name'], 'address': sc.get('address', ''),
                           'shift': _fmt_shift(sc), 'start_time': sc.get('start_time', ''), 'band': band,
                           'open': not crew, 'changed': changed,
                           'clash': bool(band and crew and band not in mine.get(ds, []))})
    shifts.sort(key=lambda x: (x['date'], x['start_time'] or '99'))
    notices = [n for n in _load_notices() if n.get('emp_id') == emp_id][:20]
    next14 = sum(1 for i in range(14) if mine.get((today + timedelta(days=i)).isoformat()))
    return jsonify({'today': today.isoformat(), 'shifts': shifts, 'avail_days_next14': next14,
                    'notices': [{k: n.get(k, '') for k in ('id', 'kind', 'site_name', 'date', 'shift', 'text', 'created_at', 'seen_at')} for n in notices],
                    'unseen': sum(1 for n in notices if not n.get('seen_at'))})

@app.route('/api/notices/<nid>/seen', methods=['POST'])
def api_notice_seen(nid):
    emp_id = session.get('employee_id')
    if not emp_id and not session.get('logged_in'):
        return jsonify({'error': 'Not signed in'}), 401
    with _roster_lock:
        allN = _load_notices()
        n = next((x for x in allN if x.get('id') == nid), None)
        if not n or (emp_id and not session.get('logged_in') and n.get('emp_id') != emp_id):
            return jsonify({'error': 'Not found'}), 404
        if not n.get('seen_at'):
            n['seen_at'] = sydney_now().isoformat(timespec='seconds')
            save_json(NOTICES_FILE, allN)
    return jsonify({'ok': True})

@app.route('/api/notices/seen-all', methods=['POST'])
def api_notices_seen_all():
    emp_id = session.get('employee_id')
    if not emp_id:
        return jsonify({'error': 'Not signed in'}), 401
    now = sydney_now().isoformat(timespec='seconds')
    with _roster_lock:
        allN = _load_notices()
        for n in allN:
            if n.get('emp_id') == emp_id and not n.get('seen_at'):
                n['seen_at'] = now
        save_json(NOTICES_FILE, allN)
    return jsonify({'ok': True})

@app.route('/checklist')
def checklist_home():
    emp_id   = session.get('employee_id','')
    emp_name = session.get('employee_name','')
    # One sign-in screen for everyone: no cleaner signed in → /staff
    # (an admin starting a checklist picks the cleaner there too)
    if not emp_id:
        return redirect(url_for('staff_login', **request.args))
    return render_template('checklist.html',
        templates=get_templates(),
        today=sydney_now().strftime('%Y-%m-%d'),
        day=_today_day_abbr(),
        session_emp_id=emp_id,
        session_emp_name=emp_name,
    )

@app.route('/checklist/logout')
def checklist_logout():
    session.pop('employee_id', None)
    session.pop('employee_name', None)
    return redirect(url_for('checklist_home'))

@app.route('/checklists')
@login_required
def checklists_page():
    return render_template('checklists.html', is_client=False, client_logo='', client_name='')

@app.route('/client/checklists')
@client_required
def client_checklists_page():
    return render_template('checklists.html',
                           is_client=True,
                           client_logo=session.get('client_logo', ''),
                           client_name=session.get('client_name', ''))

# ── Employee APIs ─────────────────────────────────────────────────────────────
@app.route('/api/employees', methods=['GET'])
def api_get_employees():
    emps = load_json(EMPLOYEES_FILE)
    # Public endpoint: strip PINs unless admin
    if session.get('logged_in'):
        return jsonify(emps)
    return jsonify([{'id': e['id'], 'name': e['name'], 'active': e.get('active', True)} for e in emps if e.get('active', True)])

@app.route('/api/employees', methods=['POST'])
@login_required
def api_create_employee():
    ensure_dirs()
    data = request.get_json()
    emps = load_json(EMPLOYEES_FILE)
    emp = {
        'id':     str(uuid.uuid4()),
        'name':   data.get('name','').strip(),
        'pin':    data.get('pin','').strip(),
        'mobile': data.get('mobile','').strip(),
        'email':  data.get('email','').strip(),
        'active': True,
    }
    emps.append(emp)
    save_json(EMPLOYEES_FILE, emps)
    return jsonify(emp), 201

@app.route('/api/employees/<eid>', methods=['PUT'])
@login_required
def api_update_employee(eid):
    emps = load_json(EMPLOYEES_FILE)
    idx  = next((i for i,e in enumerate(emps) if e['id']==eid), None)
    if idx is None: return ('Not found', 404)
    data = request.get_json()
    # Only update known fields to avoid overwriting photo accidentally
    for key in ('name','pin','mobile','email','active'):
        if key in data:
            emps[idx][key] = data[key].strip() if isinstance(data[key], str) else data[key]
    save_json(EMPLOYEES_FILE, emps)
    return jsonify(emps[idx])

@app.route('/api/employees/<eid>', methods=['DELETE'])
@login_required
def api_delete_employee(eid):
    emps = load_json(EMPLOYEES_FILE)
    emps = [e for e in emps if e['id'] != eid]
    save_json(EMPLOYEES_FILE, emps)
    return jsonify({'ok': True})

@app.route('/api/employees/<eid>/photo', methods=['POST'])
@login_required
def api_upload_emp_photo(eid):
    ensure_dirs()
    f = request.files.get('photo')
    if not f or not allowed_file(f.filename):
        return ('Bad file', 400)
    ext = f.filename.rsplit('.',1)[1].lower()
    fn  = f'emp_{eid}.{ext}'
    f.save(os.path.join(EMP_PHOTOS_DIR, fn))
    emps = load_json(EMPLOYEES_FILE)
    idx  = next((i for i,e in enumerate(emps) if e['id']==eid), None)
    if idx is not None:
        emps[idx]['photo'] = fn
        save_json(EMPLOYEES_FILE, emps)
    return jsonify({'photo': fn})

@app.route('/emp-photos/<filename>')
def serve_emp_photo(filename):
    return send_from_directory(EMP_PHOTOS_DIR, filename)

@app.route('/api/attendance')
@login_required
def api_attendance():
    """Return attendance records grouped by date for a given month.
    Query params: month=YYYY-MM (default: current month)
    Returns: { "YYYY-MM-DD": [ {employee_id, employee_name, sites:[{site_id, site_name, arrived_at, finish_time, done_tasks, total_tasks}]} ] }
    """
    month_str = request.args.get('month', sydney_now().strftime('%Y-%m'))
    try:
        year, mo = map(int, month_str.split('-'))
    except:
        return jsonify({'error': 'Bad month format'}), 400

    import calendar as cal_mod
    _, days_in_month = cal_mod.monthrange(year, mo)
    prefix = f'{year:04d}-{mo:02d}'

    arrivals   = [a for a in load_json(ARRIVALS_FILE)   if _arrival_shift_date(a).startswith(prefix)]
    checklists = [c for c in load_json(CHECKLISTS_FILE) if c.get('date','').startswith(prefix)]
    templates  = get_templates()
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except: scfg = {}

    # Map (employee_id, site_id, date) → checklist
    cl_index = {}
    for c in checklists:
        key = (c.get('employee_id',''), c.get('site_id',''), c.get('date',''))
        cl_index[key] = c

    # Group by date → employee → sites
    day_map = {}
    for a in arrivals:
        date = _arrival_shift_date(a)
        eid  = a.get('employee_id','')
        sid  = a.get('site_id','')
        ename = a.get('employee_name', eid)
        sname = scfg.get(sid, {}).get('name') or templates.get(sid, {}).get('name', sid)
        cl = cl_index.get((eid, sid, date), {})
        site_rec = {
            'site_id':    sid,
            'site_name':  sname,
            'arrived_at': a.get('arrived_at',''),
            'finish_time': cl.get('submitted_at',''),
            'done_tasks':  cl.get('done_tasks', 0),
            'total_tasks': cl.get('total_tasks', 0),
        }
        if date not in day_map:
            day_map[date] = {}
        if eid not in day_map[date]:
            day_map[date][eid] = {'employee_id': eid, 'employee_name': ename, 'sites': []}
        day_map[date][eid]['sites'].append(site_rec)

    # Convert to list-of-lists per day
    result = {}
    for date, emps in day_map.items():
        result[date] = list(emps.values())

    return jsonify({'month': month_str, 'days_in_month': days_in_month, 'data': result})

# ── Checklist template API ────────────────────────────────────────────────────
@app.route('/api/checklist/template/<site_id>')
def api_checklist_template(site_id):
    t = get_templates().get(site_id)
    if not t: return ('Not found', 404)
    day = request.args.get('day', _today_day_abbr())
    weekly_today = [w['task'] for w in t['weekly_items'] if day in w['days']]
    has_kitchen = t.get('has_kitchen', False)
    return jsonify({
        'site_id':        site_id,
        'site_name':      t['name'],
        'has_kitchen':    has_kitchen,
        'daily_sections': t['daily_sections'],
        'weekly_today':   weekly_today,
        'day':            day,
        'proof_photos':   proof_photos_for(t),
    })

# ── Site config helpers ───────────────────────────────────────────────────────
def load_all_site_configs():
    try:
        with open(SITES_FILE) as f: return json.load(f)
    except: return {}

def save_all_site_configs(configs):
    save_json(SITES_FILE, configs)

def site_config(site_id):
    return load_all_site_configs().get(site_id, {
        'assigned_days': _DAY_NAMES,
        'assigned_employees': [],
        'enabled': True,
    })

# ── Site APIs ─────────────────────────────────────────────────────────────────
@app.route('/api/sites', methods=['GET'])
@login_required
def api_get_sites():
    all_cfg = load_all_site_configs()
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except: scfg = {}
    result = []
    for sid, t in get_templates().items():
        cfg = all_cfg.get(sid, {'assigned_days': _DAY_NAMES, 'assigned_employees': [], 'enabled': True})
        sc  = scfg.get(sid, {})
        logo = sc.get('logo', '')
        result.append({
            'id':           sid,
            'name':         t['name'],
            'has_kitchen':  t.get('has_kitchen', False),
            'site_type':    sc.get('site_type', 'restaurant'),
            'is_builtin':   sid in _BASE_TEMPLATES,
            'address':      sc.get('address', ''),
            **_shift_times(sc),
            'logo_url':     f'/site-logos/{logo}' if logo else '',
            'pricing':      sc.get('pricing', {}),
            'num_rooms':    sc.get('num_rooms', ''),
            'num_bathrooms': sc.get('num_bathrooms', ''),
            'is_adhoc':     bool(sc.get('is_adhoc')),
            'adhoc_date':   sc.get('adhoc_date', ''),
            'property_type': sc.get('property_type', ''),
            'waste_type':   sc.get('waste_type', ''),
            'skip_bin_size': sc.get('skip_bin_size', ''),
            **cfg,
        })
    return jsonify(result)

@app.route('/api/sites', methods=['POST'])
@login_required
def api_create_site():
    data     = request.get_json() or {}
    name     = data.get('name','').strip()
    if not name: return jsonify({'error': 'Name required'}), 400
    sid      = re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_') or 'site'
    templates = get_templates()
    base_sid, counter = sid, 2
    while sid in templates:
        sid = f"{base_sid}_{counter}"; counter += 1
    has_kitchen   = bool(data.get('has_kitchen', False))
    site_type     = data.get('site_type', 'restaurant').strip().lower()
    if site_type not in ('restaurant', 'office', 'construction', 'residential'): site_type = 'restaurant'
    num_rooms     = str(data.get('num_rooms', '') or '').strip()
    property_type = str(data.get('property_type', '') or '').strip()
    waste_type    = str(data.get('waste_type', '') or '').strip()
    skip_bin_size = str(data.get('skip_bin_size', '') or '').strip()
    num_bathrooms = str(data.get('num_bathrooms', '') or '').strip()
    is_adhoc      = bool(data.get('is_adhoc', False))
    adhoc_date    = _clean_date(data.get('adhoc_date'))
    if is_adhoc and not adhoc_date:
        return jsonify({'error': 'Pick the job date for a once-off (adhoc) site'}), 400
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except: scfg = {}
    scfg[sid] = {'name': name, 'has_kitchen': has_kitchen, 'site_type': site_type}
    if num_rooms:     scfg[sid]['num_rooms']     = num_rooms
    if property_type: scfg[sid]['property_type'] = property_type
    if waste_type:    scfg[sid]['waste_type']    = waste_type
    if skip_bin_size: scfg[sid]['skip_bin_size'] = skip_bin_size
    if num_bathrooms: scfg[sid]['num_bathrooms'] = num_bathrooms
    if is_adhoc:
        scfg[sid]['is_adhoc']   = True
        scfg[sid]['adhoc_date'] = adhoc_date
    for key in ('start_time', 'finish_time'):
        if _clean_time(data.get(key)): scfg[sid][key] = _clean_time(data.get(key))
    save_json(SITES_CONFIG_FILE, scfg)
    return jsonify({
        'id': sid, 'name': name, 'has_kitchen': has_kitchen, 'site_type': site_type,
        'is_adhoc': is_adhoc, 'adhoc_date': adhoc_date if is_adhoc else '',
        'is_builtin': False, 'num_rooms': num_rooms, 'property_type': property_type,
        'waste_type': waste_type, 'skip_bin_size': skip_bin_size,
    }), 201

@app.route('/api/sites/<site_id>/logo', methods=['POST'])
@login_required
def api_upload_site_logo(site_id):
    ensure_dirs()
    f = request.files.get('logo')
    if not f or not f.filename:
        return jsonify({'error': 'No file'}), 400
    ext = f.filename.rsplit('.',1)[1].lower() if '.' in f.filename else 'jpg'
    fn  = f'site_{site_id}.{ext}'
    f.save(os.path.join(SITE_LOGOS_DIR, fn))
    # Save logo filename to sites_config.json
    try:
        with open(SITES_CONFIG_FILE) as fp: scfg = json.load(fp)
    except: scfg = {}
    if site_id not in scfg: scfg[site_id] = {}
    scfg[site_id]['logo'] = fn
    save_json(SITES_CONFIG_FILE, scfg)
    return jsonify({'ok': True, 'logo_url': f'/site-logos/{fn}'})

@app.route('/site-logos/<filename>')
@employee_or_admin_required
def serve_site_logo(filename):
    return send_from_directory(SITE_LOGOS_DIR, filename)

@app.route('/api/sites/<site_id>', methods=['PUT'])
@login_required
def api_update_site(site_id):
    if site_id not in get_templates(): return ('Not found', 404)
    data = dict(request.get_json() or {})
    # Save name/has_kitchen/start_time/address to sites_config.json if present
    site_meta = {}
    for key in ('start_time', 'finish_time'):
        if key in data: site_meta[key] = _clean_time(data.pop(key))
    for key in ('name', 'has_kitchen', 'address', 'site_type', 'pricing', 'num_rooms', 'num_bathrooms', 'property_type', 'waste_type', 'skip_bin_size'):
        if key in data: site_meta[key] = data.pop(key)
    if 'is_adhoc' in data:
        site_meta['is_adhoc'] = bool(data.pop('is_adhoc'))
    if 'adhoc_date' in data:
        site_meta['adhoc_date'] = _clean_date(data.pop('adhoc_date'))
    if site_meta.get('is_adhoc') and not site_meta.get('adhoc_date'):
        return jsonify({'error': 'Pick the job date for a once-off (adhoc) site'}), 400
    if site_meta:
        try:
            with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
        except: scfg = {}
        if site_id not in scfg: scfg[site_id] = {}
        scfg[site_id].update(site_meta)
        save_json(SITES_CONFIG_FILE, scfg)
    # Save schedule config (assigned_days, assigned_employees, enabled)
    if data:
        cfg = load_all_site_configs()
        if site_id not in cfg: cfg[site_id] = {}
        before = set(cfg[site_id].get('assigned_employees', [])) - {'none'}
        cfg[site_id].update(data)
        save_all_site_configs(cfg)
        if isinstance(data.get('assigned_employees'), list):     # tell cleaners added/removed from the regular crew
            after = set(data['assigned_employees']) - {'none'}
            emps  = {e['id']: e for e in load_json(EMPLOYEES_FILE)}
            name  = get_templates().get(site_id, {}).get('name', site_id)
            notes = [dict(_notify(emps, e, 'pattern', name, '', '', {}, request.host_url), site_id=site_id)
                     for e in sorted(after - before) if e in emps]
            notes += [dict(_notify(emps, e, 'pattern_removed', name, '', '', {}, request.host_url), site_id=site_id)
                      for e in sorted(before - after) if e in emps]
            _save_notices(notes)
    return jsonify({'ok': True})

@app.route('/api/sites/<site_id>', methods=['DELETE'])
@login_required
def api_delete_site(site_id):
    if site_id in _BASE_TEMPLATES:
        return jsonify({'error': 'Cannot delete built-in sites'}), 400
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except: scfg = {}
    scfg.pop(site_id, None)
    save_json(SITES_CONFIG_FILE, scfg)
    all_cfg = load_all_site_configs()
    all_cfg.pop(site_id, None)
    save_all_site_configs(all_cfg)
    return jsonify({'ok': True})

@app.route('/api/sites/today')
@employee_or_admin_required
def api_sites_today():
    """Sites on the crew's phone right now — includes last night's overnight stores until they're done."""
    emp_id = session.get('employee_id')
    result = []
    for v in _sites_in_view():
        sc, cfg = v['sc'], v['cfg']
        assigned = v['crew']                     # weekly pattern, or that date's roster change
        if assigned and emp_id and emp_id not in assigned: continue
        logo = sc.get('logo', '')
        result.append({
            'id':          v['sid'],
            'name':        v['t']['name'],
            'has_kitchen': v['t'].get('has_kitchen', False),
            'site_type':   sc.get('site_type', 'restaurant'),
            'is_adhoc':    bool(sc.get('is_adhoc')),
            'address':     sc.get('address', ''),
            **_shift_times(sc),
            'shift_date':  v['shift_date'],
            'shift_day':   v['shift_day'],
            'carried_over': v['carried'],
            'logo_url':    f'/site-logos/{logo}' if logo else '',
        })
    return jsonify(result)

@app.route('/api/sites/week')
@employee_or_admin_required
def api_sites_week():
    emp_id  = session.get('employee_id')
    all_cfg = load_all_site_configs()          # sites.json  — schedule/enabled data
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except: scfg = {}                          # sites_config.json — name/address/start_time
    week    = {}
    dates   = _this_week_dates()
    ovr     = _load_overrides()
    for day in _DAY_NAMES:
        sites = []
        for sid, t in get_templates().items():
            cfg = all_cfg.get(sid, {'assigned_days': _DAY_NAMES, 'assigned_employees': [], 'enabled': True})
            sc = scfg.get(sid, {})
            runs, assigned, _ = _plan_for(sid, sc, cfg, dates[day], day, ovr)
            if not runs: continue
            if assigned and emp_id and emp_id not in assigned: continue
            logo = sc.get('logo', '')
            sites.append({
                'id':         sid,
                'is_adhoc':   bool(sc.get('is_adhoc')),
                'name':       t['name'],
                'address':    sc.get('address', ''),
                **_shift_times(sc),
                'logo_url':   f'/site-logos/{logo}' if logo else '',
            })
        week[day] = sites
    return jsonify(week)

# ── Session check for employee ─────────────────────────────────────────────────
@app.route('/api/checklist/session')
def api_checklist_session():
    if session.get('employee_id'):
        return jsonify({'employee_id': session['employee_id'], 'employee_name': session['employee_name']})
    if session.get('logged_in'):
        return jsonify({'employee_id': 'admin', 'employee_name': 'Admin'})
    return jsonify({}), 200

# ── Clean timing ──────────────────────────────────────────────────────────────
SHORT_CLEAN_MINS = 15          # a clean faster than this is flagged for a look

def _clean_minutes(arrived_at, submitted_at):
    """Minutes from arrival photo to checklist submit, or None if unknown."""
    try:
        a = datetime.fromisoformat(str(arrived_at).replace('Z', ''))
        b = datetime.fromisoformat(str(submitted_at).replace('Z', ''))
        if a.tzinfo is None: a = a.replace(tzinfo=SYDNEY_TZ)
        if b.tzinfo is None: b = b.replace(tzinfo=SYDNEY_TZ)
        mins = round((b - a).total_seconds() / 60)
        return mins if 0 <= mins <= 16 * 60 else None
    except Exception:
        return None

@app.route('/api/checklist/timing')
@employee_or_admin_required
def api_checklist_timing():
    """Staff app asks before submitting: how long has this clean taken so far?"""
    a = next((x for x in load_json(ARRIVALS_FILE) if x.get('id') == request.args.get('arrival_id', '')), None)
    mins = _clean_minutes(a.get('arrived_at') if a else '', sydney_now().isoformat())
    return jsonify({'minutes': mins, 'short': mins is not None and mins < SHORT_CLEAN_MINS,
                    'threshold': SHORT_CLEAN_MINS})

# ── Arrival photo ─────────────────────────────────────────────────────────────
def _valid_shift_date(value):
    """A shift can only be tonight's or last night's — anything else falls back to today."""
    from datetime import timedelta
    today = sydney_now().date()
    allowed = {today.isoformat(), (today - timedelta(days=1)).isoformat()}
    v = _clean_date(value)
    return v if v in allowed else today.isoformat()

@app.route('/api/arrivals', methods=['POST'])
def api_post_arrival():
    if not session.get('employee_id') and not session.get('logged_in'):
        return jsonify({'error': 'Not authenticated'}), 401
    ensure_dirs()
    record = {
        'id':            str(uuid.uuid4()),
        'employee_id':   session.get('employee_id',''),
        'employee_name': session.get('employee_name','Admin'),
        'site_id':       request.form.get('site_id',''),
        'site_name':     get_templates().get(request.form.get('site_id',''), {}).get('name',''),
        'arrived_at':    sydney_now().isoformat(),
        'shift_date':    _valid_shift_date(request.form.get('shift_date','')),
        'lat':           request.form.get('lat',''),
        'lng':           request.form.get('lng',''),
        'accuracy':      request.form.get('accuracy',''),
        'photo':         '',
    }
    if 'photo' in request.files:
        f = request.files['photo']
        if f and allowed_file(f.filename):
            arr_dir = os.path.join(PHOTOS_DIR, 'arrivals')
            os.makedirs(arr_dir, exist_ok=True)
            ext = f.filename.rsplit('.',1)[1].lower() if '.' in f.filename else 'jpg'
            fn  = f"{record['id']}.{ext}"
            f.save(os.path.join(arr_dir, fn))
            record['photo'] = fn
    arrivals = load_json(ARRIVALS_FILE)
    arrivals.insert(0, record)
    save_json(ARRIVALS_FILE, arrivals)
    return jsonify({'id': record['id'], 'ok': True}), 201

# ── Live location ping ────────────────────────────────────────────────────────
@app.route('/api/location', methods=['POST'])
def api_post_location():
    """Employee pings their location every 5 minutes while working."""
    if not session.get('employee_id') and not session.get('logged_in'):
        return jsonify({'error': 'Not authenticated'}), 401
    data = request.get_json() or {}
    lat  = data.get('lat','')
    lng  = data.get('lng','')
    if not lat or not lng:
        return jsonify({'error': 'No GPS'}), 400
    emp_id   = session.get('employee_id', 'admin')
    emp_name = session.get('employee_name', 'Admin')
    try:
        with open(LOCATIONS_FILE) as f: locs = json.load(f)
    except: locs = {}
    locs[emp_id] = {
        'employee_id':   emp_id,
        'employee_name': emp_name,
        'lat':           lat,
        'lng':           lng,
        'accuracy':      data.get('accuracy',''),
        'site_id':       data.get('site_id',''),
        'site_name':     data.get('site_name',''),
        'updated_at':    datetime.utcnow().isoformat() + 'Z',
    }
    with open(LOCATIONS_FILE, 'w') as f: json.dump(locs, f, indent=2)
    return jsonify({'ok': True})

@app.route('/api/locations')
@login_required
def api_get_locations():
    """Admin fetches all recent employee locations."""
    try:
        with open(LOCATIONS_FILE) as f: locs = json.load(f)
    except: locs = {}
    # Filter out stale (older than 2 hours)
    cutoff = datetime.utcnow().timestamp() - 7200
    result = []
    for emp_id, loc in locs.items():
        try:
            ts = datetime.fromisoformat(loc['updated_at'].replace('Z',''))
            if ts.timestamp() >= cutoff:
                result.append(loc)
        except: pass
    return jsonify(result)

@app.route('/api/today-map')
@login_required
def api_today_map():
    """Combined map data: active cleaner positions + completed sites with photos."""
    today = sydney_now().strftime('%Y-%m-%d')

    # ── Active locations (live pings from last 2 hours) ─────────────────────
    try:
        with open(LOCATIONS_FILE) as f: locs = json.load(f)
    except: locs = {}
    cutoff = datetime.utcnow().timestamp() - 7200
    active = []
    for emp_id, loc in locs.items():
        try:
            ts = datetime.fromisoformat(loc['updated_at'].replace('Z',''))
            if ts.timestamp() >= cutoff:
                active.append(loc)
        except: pass

    # ── Today's arrivals ────────────────────────────────────────────────────
    all_arrivals = [a for a in load_json(ARRIVALS_FILE)
                    if a.get('arrived_at','').startswith(today) or _arrival_shift_date(a) == today]

    # ── Today's submitted checklists ────────────────────────────────────────
    all_checklists = [c for c in load_json(CHECKLISTS_FILE)
                      if c.get('submitted_at') and (c.get('date','') == today or c['submitted_at'].startswith(today))]

    # ── Build completed-site entries ────────────────────────────────────────
    completed = []
    for cl in all_checklists:
        # Find matching arrival for coordinates
        arrival = (next((a for a in all_arrivals if cl.get('arrival_id') and a.get('id') == cl.get('arrival_id')), None)
                   or next((a for a in all_arrivals
                            if a.get('site_id') == cl.get('site_id')
                            and a.get('employee_id') == cl.get('employee_id')
                            and _arrival_shift_date(a) == cl.get('date','')), None))
        lat = arrival.get('lat','') if arrival else ''
        lng = arrival.get('lng','') if arrival else ''
        if not lat or not lng:
            continue   # no GPS — skip from map

        # Build photo list: arrival photo + proof photos
        photos = []
        if arrival and arrival.get('photo'):
            photos.append({
                'url':   f"/arrival-photos/{arrival['photo']}",
                'label': 'Arrival Photo',
            })
        for key, fn in (cl.get('proof_photos') or {}).items():
            photos.append({
                'url':   f"/proof-photos/{fn}",
                'label': key.replace('_',' ').title(),
            })

        completed.append({
            'site_id':       cl.get('site_id',''),
            'site_name':     cl.get('site_name','') or cl.get('site_id',''),
            'employee_id':   cl.get('employee_id',''),
            'employee_name': cl.get('employee_name',''),
            'lat':           lat,
            'lng':           lng,
            'arrived_at':    arrival['arrived_at'] if arrival else '',
            'finished_at':   cl.get('submitted_at',''),
            'done_tasks':    cl.get('done_tasks', 0),
            'total_tasks':   cl.get('total_tasks', 0),
            'checklist_id':  cl.get('id',''),
            'photos':        photos,
        })

    return jsonify({'active': active, 'completed': completed})

@app.route('/api/arrivals/<arrival_id>/gps', methods=['PATCH'])
def api_update_arrival_gps(arrival_id):
    """Update GPS on an existing arrival (called after photo auto-save if GPS arrives late)."""
    if not session.get('employee_id') and not session.get('logged_in'):
        return jsonify({'error': 'Not authenticated'}), 401
    lat = request.json.get('lat','') if request.is_json else request.form.get('lat','')
    lng = request.json.get('lng','') if request.is_json else request.form.get('lng','')
    accuracy = request.json.get('accuracy','') if request.is_json else request.form.get('accuracy','')
    if not lat or not lng:
        return jsonify({'error': 'No GPS data'}), 400
    arrivals = load_json(ARRIVALS_FILE)
    for a in arrivals:
        if a.get('id') == arrival_id:
            a['lat'] = lat
            a['lng'] = lng
            a['accuracy'] = accuracy
            save_json(ARRIVALS_FILE, arrivals)
            return jsonify({'ok': True})
    return jsonify({'error': 'Not found'}), 404

@app.route('/arrival-photos/<filename>')
@login_required
def arrival_photo_serve(filename):
    return send_from_directory(os.path.join(PHOTOS_DIR, 'arrivals'), filename)

@app.route('/api/employee/<eid>/today')
@login_required
def api_employee_today(eid):
    """Returns today's activity for one employee: sites, arrival photo, proof photos."""
    today      = sydney_now().strftime('%Y-%m-%d')
    today_abbr = sydney_now().strftime('%a').lower()
    templates  = get_templates()
    all_cfg    = load_all_site_configs()

    # Arrivals today for this employee
    arrivals = [a for a in load_json(ARRIVALS_FILE)
                if a.get('employee_id') == eid and (a.get('arrived_at','').startswith(today) or _arrival_shift_date(a) == today)]

    # Checklists today for this employee
    checklists = [c for c in load_json(CHECKLISTS_FILE)
                  if c.get('employee_id') == eid and (c.get('date','') == today or c.get('submitted_at','').startswith(today))]

    # Build site activity list
    site_ids = set(a['site_id'] for a in arrivals) | set(c['site_id'] for c in checklists)
    sites_out = []
    for sid in site_ids:
        tmpl     = templates.get(sid, {})
        arrival  = next((a for a in arrivals if a['site_id'] == sid), None)
        cl       = next((c for c in checklists if c['site_id'] == sid), None)
        proof    = []
        if cl and cl.get('proof_photos'):
            for key, fn in cl['proof_photos'].items():
                proof.append({'key': key, 'url': f'/proof-photos/{fn}'})
        sites_out.append({
            'site_id':      sid,
            'site_name':    tmpl.get('name', sid),
            'arrival_time': arrival['arrived_at'] if arrival else '',
            'arrival_photo': f"/arrival-photos/{arrival['photo']}" if arrival and arrival.get('photo') else '',
            'arrival_lat':  arrival.get('lat','') if arrival else '',
            'arrival_lng':  arrival.get('lng','') if arrival else '',
            'checklist_id': cl['id'] if cl else '',
            'done_tasks':   cl.get('done_tasks', 0) if cl else 0,
            'total_tasks':  cl.get('total_tasks', 0) if cl else 0,
            'proof_photos': proof,
            'submitted':    bool(cl and cl.get('submitted_at')),
        })

    employee = next((e for e in load_json(EMPLOYEES_FILE) if e['id'] == eid), {})
    photo_fn = employee.get('photo','')
    return jsonify({
        'id':     eid,
        'name':   employee.get('name', eid),
        'mobile': employee.get('mobile',''),
        'photo':  f'/emp-photos/{photo_fn}' if photo_fn else '',
        'sites':  sites_out,
    })

# ── Proof photo upload ────────────────────────────────────────────────────────
_PHOTO_KEY_RE = re.compile(r'^[a-z0-9_]{1,40}$')

def _proof_dir():
    d = os.path.join(PHOTOS_DIR, 'proofs')
    os.makedirs(d, exist_ok=True)
    return d

def _save_proof_photo(cid, photo_key, uploaded_by):
    """Shared by the cleaner upload and the admin upload. Returns (json, status)."""
    if not _PHOTO_KEY_RE.match(photo_key or ''):
        return {'error': 'Invalid photo slot'}, 400
    if 'photo' not in request.files:
        return {'error': 'No file'}, 400
    f = request.files['photo']
    if not f.filename or not allowed_file(f.filename):
        return {'error': 'Only image files (jpg, png, heic…) can be uploaded'}, 400
    checklists = load_json(CHECKLISTS_FILE)
    idx = next((i for i, x in enumerate(checklists) if x['id'] == cid), None)
    if idx is None:
        return {'error': 'Checklist not found'}, 404
    ext = f.filename.rsplit('.', 1)[1].lower()
    fn  = f'{cid}_{photo_key}.{ext}'
    d   = _proof_dir()
    cl  = checklists[idx]
    old = (cl.get('proof_photos') or {}).get(photo_key)
    f.save(os.path.join(d, fn))
    if old and old != fn:                       # replaced with a different file type — tidy up
        try: os.remove(os.path.join(d, old))
        except OSError: pass
    cl.setdefault('proof_photos', {})[photo_key] = fn
    cl.setdefault('proof_photo_meta', {})[photo_key] = {'by': uploaded_by, 'at': sydney_now().isoformat()}
    save_json(CHECKLISTS_FILE, checklists)
    return {'photo': fn, 'url': f'/proof-photos/{fn}', 'key': photo_key}, 200

@app.route('/api/checklist/<cid>/proof/<photo_key>', methods=['POST'])
def api_upload_proof(cid, photo_key):
    if not session.get('employee_id') and not session.get('logged_in'):
        return jsonify({'error': 'Not authenticated'}), 401
    ensure_dirs()
    by = session.get('employee_name') or 'Office'
    body, status = _save_proof_photo(cid, photo_key, by)
    return jsonify(body), status

# ── Admin: view / add / replace / remove photos on a completed checklist ──────
@app.route('/api/checklist/<cid>/photos', methods=['GET'])
@login_required
def api_checklist_photos(cid):
    cl = next((c for c in load_json(CHECKLISTS_FILE) if c['id'] == cid), None)
    if not cl: return jsonify({'error': 'Checklist not found'}), 404
    have = cl.get('proof_photos') or {}
    meta = cl.get('proof_photo_meta') or {}
    t    = get_templates().get(cl.get('site_id', ''), {})
    slots = [dict(p) for p in proof_photos_for(t)] if t else []
    known = {p['key'] for p in slots}
    for key in have:                            # extra photos / slots from an older layout
        if key not in known:
            slots.append({'key': key, 'label': key.replace('_', ' ').title(), 'extra': True})
    for p in slots:
        fn = have.get(p['key'])
        p['url'] = f'/proof-photos/{fn}' if fn else ''
        m = meta.get(p['key']) or {}
        p['added_by'] = m.get('by', '')
        p['added_at'] = m.get('at', '')
    arrival_url = ''
    if cl.get('arrival_id'):
        arr = next((a for a in load_json(ARRIVALS_FILE) if a.get('id') == cl['arrival_id']), None)
        if arr and arr.get('photo'):
            arrival_url = f"/arrival-photos/{arr['photo']}"
    return jsonify({'slots': slots, 'arrival_photo': arrival_url,
                    'missing': sum(1 for p in slots if not p['url'] and not p.get('extra'))})

@app.route('/api/checklist/<cid>/admin-photo/<photo_key>', methods=['POST'])
@login_required
def api_admin_upload_photo(cid, photo_key):
    ensure_dirs()
    if photo_key == 'new_extra':                # "Add extra photo" — pick the next free extra_N slot
        cl = next((c for c in load_json(CHECKLISTS_FILE) if c['id'] == cid), None)
        if not cl: return jsonify({'error': 'Checklist not found'}), 404
        have = cl.get('proof_photos') or {}
        n = 1
        while f'extra_{n}' in have: n += 1
        photo_key = f'extra_{n}'
    body, status = _save_proof_photo(cid, photo_key, 'Office')
    return jsonify(body), status

@app.route('/api/checklist/<cid>/photo/<photo_key>', methods=['DELETE'])
@login_required
def api_admin_delete_photo(cid, photo_key):
    checklists = load_json(CHECKLISTS_FILE)
    cl = next((c for c in checklists if c['id'] == cid), None)
    if not cl: return jsonify({'error': 'Checklist not found'}), 404
    fn = (cl.get('proof_photos') or {}).pop(photo_key, None)
    if not fn: return jsonify({'error': 'Photo not found'}), 404
    (cl.get('proof_photo_meta') or {}).pop(photo_key, None)
    save_json(CHECKLISTS_FILE, checklists)
    try: os.remove(os.path.join(_proof_dir(), fn))
    except OSError: pass
    return jsonify({'ok': True})

@app.route('/proof-photos/<filename>')
@login_required
def proof_photo_serve(filename):
    return send_from_directory(os.path.join(PHOTOS_DIR, 'proofs'), filename)

# ── Checklist submit API ──────────────────────────────────────────────────────
@app.route('/api/checklist', methods=['POST'])
def api_submit_checklist():
    if not session.get('employee_id') and not session.get('logged_in'):
        return jsonify({'error': 'Not authenticated'}), 401
    ensure_dirs()
    data = request.get_json()
    record = {
        'id':            str(uuid.uuid4()),
        'site_id':       data.get('site_id',''),
        'site_name':     data.get('site_name',''),
        'date':          _valid_shift_date(data.get('date', '')),
        'day':           data.get('day',''),
        'employee_id':   session.get('employee_id','admin'),
        'employee_name': session.get('employee_name', 'Admin'),
        'submitted_at':  sydney_now().isoformat(),
        'daily_items':   data.get('daily_items', {}),
        'weekly_items':  data.get('weekly_items', {}),
        'notes':            data.get('notes',''),
        'arrival_id':       data.get('arrival_id',''),
        'manager_name':     data.get('manager_name',''),
        'manager_signature': data.get('manager_signature',''),  # base64 PNG data URL
        'proof_photos':     {},
    }
    # Count totals
    total = done = 0
    for tasks in record['daily_items'].values():
        for v in tasks.values():
            total += 1
            if v: done += 1
    for v in record['weekly_items'].values():
        total += 1
        if v: done += 1
    record['total_tasks'] = total
    record['done_tasks']  = done
    # How long the clean took: arrival photo → submit (short cleans get flagged for review)
    arrival = next((a for a in load_json(ARRIVALS_FILE) if record['arrival_id'] and a.get('id') == record['arrival_id']), None)
    record['duration_mins'] = _clean_minutes(arrival.get('arrived_at') if arrival else '', record['submitted_at'])
    record['short_clean']   = record['duration_mins'] is not None and record['duration_mins'] < SHORT_CLEAN_MINS

    checklists = load_json(CHECKLISTS_FILE)
    checklists.insert(0, record)
    save_json(CHECKLISTS_FILE, checklists)
    return jsonify({'id': record['id'], 'done': done, 'total': total}), 201

@app.route('/api/checklist', methods=['GET'])
@login_required
def api_get_checklists():
    cls  = load_json(CHECKLISTS_FILE)
    site = request.args.get('site')
    date = request.args.get('date')
    emp  = request.args.get('employee')
    if site: cls = [c for c in cls if c.get('site_id') == site]
    if date: cls = [c for c in cls if c.get('date') == date]
    if emp:  cls = [c for c in cls if c.get('employee_name','').lower().find(emp.lower()) >= 0]
    return jsonify(cls)

@app.route('/api/checklist/<cid>', methods=['DELETE'])
@login_required
def api_delete_checklist(cid):
    checklists = load_json(CHECKLISTS_FILE)
    new_list   = [c for c in checklists if c.get('id') != cid]
    if len(new_list) == len(checklists):
        return jsonify({'error': 'Not found'}), 404
    save_json(CHECKLISTS_FILE, new_list)
    return jsonify({'ok': True})

# ── Checklist PDF ─────────────────────────────────────────────────────────────
def _build_checklist_pdf(cl, hide_employee=False, include_photos=True):
    buf = io.BytesIO()
    if not REPORTLAB:
        buf.write(b'ReportLab not installed')
        buf.seek(0)
        return buf

    W, H = A4
    M    = 40
    GREEN = HexColor('#3d8b3d')
    BLUE  = HexColor('#1565c0')
    DARK  = HexColor('#111111')
    GREY  = HexColor('#888888')
    LGREY = HexColor('#cccccc')
    DKGRN = HexColor('#2e7d32')
    RED   = HexColor('#b71c1c')

    c = rl_canvas.Canvas(buf, pagesize=A4)
    page_y = [H]  # mutable for nested function

    # Logo paths
    _rl_logo   = os.path.join(os.path.dirname(__file__), 'static', 'logo.png')
    _mcdo_logo = os.path.join(os.path.dirname(__file__), 'static', 'mcdonalds_logo.jpg')
    # Pre-load Ridgeline logo once (None if missing/unreadable)
    _rl_logo_img = None
    if os.path.exists(_rl_logo):
        try: _rl_logo_img = _safe_image_reader(_rl_logo, max_px=400)
        except Exception: pass

    def draw_header_bar():
        c.setFillColor(GREEN)
        c.rect(0, H - 76, W, 76, fill=1, stroke=0)

        # Ridgeline logo — left side of header
        logo_w = 0
        if _rl_logo_img:
            try:
                logo_w = 110
                logo_h = 52
                c.drawImage(_rl_logo_img, M, H - 70, logo_w, logo_h,
                            preserveAspectRatio=True, mask='auto')
            except Exception:
                logo_w = 0

        txt_x = M + logo_w + (10 if logo_w else 0)

        c.setFont('Helvetica-Bold', 14)
        c.setFillColor(HexColor('#ffffff'))
        c.drawString(txt_x, H - 28, 'RIDGELINE PROPERTY CARE — CLEANING CHECKLIST')
        c.setFont('Helvetica-Bold', 11)
        c.drawString(txt_x, H - 46, cl.get('site_name',''))

        # McDonald's logo on client PDFs — right side
        if hide_employee and os.path.exists(_mcdo_logo):
            try:
                logo_img = _safe_image_reader(_mcdo_logo)
                if logo_img:
                    c.drawImage(logo_img, W - M - 56, H - 70, 56, 40,
                                preserveAspectRatio=True, mask='auto')
            except Exception:
                pass

        c.setFont('Helvetica', 9)
        c.setFillColor(HexColor('#ccffcc'))
        emp_label = "Staff Member" if hide_employee else cl.get('employee_name','')
        info = f"Date: {cl.get('date','')}  |  Day: {cl.get('day','').capitalize()}  |  Completed by: {emp_label}"
        c.drawString(txt_x, H - 62, info)
        done  = cl.get('done_tasks', 0)
        total = cl.get('total_tasks', 0)
        pct   = f"{done}/{total} tasks complete"
        c.drawRightString(W - M, H - 46, pct)

    def draw_footer():
        c.setFillColor(HexColor('#f5f5f5'))
        c.rect(0, 0, W, 36, fill=1, stroke=0)
        c.setFont('Helvetica', 9)
        c.setFillColor(GREEN)
        c.drawCentredString(W/2, 14, 'Ridgeline Property Care  ·  0458 749 281  ·  Tick each item on completion')

    def new_page():
        draw_footer()
        c.showPage()
        draw_header_bar()
        return H - 90

    def chk(x, y, done):
        size = 9
        if done:
            c.setFillColor(DKGRN); c.setStrokeColor(DKGRN)
            c.rect(x, y - 1, size, size, fill=1, stroke=0)
            c.setStrokeColor(HexColor('#ffffff')); c.setLineWidth(1.3)
            c.line(x+1, y+3, x+3.5, y+6)
            c.line(x+3.5, y+6, x+8, y-1)
        else:
            c.setFillColor(HexColor('#ffffff')); c.setStrokeColor(LGREY)
            c.setLineWidth(0.8)
            c.rect(x, y - 1, size, size, fill=1, stroke=1)

    draw_header_bar()
    y = H - 90

    # Daily sections
    for section_name, tasks in cl.get('daily_items', {}).items():
        if y < 100:
            y = new_page()
        # Section header
        c.setFillColor(GREEN)
        c.rect(M, y - 3, W - 2*M, 15, fill=1, stroke=0)
        c.setFont('Helvetica-Bold', 8)
        c.setFillColor(HexColor('#ffffff'))
        c.drawString(M + 4, y, section_name.upper())
        y -= 19

        for task, done in tasks.items():
            if y < 55:
                y = new_page()
            chk(M + 2, y, done)
            c.setFont('Helvetica', 9)
            c.setFillColor(DARK)
            c.drawString(M + 16, y, task)
            y -= 13
            c.setStrokeColor(HexColor('#eeeeee')); c.setLineWidth(0.3)
            c.line(M, y + 5, W - M, y + 5)
        y -= 4

    # Weekly items
    weekly = cl.get('weekly_items', {})
    if weekly:
        if y < 80:
            y = new_page()
        y -= 4
        c.setFillColor(BLUE)
        c.rect(M, y - 3, W - 2*M, 15, fill=1, stroke=0)
        c.setFont('Helvetica-Bold', 8)
        c.setFillColor(HexColor('#ffffff'))
        c.drawString(M + 4, y, f"WEEKLY ITEMS — {cl.get('day','').upper()}")
        y -= 19

        for task, done in weekly.items():
            if y < 55:
                y = new_page()
            chk(M + 2, y, done)
            c.setFont('Helvetica', 9)
            c.setFillColor(DARK)
            c.drawString(M + 16, y, task)
            y -= 13
            c.setStrokeColor(HexColor('#eeeeee')); c.setLineWidth(0.3)
            c.line(M, y + 5, W - M, y + 5)

    # ── Photos section ───────────────────────────────────────────────────────
    if include_photos:
        arr_dir   = os.path.join(PHOTOS_DIR, 'arrivals')
        proof_dir = os.path.join(PHOTOS_DIR, 'proofs')

        # Look up arrival photo for this checklist
        arrivals_today = [a for a in load_json(ARRIVALS_FILE)
                          if a.get('employee_id') == cl.get('employee_id','')
                          and a.get('site_id')    == cl.get('site_id','')
                          and _arrival_shift_date(a) == cl.get('date','')]
        arrival = (next((a for a in load_json(ARRIVALS_FILE) if cl.get('arrival_id') and a.get('id') == cl.get('arrival_id')), None)
                   or (arrivals_today[0] if arrivals_today else None))
        arr_photo_fn = arrival.get('photo','') if arrival else ''
        arr_photo_path = os.path.join(arr_dir, arr_photo_fn) if arr_photo_fn else ''

        # Arrival photo section
        if arr_photo_path and os.path.exists(arr_photo_path):
            if y < 100:
                y = new_page()
            y -= 6
            c.setFillColor(HexColor('#2e7d32'))
            c.rect(M, y - 3, W - 2*M, 15, fill=1, stroke=0)
            c.setFont('Helvetica-Bold', 8)
            c.setFillColor(HexColor('#ffffff'))
            c.drawString(M + 4, y, 'ARRIVAL PHOTO')
            if arrival and arrival.get('arrived_at'):
                arr_time = arrival['arrived_at'][11:16]
                lat = arrival.get('lat',''); lng = arrival.get('lng','')
                gps_txt = f'  |  GPS: {lat}, {lng}' if lat and lng else ''
                c.setFont('Helvetica', 7)
                c.setFillColor(HexColor('#ccffcc'))
                c.drawRightString(W - M - 4, y, f'Arrived: {arr_time}{gps_txt}')
            y -= 10

            arr_img_w = W - 2*M
            arr_img_h = arr_img_w * 0.55
            if y - arr_img_h < 55:
                y = new_page()
            arr_img = _safe_image_reader(arr_photo_path)
            if arr_img:
                try:
                    c.setFillColor(HexColor('#f5f5f5'))
                    c.rect(M, y - arr_img_h, arr_img_w, arr_img_h, fill=1, stroke=0)
                    c.drawImage(arr_img, M, y - arr_img_h, arr_img_w, arr_img_h,
                                preserveAspectRatio=True, mask='auto')
                    c.setStrokeColor(LGREY); c.setLineWidth(0.5)
                    c.rect(M, y - arr_img_h, arr_img_w, arr_img_h, fill=0, stroke=1)
                except Exception:
                    c.setStrokeColor(LGREY); c.setLineWidth(0.5)
                    c.rect(M, y - arr_img_h, arr_img_w, arr_img_h, fill=0, stroke=1)
                    c.setFont('Helvetica', 9); c.setFillColor(GREY)
                    c.drawCentredString(W/2, y - arr_img_h/2, '[Photo could not be loaded]')
            else:
                c.setStrokeColor(LGREY); c.setLineWidth(0.5)
                c.rect(M, y - arr_img_h, arr_img_w, arr_img_h, fill=0, stroke=1)
                c.setFont('Helvetica', 9); c.setFillColor(GREY)
                c.drawCentredString(W/2, y - arr_img_h/2, '[Photo not available]')
            y -= arr_img_h + 14

        # Proof photos section
        proof_photos = cl.get('proof_photos', {})
        if proof_photos:
            if y < 80:
                y = new_page()
            y -= 6
            c.setFillColor(HexColor('#4a148c'))
            c.rect(M, y - 3, W - 2*M, 15, fill=1, stroke=0)
            c.setFont('Helvetica-Bold', 8)
            c.setFillColor(HexColor('#ffffff'))
            c.drawString(M + 4, y, 'PROOF PHOTOS')
            y -= 20

            photo_w = (W - 2*M - 20) / 2
            photo_h = photo_w * 0.65
            col = 0
            x_positions = [M, M + photo_w + 20]
            proof_defs  = proof_photos_for(get_templates().get(cl.get('site_id',''), {}))
            label_map   = {p['key']: p['label'] for p in proof_defs}

            for key, fn in proof_photos.items():
                img_path = os.path.join(proof_dir, fn)
                if not os.path.exists(img_path):
                    continue
                if y - photo_h < 55:
                    y = new_page()
                px = x_positions[col]
                img_obj = _safe_image_reader(img_path)
                if img_obj:
                    try:
                        c.setFillColor(HexColor('#f5f5f5'))
                        c.rect(px, y - photo_h, photo_w, photo_h, fill=1, stroke=0)
                        c.drawImage(img_obj, px, y - photo_h, photo_w, photo_h,
                                    preserveAspectRatio=True, mask='auto')
                    except Exception:
                        c.setStrokeColor(LGREY); c.setLineWidth(0.5)
                        c.rect(px, y - photo_h, photo_w, photo_h, fill=0, stroke=1)
                else:
                    c.setStrokeColor(LGREY); c.setLineWidth(0.5)
                    c.rect(px, y - photo_h, photo_w, photo_h, fill=0, stroke=1)
                lbl = label_map.get(key, key.replace('_',' ').title())
                c.setFont('Helvetica-Bold', 8)
                c.setFillColor(DARK)
                c.drawString(px, y - photo_h - 10, lbl)
                col += 1
                if col >= 2:
                    col = 0
                    y -= photo_h + 22
            if col == 1:
                y -= photo_h + 22
            y -= 6

    # Manager sign-off block
    if y < 140:
        y = new_page()
    y -= 10

    # Sign-off header
    c.setFillColor(HexColor('#1a237e'))
    c.rect(M, y - 3, W - 2*M, 15, fill=1, stroke=0)
    c.setFont('Helvetica-Bold', 8)
    c.setFillColor(HexColor('#ffffff'))
    c.drawString(M + 4, y, 'MANAGER SIGN-OFF')
    y -= 22

    manager_name = cl.get('manager_name', '')
    sig_b64      = cl.get('manager_signature', '')

    # Manager name line
    c.setStrokeColor(HexColor('#cccccc')); c.setLineWidth(0.5)
    c.line(M, y, M + 240, y)
    c.setFont('Helvetica', 9); c.setFillColor(GREY)
    c.drawString(M, y - 12, f"Manager Name: {manager_name}" if manager_name else "Manager Name: ___________________________")
    submitted = cl.get('submitted_at','')[:19].replace('T',' ')
    c.setFont('Helvetica', 8)
    c.drawRightString(W - M, y - 12, f"Signed: {submitted}" if manager_name else '')
    y -= 28

    # Signature image or blank box
    sig_box_w = 220; sig_box_h = 70
    if sig_b64 and REPORTLAB:
        try:
            raw = sig_b64.split(',')[1] if ',' in sig_b64 else sig_b64
            sig_bytes = _b64.b64decode(raw)
            sig_buf   = io.BytesIO(sig_bytes)
            sig_img   = _safe_image_reader(sig_buf, max_px=800)
            if sig_img:
                c.setFillColor(HexColor('#ffffff'))
                c.rect(M, y - sig_box_h, sig_box_w, sig_box_h, fill=1, stroke=0)
                c.drawImage(sig_img, M, y - sig_box_h, sig_box_w, sig_box_h,
                            mask='auto', preserveAspectRatio=True)
            else:
                c.setStrokeColor(LGREY); c.setLineWidth(0.5)
                c.rect(M, y - sig_box_h, sig_box_w, sig_box_h, fill=0, stroke=1)
        except Exception:
            c.setStrokeColor(LGREY); c.setLineWidth(0.5)
            c.rect(M, y - sig_box_h, sig_box_w, sig_box_h, fill=0, stroke=1)
    else:
        c.setStrokeColor(LGREY); c.setLineWidth(0.5)
        c.rect(M, y - sig_box_h, sig_box_w, sig_box_h, fill=0, stroke=1)
    c.setFont('Helvetica', 8); c.setFillColor(GREY)
    c.drawString(M, y - sig_box_h - 10, "Signature")
    y -= sig_box_h + 20

    # Legacy plain signature line (kept for spacing / manager reference)
    if y < 50:
        y = new_page()
    c.setFont('Helvetica', 8); c.setFillColor(GREY)
    c.drawRightString(W - M, y, f"Submitted: {submitted}")

    draw_footer()
    c.save()
    buf.seek(0)
    return buf

# ── PDF viewer with a Back button (the phone app has no browser back bar) ────
_PDF_SRC = re.compile(r'^/api/(client/)?checklist/[A-Za-z0-9-]{1,64}/pdf$')

def _safe_back(path, default):
    path = (path or '').strip()
    return path if path.startswith('/') and not path.startswith('//') and '\\' not in path else default

@app.route('/pdf-view')
def pdf_view():
    if not (session.get('logged_in') or session.get('employee_id') or session.get('client_id')):
        return redirect(url_for('login'))
    src = request.args.get('src', '')
    if not _PDF_SRC.match(src):
        abort(404)
    default = '/client' if src.startswith('/api/client/') else '/checklists'
    return render_template('pdf_view.html', src=src, back=_safe_back(request.args.get('back'), default),
                           title=(request.args.get('title') or 'Checklist report')[:80])

@app.route('/api/checklist/<cid>/pdf')
@login_required
def api_checklist_pdf(cid):
    try:
        cls = load_json(CHECKLISTS_FILE)
        cl  = next((x for x in cls if x['id'] == cid), None)
        if not cl: return ('Not found', 404)
        buf = _build_checklist_pdf(cl)
        fn  = f"Checklist_{cl.get('site_id','')}_{cl.get('date','')}.pdf"
        return Response(buf, mimetype='application/pdf',
                        headers={'Content-Disposition': f'inline; filename={fn}'})
    except Exception as e:
        app.logger.error(f'PDF error for {cid}: {e}', exc_info=True)
        return jsonify({'error': 'PDF generation failed', 'detail': str(e)}), 500

# ── Client auth ───────────────────────────────────────────────────────────────
@app.route('/client/login', methods=['GET','POST'])
def client_login():
    error = None
    if request.method == 'POST':
        username = request.form.get('username','').strip().lower()
        password = request.form.get('password','')
        clients  = load_json(CLIENTS_FILE)
        client   = next((c for c in clients
                         if c.get('username','').lower() == username
                         and c.get('active', True)), None)
        # Verify password — support hashed (pbkdf2:*) and legacy plaintext with auto-upgrade
        if client:
            stored = client.get('password', '')
            is_hashed = stored.startswith('pbkdf2:') or stored.startswith('scrypt:')
            if is_hashed:
                ok = check_password_hash(stored, password)
            else:
                ok = (stored == password)
                if ok:
                    # Auto-upgrade plaintext → hashed on first successful login
                    client['password'] = generate_password_hash(password)
                    save_json(CLIENTS_FILE, clients)
        else:
            ok = False
        if ok:
            session.permanent = True
            session['client_id']    = client['id']
            session['client_name']  = client['name']
            session['client_sites'] = client.get('sites', [])
            logo = client.get('logo', '')
            session['client_logo']  = f'/client-logos/{logo}' if logo else ''
            return redirect(url_for('client_dashboard'))
        error = 'Invalid username or password'
    return render_template('client_login.html', error=error)

@app.route('/client/logout')
def client_logout():
    session.pop('client_id', None)
    session.pop('client_name', None)
    session.pop('client_sites', None)
    session.pop('client_logo', None)
    return redirect(url_for('client_login'))

@app.route('/client')
@client_required
def client_dashboard():
    return render_template('client.html',
                           client_logo=session.get('client_logo',''),
                           client_name=session.get('client_name',''))

@app.route('/client-logos/<filename>')
def serve_client_logo(filename):
    return send_from_directory(CLIENT_LOGOS_DIR, filename)

# ── Client stats API ──────────────────────────────────────────────────────────
@app.route('/api/client/stats')
@client_required
def api_client_stats():
    from datetime import timedelta
    today      = sydney_now()
    week_start = today - timedelta(days=today.weekday())
    week_end   = week_start + timedelta(days=6)
    ws = week_start.strftime('%Y-%m-%d')
    we = week_end.strftime('%Y-%m-%d')

    client_sites = session.get('client_sites', [])
    cls = load_json(CHECKLISTS_FILE)
    if client_sites:
        cls = [c for c in cls if c.get('site_id') in client_sites]

    week_cls = [c for c in cls if ws <= c.get('date','') <= we]
    pcts     = [c['done_tasks'] / c['total_tasks'] * 100
                for c in week_cls if c.get('total_tasks', 0) > 0]
    weekly_pct   = round(sum(pcts) / len(pcts)) if pcts else 0
    weekly_count = len(week_cls)

    all_sites     = [(sid, t) for sid, t in get_templates().items()
                     if not client_sites or sid in client_sites]
    total_sites   = len(all_sites)
    kitchen_sites = sum(1 for _, t in all_sites if t.get('has_kitchen', False))
    regular_sites = total_sites - kitchen_sites

    return jsonify({
        'weekly_count':  weekly_count,
        'weekly_pct':    weekly_pct,
        'total_sites':   total_sites,
        'regular_sites': regular_sites,
        'kitchen_sites': kitchen_sites,
        'week_start':    ws,
        'week_end':      we,
    })

# ── Client checklists API (no employee names) ─────────────────────────────────
@app.route('/api/client/checklists')
@client_required
def api_client_checklists():
    client_sites = session.get('client_sites', [])
    cls = load_json(CHECKLISTS_FILE)
    if client_sites:
        cls = [c for c in cls if c.get('site_id') in client_sites]

    site  = request.args.get('site')
    date  = request.args.get('date')
    month = request.args.get('month')
    if site:  cls = [c for c in cls if c.get('site_id') == site]
    if date:  cls = [c for c in cls if c.get('date') == date]
    if month: cls = [c for c in cls if c.get('date','').startswith(month)]

    return jsonify([{
        'id':           c['id'],
        'site_id':      c.get('site_id',''),
        'site_name':    c.get('site_name',''),
        'date':         c.get('date',''),
        'day':          c.get('day',''),
        'submitted_at': c.get('submitted_at',''),
        'done_tasks':   c.get('done_tasks', 0),
        'total_tasks':  c.get('total_tasks', 0),
        'manager_name': c.get('manager_name',''),
        'proof_photos': c.get('proof_photos', {}),
    } for c in cls])

# ── Client PDF (anonymous + photos) ──────────────────────────────────────────
@app.route('/api/client/checklist/<cid>/pdf')
@client_required
def api_client_checklist_pdf(cid):
    try:
        client_sites = session.get('client_sites', [])
        cls = load_json(CHECKLISTS_FILE)
        cl  = next((x for x in cls if x['id'] == cid), None)
        if not cl: return ('Not found', 404)
        if client_sites and cl.get('site_id') not in client_sites:
            return ('Forbidden', 403)
        buf = _build_checklist_pdf(cl, hide_employee=True, include_photos=True)
        fn  = f"Checklist_{cl.get('site_id','')}_{cl.get('date','')}.pdf"
        return Response(buf, mimetype='application/pdf',
                        headers={'Content-Disposition': f'inline; filename={fn}'})
    except Exception as e:
        app.logger.error(f'Client PDF error for {cid}: {e}', exc_info=True)
        return jsonify({'error': 'PDF generation failed', 'detail': str(e)}), 500

# ── Client proof photo serve ──────────────────────────────────────────────────
@app.route('/client-proof-photos/<filename>')
@client_required
def client_proof_photo_serve(filename):
    return send_from_directory(os.path.join(PHOTOS_DIR, 'proofs'), filename)

# ── Admin: manage client accounts ─────────────────────────────────────────────
@app.route('/clients')
@login_required
def clients_page():
    return render_template('clients.html')

@app.route('/api/clients', methods=['GET'])
@login_required
def api_get_clients():
    # Never send password hashes to the browser
    return jsonify([{k: v for k, v in c.items() if k != 'password'} for c in load_json(CLIENTS_FILE)])

@app.route('/api/clients', methods=['POST'])
@login_required
def api_create_client():
    ensure_dirs()
    data   = request.get_json()
    clients = load_json(CLIENTS_FILE)
    raw_pw = data.get('password','').strip()
    client = {
        'id':            str(uuid.uuid4()),
        'name':          data.get('name','').strip(),
        'business_name': data.get('business_name','').strip(),
        'username':      data.get('username','').strip().lower(),
        'password':      generate_password_hash(raw_pw),
        'email':         data.get('email','').strip(),
        'mobile':        data.get('mobile','').strip(),
        'sites':         data.get('sites', []),
        'active':        True,
        'created_at':    sydney_now().isoformat(),
    }
    clients.append(client)
    save_json(CLIENTS_FILE, clients)
    return jsonify({k: v for k, v in client.items() if k != 'password'}), 201

@app.route('/api/clients/<cid>', methods=['PUT'])
@login_required
def api_update_client(cid):
    clients = load_json(CLIENTS_FILE)
    idx     = next((i for i,c in enumerate(clients) if c['id']==cid), None)
    if idx is None: return ('Not found', 404)
    data = dict(request.get_json() or {})
    data.pop('id', None)                      # id can never be changed
    if 'username' in data:
        data['username'] = str(data['username']).strip().lower()
    new_pw = str(data.pop('password', '') or '').strip()
    if new_pw:                                # blank = keep existing password
        clients[idx]['password'] = generate_password_hash(new_pw)
    clients[idx].update(data)
    save_json(CLIENTS_FILE, clients)
    return jsonify({k: v for k, v in clients[idx].items() if k != 'password'})

@app.route('/api/clients/<cid>', methods=['DELETE'])
@login_required
def api_delete_client(cid):
    clients = [c for c in load_json(CLIENTS_FILE) if c['id'] != cid]
    save_json(CLIENTS_FILE, clients)
    return jsonify({'ok': True})

@app.route('/api/clients/for-invoice')
@login_required
def api_clients_for_invoice():
    """Return clients with their sites and weekly charge amounts for invoice auto-fill."""
    clients   = load_json(CLIENTS_FILE)
    templates = get_templates()
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except: scfg = {}

    result = []
    for c in clients:
        if not c.get('active', True): continue
        site_ids = c.get('sites') or list(templates.keys())
        client_sites = []
        for sid in site_ids:
            t  = templates.get(sid, {})
            sc = scfg.get(sid, {})
            w_rev, _, _ = site_weekly_figures(sc, t)
            name = sc.get('name', t.get('name', sid))
            client_sites.append({
                'id':             sid,
                'name':           name,
                'weekly_revenue': round(w_rev, 2),
            })
        result.append({
            'id':            c['id'],
            'name':          c.get('name', ''),
            'business_name': c.get('business_name', ''),
            'email':         c.get('email', ''),
            'mobile':        c.get('mobile', ''),
            'sites':         client_sites,
        })
    return jsonify(result)

@app.route('/api/clients/<cid>/logo', methods=['POST'])
@login_required
def api_upload_client_logo(cid):
    ensure_dirs()
    f = request.files.get('logo')
    if not f or not f.filename:
        return jsonify({'error': 'No file'}), 400
    ext = os.path.splitext(secure_filename(f.filename))[1].lower() or '.jpg'
    fn  = f'client_{cid}{ext}'
    f.save(os.path.join(CLIENT_LOGOS_DIR, fn))
    clients = load_json(CLIENTS_FILE)
    idx = next((i for i, c in enumerate(clients) if c['id'] == cid), None)
    if idx is not None:
        clients[idx]['logo'] = fn
        save_json(CLIENTS_FILE, clients)
    return jsonify({'logo_url': f'/client-logos/{fn}'})

@app.route('/api/live-status')
@login_required
def api_live_status():
    """TV dashboard: sites on now (incl. last night's overnight stores) with check-in status."""
    return jsonify(_live_status_payload())

def _live_status_payload():
    now        = sydney_now()
    today      = now.strftime('%Y-%m-%d')
    all_arr    = load_json(ARRIVALS_FILE)
    all_cls    = load_json(CHECKLISTS_FILE)
    employees  = {e['id']: e for e in load_json(EMPLOYEES_FILE)}

    result = []
    for v in _sites_in_view(now):
        sid, sc, cfg, shift_date = v['sid'], v['sc'], v['cfg'], v['shift_date']
        tmpl          = v['t']
        address       = sc.get('address', '')
        assigned_emps = v.get('crew', cfg.get('assigned_employees', []))  # [] = all; includes roster changes

        # Arrivals + checklists for THIS shift (an overnight shift keeps its start date)
        site_arrivals = {}
        for a in all_arr:
            if a.get('site_id') == sid and _arrival_shift_date(a) == shift_date and _in_shift(sc, shift_date, a.get('arrived_at')):
                site_arrivals.setdefault(a['employee_id'], a)
        cl_map = {c.get('employee_id',''): c for c in all_cls
                  if c.get('site_id') == sid and c.get('date','') == shift_date and _in_shift(sc, shift_date, c.get('submitted_at'))}
        sched = _shift_start_dt(sc, shift_date)

        emp_statuses = []
        emp_pool = [e for e in employees.values()
                    if not assigned_emps or e['id'] in assigned_emps]

        for emp in emp_pool:
            arrival = site_arrivals.get(emp['id'])
            if arrival:
                status = 'green'
                arrival_time = arrival.get('arrived_at','')
            else:
                arrival_time = ''
                if sched:
                    mins_late = (now - sched).total_seconds() / 60
                    if mins_late < 0:      status = 'pending'   # start time not yet reached
                    elif mins_late < 60:   status = 'yellow'
                    else:                  status = 'red'
                else:
                    status = 'pending'

            photo_fn  = emp.get('photo','')
            arr_photo = arrival.get('photo','') if arrival else ''
            cl_rec    = cl_map.get(emp['id'])
            emp_statuses.append({
                'id':            emp['id'],
                'name':          emp['name'],
                'mobile':        emp.get('mobile',''),
                'photo':         f'/emp-photos/{photo_fn}' if photo_fn else '',
                'arrival_photo': f'/arrival-photos/{arr_photo}' if arr_photo else '',
                'checked_in':    bool(arrival),
                'arrival_time':  arrival_time,
                'finish_time':   cl_rec.get('submitted_at','') if cl_rec else '',
                'done_tasks':    cl_rec.get('done_tasks', 0)  if cl_rec else 0,
                'total_tasks':   cl_rec.get('total_tasks', 0) if cl_rec else 0,
                'lat':           arrival.get('lat','')  if arrival else '',
                'lng':           arrival.get('lng','')  if arrival else '',
                'accuracy':      arrival.get('accuracy','') if arrival else '',
                'status':        status,
            })

        result.append({
            'id':            sid,
            'name':          tmpl['name'],
            'has_kitchen':   tmpl.get('has_kitchen', False),
            **_shift_times(sc),
            'shift_date':    shift_date,
            'carried_over':  v['carried'],
            'address':       address,
            'employees':     emp_statuses,
            'checkin_count': len(site_arrivals),
        })

    return {'sites': result, 'now': now.strftime('%H:%M'), 'date': today}

# ── Live map: every site on tonight, where it is and how it's going ──────────
GEOCACHE_FILE = os.path.join(DATA_DIR, 'geocache.json')
_geo_lock     = threading.Lock()
_geo_queue    = []          # addresses waiting to be looked up (background, 1 per second)
_geo_worker   = None

def _geocache():
    try:
        with open(GEOCACHE_FILE) as f: return json.load(f)
    except Exception: return {}

def _geocode_lookup(address):
    """One OpenStreetMap lookup. Returns {'lat','lng'} or None. Never raises."""
    import urllib.request, urllib.parse
    q = urllib.parse.urlencode({'q': address, 'format': 'json', 'limit': 1, 'countrycodes': 'au'})
    req = urllib.request.Request(f'https://nominatim.openstreetmap.org/search?{q}',
                                 headers={'User-Agent': 'Ridgeline-Property-Care/1.0 (live map)'})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            res = json.loads(r.read().decode())
        return {'lat': float(res[0]['lat']), 'lng': float(res[0]['lon'])} if res else None
    except Exception:
        return None

def _geo_run():
    import time
    global _geo_worker
    while True:
        with _geo_lock:
            if not _geo_queue:
                _geo_worker = None
                return
            addr = _geo_queue.pop(0)
        pt = _geocode_lookup(addr)
        with _geo_lock:
            cache = _geocache()
            cache[addr] = pt          # None = looked up, not found (don't keep asking)
            save_json(GEOCACHE_FILE, cache)
        time.sleep(1.1)               # OpenStreetMap's fair-use limit

def _site_point(address):
    """Cached map position for an address; unknown ones are looked up in the background."""
    global _geo_worker
    address = (address or '').strip()
    if not address:
        return None
    cache = _geocache()
    if address in cache:
        return cache[address]
    if app.config.get('TESTING'):
        return None
    with _geo_lock:
        if address not in _geo_queue:
            _geo_queue.append(address)
        if _geo_worker is None:
            _geo_worker = threading.Thread(target=_geo_run, daemon=True)
            _geo_worker.start()
    return None

def _site_state(site):
    emps = site.get('employees', [])
    if any(e.get('finish_time') for e in emps):           return 'done'
    if site.get('checkin_count'):                          return 'on_site'
    sts = {e.get('status') for e in emps}
    if 'red' in sts:                                       return 'late'
    if 'yellow' in sts:                                    return 'due'
    return 'upcoming'

@app.route('/live')
@login_required
def live_map_page():
    return render_template('live.html')

@app.route('/api/live-map')
@login_required
def api_live_map():
    data  = _live_status_payload()
    sites = []
    for s in data['sites']:
        pt = _site_point(s.get('address'))
        if not pt:                                 # fall back to where the cleaner checked in
            e = next((e for e in s['employees'] if e.get('lat') and e.get('lng')), None)
            try:    pt = {'lat': float(e['lat']), 'lng': float(e['lng'])} if e else None
            except (TypeError, ValueError): pt = None
        crew = [e for e in s['employees'] if e.get('checked_in')]
        sites.append({
            'id': s['id'], 'name': s['name'], 'address': s.get('address', ''),
            'start_time': s.get('start_time', ''), 'finish_time': s.get('finish_time', ''),
            'overnight': bool(s.get('overnight')), 'carried_over': s.get('carried_over', False),
            'state': _site_state(s), 'lat': pt['lat'] if pt else None, 'lng': pt['lng'] if pt else None,
            'crew': [{'name': e['name'], 'arrived': e.get('arrival_time', ''), 'finished': e.get('finish_time', ''),
                      'done_tasks': e.get('done_tasks', 0), 'total_tasks': e.get('total_tasks', 0)} for e in crew],
        })
    order = {'late': 0, 'due': 1, 'on_site': 2, 'upcoming': 3, 'done': 4}
    sites.sort(key=lambda x: (order[x['state']], x['start_time'] or '99'))
    counts = {k: sum(1 for x in sites if x['state'] == k) for k in order}
    return jsonify({'sites': sites, 'counts': counts, 'now': data['now'], 'date': data['date'],
                    'unmapped': sum(1 for x in sites if x['lat'] is None)})

@app.route('/api/sites-with-clients')
@employee_or_admin_required
def api_sites_with_clients():
    """Returns {site_id: {client_name, logo_url}} for all assigned sites."""
    clients = load_json(CLIENTS_FILE)
    result  = {}
    for client in clients:
        if not client.get('active', True):
            continue
        logo = client.get('logo', '')
        logo_url = f'/client-logos/{logo}' if logo else ''
        for sid in client.get('sites', []):
            result[sid] = {
                'client_name': client['name'],
                'logo_url':    logo_url,
            }
    return jsonify(result)

# ── Combined expenses (manual + checklist labour) ─────────────────────────────
@app.route('/api/expenses/combined', methods=['GET'])
@login_required
def api_expenses_combined():
    """Returns manual expenses PLUS labour costs derived from completed checklists."""
    from datetime import timedelta
    manual = load_json(EXPENSES_FILE)
    for e in manual:
        e.setdefault('source', 'manual')

    # Build labour entries from checklists
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except: scfg = {}
    templates  = get_templates()
    checklists = load_json(CHECKLISTS_FILE)

    # Build per-site labour rate lookup (per clean) — same pricing helper as the dashboard
    labour_map = {}
    for sid, t in templates.items():
        sc = scfg.get(sid, {})
        _, w_lab, days = site_weekly_figures(sc, t)
        labour_map[sid] = {'name': sc.get('name', t.get('name', sid)), 'rate': round(w_lab / days, 2)}

    labour_entries = []
    for cl in checklists:
        raw = cl.get('date') or cl.get('submitted_at') or ''   # shift date: an overnight clean counts on the night it started
        if not raw: continue
        site_id = cl.get('site_id', '')
        lm = labour_map.get(site_id)
        if not lm or lm['rate'] == 0: continue
        date_str = ''
        try:
            dt = datetime.fromisoformat(raw.replace('Z',''))
            date_str = dt.strftime('%Y-%m-%d')
        except:
            date_str = raw[:10]
        labour_entries.append({
            'id':          cl.get('id', ''),
            'source':      'labour',
            'date':        date_str,
            'amount':      lm['rate'],
            'category':    'Labour',
            'description': f"Cleaning labour — {lm['name']}",
            'employee':    cl.get('employee_name', ''),
        })

    all_expenses = sorted(manual + labour_entries,
                          key=lambda x: x.get('date',''), reverse=True)
    return jsonify(all_expenses)


# ── Tax / Financial export (CSV) ───────────────────────────────────────────────
@app.route('/api/export/tax')
@login_required
def api_export_tax():
    import csv, io as _io
    from datetime import timedelta

    year  = request.args.get('year',  sydney_now().strftime('%Y'))
    month = request.args.get('month', '')   # optional — filter to month

    def in_period(date_str):
        if not date_str: return False
        if month: return date_str.startswith(f'{year}-{month.zfill(2)}')
        return date_str.startswith(year)

    rows = []

    # ── INCOME: Paid invoices ──
    for inv in _load_invoices().values():
        if inv.get('status') != 'paid': continue
        d = inv.get('date','')
        if not in_period(d): continue
        items = inv.get('line_items', [])
        sub   = sum(float(i.get('total',0)) for i in items)
        disc  = float(inv.get('discount',0))
        gstr  = float(inv.get('gst_rate',0))
        after = sub - disc
        total = after + (after * gstr / 100)
        rows.append({
            'Type': 'Income',
            'Date': d,
            'Reference': inv.get('invoice_number',''),
            'Description': f"Invoice — {inv.get('bill_to',{}).get('company','') or inv.get('bill_to',{}).get('contact','')}",
            'Category': 'Sales Revenue',
            'Amount (AUD)': round(total, 2),
            'GST': round(after * gstr / 100, 2),
        })

    # ── INCOME: Checklist-based revenue ──
    try:
        with open(SITES_CONFIG_FILE) as f: scfg = json.load(f)
    except: scfg = {}
    templates  = get_templates()
    checklists = load_json(CHECKLISTS_FILE)

    rev_map = {}
    for sid, t in templates.items():
        sc      = scfg.get(sid, {})
        pricing = sc.get('pricing', {})
        stype   = sc.get('site_type', 'restaurant')
        has_k   = sc.get('has_kitchen', t.get('has_kitchen', False))
        days    = max(1, int(pricing.get('days_per_week') or 5))
        if stype == 'restaurant':
            w_rev = float(pricing.get('dining_weekly') or 0)
            if has_k: w_rev += float(pricing.get('kitchen_weekly') or 0)
            rate  = float(pricing.get('dining_cleaner_rate') or 0)
            if has_k: rate += float(pricing.get('kitchen_cleaner_rate') or 0)
        elif stype == 'office':
            w_rev = float(pricing.get('office_weekly') or 0)
            rate  = float(pricing.get('office_cleaner_rate') or 0)
        elif stype == 'construction':
            w_rev = float(pricing.get('construction_weekly') or 0)
            rate  = float(pricing.get('construction_cleaner_rate') or 0)
        else:
            w_rev = rate = 0.0
        pv_rev = w_rev / days
        rev_map[sid] = {'name': sc.get('name', t.get('name', sid)), 'pv_rev': pv_rev, 'pv_lab': rate}

    for cl in checklists:
        raw = cl.get('date') or cl.get('submitted_at') or ''   # shift date: an overnight clean counts on the night it started
        if not raw: continue
        d = ''
        try:
            dt = datetime.fromisoformat(raw.replace('Z',''))
            d = dt.strftime('%Y-%m-%d')
        except:
            d = raw[:10]
        if not in_period(d): continue
        site_id = cl.get('site_id','')
        rm = rev_map.get(site_id)
        if not rm: continue
        if rm['pv_rev'] > 0:
            rows.append({
                'Type': 'Income',
                'Date': d,
                'Reference': cl.get('id','')[:8],
                'Description': f"Cleaning service — {rm['name']}",
                'Category': 'Cleaning Revenue',
                'Amount (AUD)': round(rm['pv_rev'], 2),
                'GST': 0,
            })
        if rm['pv_lab'] > 0:
            rows.append({
                'Type': 'Expense',
                'Date': d,
                'Reference': cl.get('id','')[:8],
                'Description': f"Cleaning labour — {rm['name']} ({cl.get('employee_name','')})",
                'Category': 'Labour',
                'Amount (AUD)': round(rm['pv_lab'], 2),
                'GST': 0,
            })

    # ── EXPENSES: Manual expenses ──
    for exp in load_json(EXPENSES_FILE):
        d = exp.get('date','')
        if not in_period(d): continue
        rows.append({
            'Type': 'Expense',
            'Date': d,
            'Reference': exp.get('id','')[:8],
            'Description': exp.get('description',''),
            'Category': exp.get('category','Expense'),
            'Amount (AUD)': round(float(exp.get('amount',0)), 2),
            'GST': 0,
        })

    rows.sort(key=lambda x: x['Date'])

    out = _io.StringIO()
    writer = csv.DictWriter(out, fieldnames=['Type','Date','Reference','Description','Category','Amount (AUD)','GST'])
    writer.writeheader()
    writer.writerows(rows)

    # Totals
    income  = sum(r['Amount (AUD)'] for r in rows if r['Type']=='Income')
    expense = sum(r['Amount (AUD)'] for r in rows if r['Type']=='Expense')
    writer.writerow({})
    writer.writerow({'Type':'SUMMARY','Date':'','Reference':'','Description':'Total Income','Category':'','Amount (AUD)':round(income,2),'GST':''})
    writer.writerow({'Type':'SUMMARY','Date':'','Reference':'','Description':'Total Expenses','Category':'','Amount (AUD)':round(expense,2),'GST':''})
    writer.writerow({'Type':'SUMMARY','Date':'','Reference':'','Description':'Net Profit','Category':'','Amount (AUD)':round(income-expense,2),'GST':''})

    fname = f"Ridgeline_Tax_{year}{('-'+month.zfill(2) if month else '')}.csv"
    return Response(out.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': f'attachment; filename="{fname}"'})


# ── Invoice Builder ───────────────────────────────────────────────────────────
def _load_invoices():
    try:
        with open(INVOICES_FILE) as f: return json.load(f)
    except: return {}

def _save_invoices(data):
    save_json(INVOICES_FILE, data)          # atomic write

INVOICE_PREFIX = 'RPC-INV-'                 # Ridgeline Property Care
_OLD_INVOICE_PREFIXES = ('RRR-INV-',)       # earlier invoices keep their numbers

def _next_inv_number():
    """Next number continues the existing sequence: RRR-INV-0115 → RPC-INV-0116."""
    invs = _load_invoices()
    nums = []
    for v in invs.values():
        n = str(v.get('invoice_number', ''))
        for pre in (INVOICE_PREFIX,) + _OLD_INVOICE_PREFIXES:
            if n.startswith(pre):
                try: nums.append(int(n[len(pre):]))
                except: pass
    return f"{INVOICE_PREFIX}{(max(nums) + 1 if nums else 103):04d}"

@app.route('/invoices')
@login_required
def invoices_page():
    return render_template('invoices.html')

@app.route('/invoices/new')
@login_required
def invoice_new():
    from datetime import timedelta
    today = sydney_now().strftime('%Y-%m-%d')
    due   = (sydney_now() + timedelta(days=14)).strftime('%Y-%m-%d')
    return render_template('invoice_builder.html',
        invoice_id='new',
        invoice_number=_next_inv_number(),
        today=today, due=due)

@app.route('/invoices/<inv_id>/edit')
@login_required
def invoice_edit(inv_id):
    invs = _load_invoices()
    inv  = invs.get(inv_id, {})
    return render_template('invoice_builder.html',
        invoice_id=inv_id,
        invoice_number=inv.get('invoice_number', ''),
        today=inv.get('date', sydney_now().strftime('%Y-%m-%d')),
        due=inv.get('due_date', ''),
        saved=inv)

@app.route('/api/invoices', methods=['GET'])
@login_required
def api_invoices_get():
    invs = _load_invoices()
    return jsonify(sorted(invs.values(), key=lambda x: x.get('created_at',''), reverse=True))

def _invoice_state(inv, today):
    """paid / overdue / unpaid / draft — the same words Red Bears uses."""
    st = inv.get('status') or 'draft'
    if st == 'paid':
        return 'paid'
    if st == 'draft' and not inv.get('emailed_at'):
        return 'draft'
    due = _clean_date(inv.get('due_date'))
    return 'overdue' if due and due < today else 'unpaid'

def _inv_sort_key(inv):
    m = re.search(r'(\d+)$', str(inv.get('invoice_number', '')))
    return (int(m.group(1)) if m else -1, inv.get('date', ''), inv.get('created_at', ''))

@app.route('/api/invoices/overview')
@login_required
def api_invoices_overview():
    """Invoice list with Outstanding / Overdue / Paid-this-month totals, newest number first."""
    now   = sydney_now()
    today = now.strftime('%Y-%m-%d')
    month = now.strftime('%Y-%m')
    rows, tot = [], {'outstanding': 0.0, 'overdue': 0.0, 'paid_month': 0.0,
                     'n_outstanding': 0, 'n_overdue': 0, 'n_paid_month': 0}
    for inv in sorted(_load_invoices().values(), key=_inv_sort_key, reverse=True):
        bt, amt = inv.get('bill_to') or {}, _invoice_amount(inv)
        state = _invoice_state(inv, today)
        if state in ('unpaid', 'overdue'):
            tot['outstanding'] += amt; tot['n_outstanding'] += 1
        if state == 'overdue':
            tot['overdue'] += amt; tot['n_overdue'] += 1
        if state == 'paid' and str(inv.get('paid_at') or inv.get('date') or '').startswith(month):
            tot['paid_month'] += amt; tot['n_paid_month'] += 1
        rows.append({'id': inv.get('id'), 'number': inv.get('invoice_number') or inv.get('id'),
                     'customer': bt.get('company') or bt.get('contact') or '', 'email': inv.get('emailed_to') or bt.get('email', ''),
                     'date': inv.get('date', ''), 'due_date': inv.get('due_date', ''), 'state': state,
                     'amount': amt, 'emailed_at': inv.get('emailed_at', ''), 'paid_at': inv.get('paid_at', '')})
    return jsonify({'invoices': rows, 'totals': {k: round(v, 2) if isinstance(v, float) else v for k, v in tot.items()}})

@app.route('/api/invoices/<inv_id>/mark-paid', methods=['POST'])
@login_required
def api_invoice_mark_paid(inv_id):
    invs = _load_invoices()
    if inv_id not in invs:
        return jsonify({'error': 'Not found'}), 404
    invs[inv_id]['status']  = 'paid'
    invs[inv_id]['paid_at'] = _clean_date((request.get_json(silent=True) or {}).get('paid_at')) or sydney_now().strftime('%Y-%m-%d')
    _save_invoices(invs)
    return jsonify({'ok': True})

@app.route('/api/invoices/<inv_id>/mark-unpaid', methods=['POST'])
@login_required
def api_invoice_mark_unpaid(inv_id):
    """Undo for a mistaken 'Paid'."""
    invs = _load_invoices()
    if inv_id not in invs:
        return jsonify({'error': 'Not found'}), 404
    invs[inv_id]['status'] = 'sent' if invs[inv_id].get('emailed_at') else 'draft'
    invs[inv_id].pop('paid_at', None)
    _save_invoices(invs)
    return jsonify({'ok': True})

# ── M2: what's happening right now (home page strip) ─────────────────────────
@app.route('/api/today-summary')
@login_required
def api_today_summary():
    from datetime import timedelta
    now   = sydney_now()
    view  = _sites_in_view(now)
    keys  = {(v['sid'], v['shift_date']) for v in view}
    arr   = load_json(ARRIVALS_FILE)
    cls   = load_json(CHECKLISTS_FILE)
    sc_of   = {(v['sid'], v['shift_date']): v['sc'] for v in view}
    checked = {(a.get('site_id'), _arrival_shift_date(a)) for a in arr
               if (a.get('site_id'), _arrival_shift_date(a)) in keys
               and _in_shift(sc_of[(a.get('site_id'), _arrival_shift_date(a))], _arrival_shift_date(a), a.get('arrived_at'))}
    done    = {(c.get('site_id'), c.get('date')) for c in cls
               if (c.get('site_id'), c.get('date')) in keys
               and _in_shift(sc_of[(c.get('site_id'), c.get('date'))], c.get('date'), c.get('submitted_at'))}
    today   = now.strftime('%Y-%m-%d')
    week0   = _this_week_dates()['mon']
    owing   = [(_invoice_state(i, today), _invoice_amount(i)) for i in _load_invoices().values()]
    overdue = [a for st, a in owing if st == 'overdue']
    started = [v for v in view if (_shift_start_dt(v['sc'], v['shift_date']) or now) <= now]
    return jsonify({
        'stores_now':     len(view),
        'stores_started': len(started),
        'next_start':     min((v['sc'].get('start_time', '') for v in view if v not in started and v['sc'].get('start_time')), default=''),
        'checked_in':     len(checked),
        'cleans_done':    len(done),
        'not_checked_in': len([v for v in started if (v['sid'], v['shift_date']) not in checked]),
        'overdue_count':  len(overdue),
        'overdue_amount': round(sum(overdue), 2),
        'outstanding_amount': round(sum(a for st, a in owing if st in ('unpaid', 'overdue')), 2),
        'short_cleans_week': sum(1 for c in cls if c.get('short_clean') and (c.get('date') or '') >= week0),
    })

@app.route('/api/invoices', methods=['POST'])
@login_required
def api_invoices_save():
    data = request.json or {}
    invs = _load_invoices()
    inv_id = data.get('id') or uuid.uuid4().hex[:8]
    data['id'] = inv_id
    if 'created_at' not in data:
        data['created_at'] = sydney_now().isoformat()
    data['updated_at'] = sydney_now().isoformat()
    invs[inv_id] = data
    _save_invoices(invs)
    return jsonify({'success': True, 'id': inv_id})

@app.route('/api/invoices/<inv_id>', methods=['DELETE'])
@login_required
def api_invoice_delete_new(inv_id):
    invs = _load_invoices()
    invs.pop(inv_id, None)
    _save_invoices(invs)
    return jsonify({'success': True})

@app.route('/api/invoices/<inv_id>/email', methods=['POST'])
@login_required
def api_invoice_email(inv_id):
    data     = request.json or {}
    to_email = (data.get('to_email') or '').strip()
    inv_html = data.get('html', '') or ''
    inv_num  = data.get('invoice_number', inv_id)
    text = re.sub(r'<(script|style)[^>]*>.*?</\1>', '', inv_html, flags=re.S | re.I)
    text = re.sub(r'<br\s*/?>|</(p|div|tr|h\d)>', '\n', text, flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    text = re.sub(r'\n\s*\n+', '\n\n', text).strip() or f'Invoice {inv_num} from Ridgeline Property Care.'
    try:
        mailer.send(to_email, f'Invoice {inv_num} — Ridgeline Property Care', text,
                    html=inv_html or None, kind='invoice')
        invs = _load_invoices()                     # remember it was sent
        if inv_id in invs:
            invs[inv_id]['emailed_to'] = to_email
            invs[inv_id]['emailed_at'] = sydney_now().isoformat()
            if _clean_date(data.get('due_date')):
                invs[inv_id]['due_date'] = _clean_date(data.get('due_date'))
            if invs[inv_id].get('status', 'draft') == 'draft':
                invs[inv_id]['status'] = 'sent'
            _save_invoices(invs)
        return jsonify({'success': True, 'to': to_email})
    except MailError as e:
        return jsonify({'error': str(e)}), 400

# ── Email: status, test, history, contact a client, send a cleaning report ────
@app.route('/api/email/status')
@login_required
def api_email_status():
    return jsonify(mailer.status())

@app.route('/api/email/test', methods=['POST'])
@login_required
def api_email_test():
    to = ((request.get_json() or {}).get('to') or mailer.user).strip()
    try:
        return jsonify(mailer.send(to, 'Test email from your Ridgeline app',
                                   'Email is working. Invoices and client messages will send from this address.',
                                   kind='test'))
    except MailError as e:
        return jsonify({'error': str(e)}), 400

@app.route('/api/email/history')
@login_required
def api_email_history():
    return jsonify(mailer.history(100))

@app.route('/api/clients/<cid>/email', methods=['POST'])
@login_required
def api_email_client(cid):
    client = next((c for c in load_json(CLIENTS_FILE) if c['id'] == cid), None)
    if not client:
        return jsonify({'error': 'Client not found'}), 404
    data    = request.get_json() or {}
    to      = (data.get('to') or client.get('email') or '').strip()
    message = (data.get('message') or '').strip()
    name    = (client.get('name') or '').split(' ')[0]
    body    = message if message.lower().startswith(('hi', 'hello', 'dear')) or not name else f'Hi {name},\n\n{message}'
    body   += f'\n\n— Ridgeline Property Care\n{BUSINESS_PHONE}'.rstrip()
    try:
        return jsonify(mailer.send(to, data.get('subject', ''), body if message else '', kind='client message'))
    except MailError as e:
        return jsonify({'error': str(e)}), 400

@app.route('/api/checklist/<cid>/email-report', methods=['POST'])
@login_required
def api_email_checklist_report(cid):
    cl = next((x for x in load_json(CHECKLISTS_FILE) if x['id'] == cid), None)
    if not cl:
        return jsonify({'error': 'Checklist not found'}), 404
    data = request.get_json() or {}
    to = (data.get('to') or '').strip()
    if not to:   # default: the client who owns this site
        owner = next((c for c in load_json(CLIENTS_FILE)
                      if c.get('active', True) and cl.get('site_id') in (c.get('sites') or []) and c.get('email')), None)
        to = owner['email'] if owner else ''
    site = cl.get('site_name') or cl.get('site_id', '')
    try:
        date_s = datetime.strptime(cl.get('date', ''), '%Y-%m-%d').strftime('%d/%m/%Y')
    except ValueError:
        date_s = cl.get('date', '')
    try:
        pdf = _build_checklist_pdf(cl, hide_employee=True, include_photos=True).read()
        body = (f"Hi,\n\nPlease find the cleaning report for {site} on {date_s} attached — "
                f"{cl.get('done_tasks', 0)} of {cl.get('total_tasks', 0)} tasks completed, with photos and manager sign-off.\n\n"
                f"You can also view every report any time in your client portal.\n\n"
                f"— Ridgeline Property Care\n{BUSINESS_PHONE}")
        res = mailer.send(to, f'Cleaning report — {site} — {date_s}', body,
                          attachments=[(f"Cleaning_Report_{cl.get('date','')}.pdf", pdf, 'application/pdf')],
                          kind='cleaning report')
        return jsonify(res)
    except MailError as e:
        return jsonify({'error': str(e)}), 400

# ── Automatic payment follow-ups (see followups.py) ───────────────────────────
from followups import FollowUps

def _invoice_amount(inv):
    sub   = sum(_num(i.get('total')) for i in inv.get('line_items') or [])
    after = max(0.0, sub - _num(inv.get('discount')))
    return round(after + after * _num(inv.get('gst_rate')) / 100, 2)

def _fu_list():
    out = []
    for inv in _load_invoices().values():
        bt = inv.get('bill_to') or {}
        out.append({'key': f"inv:{inv.get('id')}", 'number': inv.get('invoice_number', ''),
                    'customer': bt.get('company') or bt.get('contact') or '',
                    'email': inv.get('emailed_to') or bt.get('email', ''), 'amount': _invoice_amount(inv),
                    'due_date': inv.get('due_date', ''), 'paid': inv.get('status') == 'paid',
                    'emailed': bool(inv.get('emailed_at'))})
    return out

def _fu_mark_paid(key):
    inv_id = key.split(':', 1)[1]
    invs = _load_invoices()
    if inv_id not in invs:
        return False
    invs[inv_id]['status'] = 'paid'
    invs[inv_id]['paid_at'] = sydney_now().isoformat(timespec='seconds')
    _save_invoices(invs)
    return True

followups = FollowUps(
    mailer, os.path.join(DATA_DIR, 'followups.json'),
    {'list': _fu_list, 'mark_paid': _fu_mark_paid},
    {'name': 'Ridgeline Property Care', 'color': '#2e6b2e', 'logo_bg': '#000000', 'phone': BUSINESS_PHONE or '0458 749 281',
     'app_url': os.environ.get('APP_URL', 'https://ridgeline-rubbish-removal.onrender.com'),
     'bank': {'name': 'Robert Mackay', 'bsb': '062-121', 'account': '1077 3420'}},
    send_hour=8)

@app.route('/api/followups/pending')
@login_required
def api_followups_pending():
    return jsonify(followups.pending())

@app.route('/api/followups/<path:key>/answer', methods=['POST'])
@login_required
def api_followups_answer(key):
    body, status = followups.answer(key, bool((request.get_json(silent=True) or {}).get('paid')))
    return jsonify(body), status

@app.route('/api/followups/run', methods=['POST'])
@login_required
def api_followups_run():
    """Run today's payment check now (normally runs automatically at 8am Sydney)."""
    return jsonify(followups.run_daily(force=True))

# Start the 8am scheduler on Render (not during tests or local checks)
if os.environ.get('RENDER') or os.environ.get('FOLLOWUPS_SCHEDULER') == '1':
    followups.start_scheduler(os.path.join(DATA_DIR, 'followups.lock'))

# ─────────────────────────────────────────────────────────────────────────────
if __name__ == '__main__':
    ensure_dirs()
    app.run(debug=True, port=5003)

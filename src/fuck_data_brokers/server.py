"""Localhost HTTP server, JSON REST API, and background automation daemon."""

import http.server
import json
import os
import socketserver
import threading
import time
import urllib.parse
from pathlib import Path

from . import attention, clock, errors, formcheck, inbound, laws, outbound, person, records, roster, storage, tracker


DASHBOARD_FILE = Path(__file__).resolve().parent / 'dashboard.html'
FAVICON_FILE = Path(__file__).resolve().parent / 'favicon.svg'
DEFAULT_CONFIG = {
    'limit': 20,
    'interval': 3600,
    'transport': 'sandbox',
    'maps_user': '',
    'auto_send': False,
    'auto_inbox': False,
    'auto_check_forms': True,
    'auto_noid': True,
    'auto_verify_links': False,
    'watchdog_days': tracker.AGAIN_DAYS,
}


def get_config(state):
    """Return merged automation configuration from state['config']."""
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(state.get('config') or {})
    return cfg


def update_config(state, patch):
    """Validate and store automation config updates on state['config']."""
    cfg = state.setdefault('config', {})
    if 'limit' in patch:
        cfg['limit'] = max(1, min(500, int(patch['limit'])))
    if 'interval' in patch:
        cfg['interval'] = max(60, min(86400, int(patch['interval'])))
    if 'transport' in patch and patch['transport'] in ('smtp', 'sendmail', 'sandbox'):
        cfg['transport'] = patch['transport']
    if 'maps_user' in patch:
        cfg['maps_user'] = str(patch['maps_user'] or '').strip()
    for flag in ('auto_send', 'auto_inbox', 'auto_check_forms', 'auto_noid', 'auto_verify_links'):
        if flag in patch:
            cfg[flag] = bool(patch[flag])
    if 'watchdog_days' in patch:
        cfg['watchdog_days'] = max(7, min(730, int(patch['watchdog_days'])))
    return get_config(state)


class DaemonController:
    """Manages the background automation loop and in-memory session credentials."""

    def __init__(self, interval=3600, enabled=True):
        self.interval = max(60, int(interval))
        self.enabled = enabled
        self.paused = False
        self.running_now = False
        self.last_run_at = 0
        self.next_run_at = (time.time() + self.interval) if enabled else 0
        self.last_summary = None
        self.last_error = ''
        self.history = []
        self.password = os.environ.get('FDB_SMTP_PASS') or ''
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None

    def start(self):
        if not self.enabled or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name='fdb-daemon', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _loop(self):
        while not self._stop.is_set():
            wait = max(1.0, self.next_run_at - time.time()) if self.next_run_at else self.interval
            self._wake.wait(timeout=min(wait, 30.0))
            self._wake.clear()
            if self._stop.is_set():
                break
            if not self.paused and self.next_run_at and time.time() >= self.next_run_at:
                self.run_once()

    def run_once(self):
        """Execute one full automation cycle under storage.one_at_a_time()."""
        with self._lock:
            if self.running_now:
                return {'status': 'already_running'}
            self.running_now = True
        try:
            with storage.one_at_a_time():
                state = storage.load()
                cfg = get_config(state)
                self.interval = cfg['interval']
                if not state.get('profile'):
                    summary = {'skipped': 'Profile not configured yet.'}
                else:
                    summary = tracker.routine(
                        state,
                        limit=cfg['limit'],
                        send=cfg['auto_send'],
                        read=cfg['auto_inbox'],
                        password=self.password or None,
                        transport=cfg['transport'],
                        auto_check_forms=cfg['auto_check_forms'],
                        auto_verify_links=cfg['auto_verify_links'],
                        auto_noid=cfg['auto_noid'],
                    )
                    storage.save(state)
            self.last_run_at = time.time()
            self.next_run_at = self.last_run_at + self.interval
            self.last_summary = summary
            self.last_error = ''
            self.history = ([{'at': self.last_run_at, 'summary': summary}] + self.history)[:20]
            return summary
        except Exception as problem:
            self.last_run_at = time.time()
            self.next_run_at = self.last_run_at + self.interval
            self.last_error = str(problem)[:300]
            self.history = ([{'at': self.last_run_at, 'error': self.last_error}] + self.history)[:20]
            return {'error': self.last_error}
        finally:
            with self._lock:
                self.running_now = False

    def status(self):
        return {
            'enabled': self.enabled,
            'paused': self.paused,
            'running_now': self.running_now,
            'interval': self.interval,
            'last_run_at': self.last_run_at,
            'next_run_at': self.next_run_at,
            'last_summary': self.last_summary,
            'last_error': self.last_error,
            'history': self.history,
            'credentials_set': bool(self.password),
        }


def _strip_prefix(path):
    """Support direct root (/) or Apache reverse-proxy prefix (/fdb/)."""
    clean = urllib.parse.urlsplit(path).path
    if clean == '/fdb':
        return '/'
    if clean.startswith('/fdb/'):
        return clean[4:]
    return clean


def _app_links(state):
    raw = os.environ.get('FDB_APP_LINKS', '').strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return parsed
        except ValueError:
            pass
    links = (state.get('config') or {}).get('app_links')
    return links if isinstance(links, list) else []


def _status_payload(state, daemon):
    st = tracker.status(state) if state.get('profile') else {
        'you': '', 'brokers_known': len(state.get('brokers', {})),
        'brokers_with_email': sum(1 for b in state.get('brokers', {}).values() if b.get('email')),
        'requests': len(state.get('requests', {})), 'by_state': {}, 'overdue': 0,
        'work_contact_sellers': 'written to' if state.get('business') else 'not written to',
        'note': 'Complete profile setup to begin.',
    }
    wd = tracker.watchdog_summary(state)
    return {
        'status': st,
        'profile_ready': bool(state.get('profile')),
        'config': get_config(state),
        'app_links': _app_links(state),
        'daemon': daemon.status(),
        'counts': {
            'attention': len(attention.open_items(state)),
            'forms': sum(1 for r in state.get('requests', {}).values() if records.form_waiting(r)),
            'unsent': len(records.unsent(state)),
            'watchdog_due': wd['due_now'],
            'repeat_offenders': len(wd['repeat_offenders']),
        },
    }


def handle_api(method, path, query, body_bytes, daemon):
    """Pure request dispatcher for /api/... routes; returns (http_status, payload_dict)."""
    clean = _strip_prefix(path)
    if method == 'POST' and clean == '/api/inbound/maps':
        with storage.one_at_a_time():
            state = storage.load()
            res = inbound.ingest_raw(state, body_bytes)
            storage.save(state)
        return 200, res

    payload = {}
    if body_bytes:
        try:
            payload = json.loads(body_bytes.decode('utf-8'))
        except ValueError:
            return 400, {'error': 'Invalid JSON body.'}

    if method == 'POST' and clean == '/api/daemon' and payload.get('action') == 'run':
        return 200, {'summary': daemon.run_once(), 'daemon': daemon.status()}

    with storage.one_at_a_time():
        state = storage.load()
        if method == 'GET':
            if clean == '/api/status':
                return 200, _status_payload(state, daemon)
            if clean == '/api/attention':
                items = attention.queue(state)
                open_list = [i for i in items if i.get('status') == 'open']
                recent = sorted([i for i in items if i.get('status') != 'open'],
                                key=lambda i: i.get('resolved_at', 0), reverse=True)[:20]
                return 200, {'open': sorted(open_list, key=lambda i: i.get('created_at', 0), reverse=True), 'recent': recent}
            if clean == '/api/forms':
                profile = state.get('profile') or {}
                emails = person.lookup_emails(profile) if profile else []
                rows = []
                for r in state.get('requests', {}).values():
                    if not records.form_waiting(r):
                        continue
                    broker = state.get('brokers', {}).get(r['broker'], {})
                    rows.append({
                        'ref': r['ref'],
                        'broker': broker.get('name', r['broker']),
                        'form_url': formcheck.request_form(state, r),
                        'reminded': bool(r.get('reminded')),
                        'form_check': r.get('form_check'),
                        'form_check_error': r.get('form_check_error', ''),
                        'body': r.get('body', ''),
                        'enter': {
                            'name': profile.get('name', ''),
                            'emails': emails,
                            'city': profile.get('city', ''),
                            'region': profile.get('region', ''),
                            'country': profile.get('country', ''),
                        },
                    })
                return 200, {'forms': rows}
            if clean == '/api/requests':
                q = (query.get('q', [''])[0] or '').strip().lower()
                st_filter = (query.get('state', [''])[0] or '').strip().lower()
                page = max(1, int(query.get('page', ['1'])[0] or 1))
                all_rows = (query.get('all', [''])[0] or '').strip().lower() in ('1', 'true', 'yes')
                size = max(1, min(200, int(query.get('size', ['50'])[0] or 50)))
                rows = []
                for r in state.get('requests', {}).values():
                    broker = state.get('brokers', {}).get(r['broker'], {})
                    name = broker.get('name', r['broker'])
                    if st_filter == 'complaint_filed':
                        if not r.get('complaint_filed'):
                            continue
                    elif st_filter == 'final_notice':
                        if 'final_notice' not in (r.get('answers') or []):
                            continue
                    elif st_filter and r.get('state') != st_filter:
                        continue
                    if q and q not in name.lower() and q not in r['ref'].lower() and q not in (r.get('their_ref') or '').lower():
                        continue
                    rows.append({
                        'ref': r['ref'],
                        'broker': name,
                        'broker_email': broker.get('email', ''),
                        'state': r['state'],
                        'state_label': tracker.STATE_WORDS.get(r['state'], r['state']),
                        'sent_at': r.get('sent_at', 0),
                        'sent_day': clock.day(r['sent_at']) if r.get('sent_at') else '',
                        'due_at': r.get('due_at', 0),
                        'due_day': clock.day(r['due_at']) if r.get('due_at') else '',
                        'their_ref': r.get('their_ref', ''),
                        'cycle': r.get('cycle', 1),
                        'complaint_filed': bool(r.get('complaint_filed')),
                        'repeat_offender': bool(r.get('repeat_offender') or broker.get('repeat_offender')),
                    })
                rows.sort(key=lambda r: (r['broker'].lower(), r['sent_at'], r['ref']))
                total = len(rows)
                if all_rows:
                    return 200, {'total': total, 'page': 1, 'pages': 1, 'rows': rows}
                pages_n = max(1, -(-total // size))
                page = min(page, pages_n)
                return 200, {'total': total, 'page': page, 'pages': pages_n, 'rows': rows[(page - 1) * size:page * size]}
            if clean.startswith('/api/requests/'):
                ref = clean.split('/', 3)[3]
                req = state.get('requests', {}).get(ref)
                if not req:
                    return 404, {'error': 'Request not found.'}
                broker = state.get('brokers', {}).get(req['broker'], {})
                return 200, {'request': req, 'broker': broker, 'state_label': tracker.STATE_WORDS.get(req['state'], req['state'])}
            if clean == '/api/brokers':
                q = (query.get('q', [''])[0] or '').strip().lower()
                found = roster.find_brokers(state, q)
                return 200, {**found, 'business': bool(state.get('business')), 'skip': state.get('skip', [])}
            if clean == '/api/watchdog':
                return 200, tracker.watchdog_summary(state)
            if clean == '/api/unsent':
                return 200, {'unsent': records.unsent(state), 'held': tracker.held(state)}
            if clean == '/api/profile':
                return 200, {'profile': state.get('profile'), 'places': {k: v[0] for k, v in laws.PLACES.items()}}
            return 404, {'error': 'Unknown endpoint.'}

        if method == 'POST':
            if clean == '/api/attention/resolve':
                params = {k: v for k, v in payload.items() if k not in ('id', 'action')}
                res = attention.resolve_item(state, payload.get('id', ''), payload.get('action', ''), **params)
                storage.save(state)
                return 200, res
            if clean == '/api/forms/action':
                ref, action = payload.get('ref', ''), payload.get('action', '')
                if action == 'check':
                    res = formcheck.form_check(state, ref, payload.get('url', ''))
                elif action == 'sent':
                    res = {'marked': tracker.record_sent(state, [ref])}
                elif action == 'noid':
                    res = tracker.form_demands_id(state, ref)
                elif action == 'refuse_info':
                    res = tracker.form_refuses_extra(state, ref)
                elif action == 'broken_form':
                    res = tracker.form_broken(state, ref)
                elif action == 'skip':
                    res = tracker.skip_form(state, ref)
                else:
                    return 400, {'error': 'Unknown form action.'}
                storage.save(state)
                return 200, res
            if clean.startswith('/api/requests/') and clean.endswith('/theirs'):
                ref = clean.split('/', 4)[3]
                req = tracker.set_their_ref(state, ref, payload.get('their_ref', ''))
                storage.save(state)
                return 200, {'request': req}
            if clean == '/api/brokers/action':
                action = payload.get('action', '')
                if action == 'add':
                    res = {'added': roster.add_broker(state, payload.get('name', ''), payload.get('email', ''), payload.get('website', ''))}
                elif action in ('skip', 'unskip'):
                    res = roster.skip_brokers(state, payload.get('text', ''), undo=(action == 'unskip'))
                elif action == 'business':
                    res = roster.business(state, bool(payload.get('on')))
                else:
                    return 400, {'error': 'Unknown broker action.'}
                storage.save(state)
                return 200, res
            if clean == '/api/unsent/dismiss':
                ref = (payload.get('ref') or '').strip()
                label = (payload.get('label') or '').strip()
                req = state['requests'].get(ref)
                if not req:
                    raise errors.Oops('No request with reference ' + str(ref) + '.')
                if label == 'request' or (not label and req['state'] == 'draft' and not req.get('sent_at')):
                    roster.skip_brokers(state, ref)
                    dismissed = [ref + ' (request)']
                else:
                    dismissed = records.clear_mail(state, records.follow_up(state, ref, label, 'dismiss'), sent=False)
                storage.save(state)
                return 200, {'dismissed': dismissed}
            if clean == '/api/send':
                cfg = get_config(state)
                ref = (payload.get('ref') or '').strip()
                label = (payload.get('label') or '').strip()
                sent = tracker.send_all(
                    state,
                    limit=int(payload.get('limit') or cfg['limit']),
                    password=daemon.password or None,
                    transport=payload.get('transport') or cfg['transport'],
                    maps_user=cfg.get('maps_user', ''),
                    only=(ref, label) if ref else None,
                )
                storage.save(state)
                return 200, {'sent': sent}
            if clean == '/api/inbox':
                missing = []
                found = inbound.inbox(state, password=daemon.password or None, missing=missing)
                storage.save(state)
                return 200, {'new_replies': len(found), 'replies': found, 'missing_folders': missing}
            if clean == '/api/profile':
                saved = person.set_profile(
                    state, payload.get('name', ''), payload.get('email', ''),
                    payload.get('city', ''), payload.get('region', ''), payload.get('country', ''),
                    payload.get('place', 'anywhere'), payload.get('email2', ''),
                    bool(payload.get('reply_only')), payload.get('alias_domain', ''),
                )
                rewritten = tracker.redraft(state)
                storage.save(state)
                return 200, {'profile': saved, 'rewritten': rewritten}
            if clean == '/api/credentials':
                daemon.password = str(payload.get('password') or '')
                return 200, {'credentials_set': bool(daemon.password)}
            if clean == '/api/daemon':
                action = payload.get('action', '')
                if action == 'pause':
                    daemon.paused = True
                    return 200, {'daemon': daemon.status()}
                if action == 'resume':
                    daemon.paused = False
                    daemon.next_run_at = time.time() + daemon.interval
                    daemon._wake.set()
                    return 200, {'daemon': daemon.status()}
                if action == 'config':
                    cfg = update_config(state, payload)
                    daemon.interval = cfg['interval']
                    storage.save(state)
                    return 200, {'config': cfg, 'daemon': daemon.status()}
                return 400, {'error': 'Unknown daemon action.'}
            if clean == '/api/letters':
                made = tracker.prepare(state, limit=int(payload.get('limit') or 20), match=payload.get('match', ''))
                storage.save(state)
                return 200, {'written': len(made)}
            return 404, {'error': 'Unknown endpoint.'}

    return 405, {'error': 'Method not allowed.'}


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(daemon):
    class FdbHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, code, data):
            body = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _origin_ok(self):
            origin = self.headers.get('Origin') or ''
            if not origin:
                return True
            host = (urllib.parse.urlparse(origin).hostname or '').lower()
            req_host = (self.headers.get('Host') or '').split(':')[0].lower()
            return host in ('localhost', '127.0.0.1', '::1', req_host)

        def do_GET(self):
            clean = _strip_prefix(self.path)
            if clean == '/favicon.svg':
                if FAVICON_FILE.exists():
                    raw = FAVICON_FILE.read_bytes()
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/svg+xml; charset=utf-8')
                    self.send_header('Content-Length', str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self._send_json(404, {'error': 'favicon.svg not found'})
                return
            if clean in ('/', '/index.html'):
                if DASHBOARD_FILE.exists():
                    raw = DASHBOARD_FILE.read_bytes()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Content-Length', str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self._send_json(404, {'error': 'dashboard.html not found'})
                return
            if clean.startswith('/api/'):
                try:
                    query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                    code, data = handle_api('GET', self.path, query, b'', daemon)
                    self._send_json(code, data)
                except errors.Oops as problem:
                    self._send_json(400, {'error': str(problem)})
                except Exception as problem:
                    self._send_json(500, {'error': str(problem)})
                return
            self._send_json(404, {'error': 'Not found'})

        def do_POST(self):
            if not self._origin_ok():
                self._send_json(403, {'error': 'Forbidden origin.'})
                return
            length = int(self.headers.get('Content-Length') or 0)
            if length > 5 * 1024 * 1024:
                self._send_json(413, {'error': 'Payload too large.'})
                return
            body = self.rfile.read(length) if length else b''
            try:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                code, data = handle_api('POST', self.path, query, body, daemon)
                self._send_json(code, data)
            except errors.Oops as problem:
                self._send_json(400, {'error': str(problem)})
            except Exception as problem:
                self._send_json(500, {'error': str(problem)})

    return FdbHandler


def serve(host='127.0.0.1', port=8420, interval=3600, enable_daemon=True):
    """Start the web dashboard server and background automation daemon."""
    daemon = DaemonController(interval=interval, enabled=enable_daemon)
    daemon.start()
    httpd = ThreadingHTTPServer((host, int(port)), make_handler(daemon))
    print('fuck_data_brokers dashboard listening on http://' + host + ':' + str(port) + '/')
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        daemon.stop()
        httpd.server_close()
    return 0

"""Persistent attention queue and safe automation helpers for broker pushback."""

import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request

from . import addresses, clock, errors, formcheck, laws, person, records


LINK_RE = re.compile(r'https?://[^\s<>"\'\)\]]+', re.IGNORECASE)
EMAIL_RE = re.compile(r'(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+', re.IGNORECASE)
AI_MODEL = 'gemini-2.5-flash'


def queue(state):
    """Return the persistent attention queue list on state."""
    return state.setdefault('attention', [])


def open_items(state):
    """Return all unresolved attention items, newest first."""
    return sorted([item for item in queue(state) if item.get('status') == 'open'],
                  key=lambda item: item.get('created_at', 0), reverse=True)


def find_item(state, att_id):
    """Find an attention item by ID or raise Oops."""
    for item in queue(state):
        if item.get('id') == att_id:
            return item
    raise errors.Oops('No attention item with id ' + str(att_id) + '.')


def _add_item(state, kind, ref='', broker='', **fields):
    """Append a new open attention item, deduplicating active items of the same (kind, ref, key)."""
    items = queue(state)
    dedup_key = fields.get('dedup_key', '')
    for existing in items:
        if existing.get('status') == 'open' and existing.get('kind') == kind and existing.get('ref', '') == ref:
            if not dedup_key or existing.get('dedup_key', '') == dedup_key:
                return existing
    item = {
        'id': 'att-' + secrets.token_hex(4),
        'kind': kind,
        'ref': ref,
        'broker': broker,
        'status': 'open',
        'created_at': clock.now(),
        **fields,
    }
    items.append(item)
    return item


def _broker_name(state, ref):
    req = state.get('requests', {}).get(ref) or {}
    return (state.get('brokers', {}).get(req.get('broker', '')) or {}).get('name', req.get('broker', ''))


def _unwrap_redirect(url):
    """Unwrap common email redirect wrappers (Google / Outlook SafeLinks) to the target URL."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or '').lower()
    qs = urllib.parse.parse_qs(parsed.query)
    if host.endswith('google.com') and parsed.path == '/url':
        target = (qs.get('q') or qs.get('url') or [''])[0]
        if target.startswith(('http://', 'https://')):
            return target
    if host.endswith('.safelinks.protection.outlook.com'):
        target = (qs.get('url') or [''])[0]
        if target.startswith(('http://', 'https://')):
            return target
    return url


def extract_links(text, broker):
    """Extract URLs from a reply and tag whether each is on the broker's own domain."""
    from . import inbound
    broker_domains = formcheck.their_domains(broker)
    email_dom = addresses.email_domain(broker.get('email'))
    if email_dom and email_dom not in inbound.SHARED_MAIL:
        broker_domains.add(email_dom)
    seen, found = set(), []
    for raw in LINK_RE.findall(str(text or '')):
        url = _unwrap_redirect(raw.rstrip('.,;:!?'))
        if url in seen:
            continue
        seen.add(url)
        host = (urllib.parse.urlparse(url).hostname or '').lower()
        safe = bool(host) and any(inbound.under(host, dom) for dom in broker_domains if dom)
        found.append({'url': url, 'host': host, 'safe_same_domain': safe})
    return found


def verify_link(url, broker, fetch=None, allow_external=False):
    """Fetch a confirmation link safely (same-domain only by default, no cookies)."""
    parsed = urllib.parse.urlparse(str(url or '').strip())
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise errors.Oops('Invalid verification URL.')
    from . import inbound
    host = parsed.hostname.lower()
    broker_domains = formcheck.their_domains(broker)
    email_dom = addresses.email_domain(broker.get('email'))
    if email_dom and email_dom not in inbound.SHARED_MAIL:
        broker_domains.add(email_dom)
    safe = any(inbound.under(host, dom) for dom in broker_domains if dom)
    if not safe and not allow_external:
        raise errors.Oops('Refused to open external domain ' + host + ' automatically; verify manually or allow external.')

    def _default_fetch(target):
        req = urllib.request.Request(target, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read(32768).decode('utf-8', 'replace')
            return resp.status, resp.geturl(), body

    try:
        status, final_url, body = (fetch or _default_fetch)(url)
        title_m = re.search(r'<title[^>]*>(.*?)</title>', body, re.I | re.S)
        title = ' '.join(title_m.group(1).split())[:120] if title_m else ''
        return {'ok': 200 <= status < 400, 'status': status, 'final_url': final_url, 'title': title, 'safe_same_domain': safe}
    except (urllib.error.URLError, OSError, ValueError) as problem:
        return {'ok': False, 'status': 0, 'final_url': url, 'title': '', 'error': str(problem)[:200], 'safe_same_domain': safe}


def ai_triage_reply(text, fetch=None):
    """Optionally classify an unclear reply using Gemini REST API if FDB_LLM_API_KEY or GEMINI_API_KEY is set."""
    api_key = os.environ.get('FDB_LLM_API_KEY') or os.environ.get('GEMINI_API_KEY') or ''
    if not api_key or not str(text or '').strip():
        return None
    from . import replies
    kinds = [k for k in replies.MEANING if k != 'unclear']
    prompt = (
        'Classify this data-broker email reply into exactly one of these kinds: '
        + ', '.join(kinds)
        + '.\nAlso optionally provide a short 2-8 word lowercase generalizable phrase from the reply (no names, emails, or ticket numbers) '
        'suitable for a substring rule, and a confidence 0.0-1.0.\n'
        'Respond ONLY with JSON: {"kind":"...","phrase":"...","confidence":0.0,"reason":"..."}\n\n'
        'Reply:\n' + str(text)[:3000]
    )
    payload = json.dumps({
        'contents': [{'parts': [{'text': prompt}]}],
        'generationConfig': {'responseMimeType': 'application/json', 'temperature': 0.1},
    }).encode('utf-8')
    url = 'https://generativelanguage.googleapis.com/v1beta/models/' + AI_MODEL + ':generateContent?key=' + urllib.parse.quote(api_key)

    def _call():
        req = urllib.request.Request(url, data=payload, headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode('utf-8'))

    try:
        raw = (fetch or _call)()
        candidate = raw['candidates'][0]['content']['parts'][0]['text']
        parsed = json.loads(candidate)
        kind = str(parsed.get('kind', '')).strip()
        if kind not in kinds:
            return None
        return {
            'kind': kind,
            'phrase': str(parsed.get('phrase', '')).strip()[:120],
            'confidence': float(parsed.get('confidence', 0.0)),
            'reason': str(parsed.get('reason', '')).strip()[:200],
        }
    except Exception:
        return None


def record_unclear(state, ref, text, ai_suggestion=None):
    """Persist an unclear reply in the attention queue."""
    return _add_item(
        state, 'unclear', ref=ref, broker=_broker_name(state, ref),
        text=str(text)[:4000], ai_suggestion=ai_suggestion or ai_triage_reply(text),
        dedup_key=str(hash(str(text)[:200])),
    )


def record_click_link(state, ref, text):
    """Persist a click_link reply with extracted links and safety badges."""
    req = state.get('requests', {}).get(ref) or {}
    broker = state.get('brokers', {}).get(req.get('broker', '')) or {}
    links = extract_links(text, broker)
    return _add_item(
        state, 'click_link', ref=ref, broker=_broker_name(state, ref),
        text=str(text)[:4000], links=links,
        dedup_key=links[0]['url'] if links else str(hash(str(text)[:200])),
    )


def record_moved_untrusted(state, ref, text):
    """Persist a moved reply whose new address is not on the broker's own domain."""
    candidates = sorted(set(EMAIL_RE.findall(str(text or '').lower())))
    return _add_item(
        state, 'moved_untrusted', ref=ref, broker=_broker_name(state, ref),
        text=str(text)[:4000], candidates=candidates,
    )


def record_unmatched_email(state, ref='', broker='', sender='', subject='', text='', reason='', reads_as=''):
    """Persist an unmatched, stranger, or unconfirmed inbound email so it is never lost."""
    dedup = '|'.join((str(sender), str(subject)[:80], str(reason)[:40]))
    return _add_item(
        state, 'unmatched_email', ref=ref or '', broker=broker or _broker_name(state, ref),
        sender=sender, subject=subject, text=str(text)[:4000], reason=reason, reads_as=reads_as,
        dedup_key=dedup,
    )


def sync_complaints(state, complaints):
    """Ensure ready regulator complaints appear in the attention queue unless already filed/dismissed."""
    added = []
    for comp in complaints:
        ref = comp.get('ref', '')
        req = state.get('requests', {}).get(ref) or {}
        if req.get('complaint_filed') or req.get('complaint_dismissed'):
            continue
        already = any(i.get('kind') == 'complaint' and i.get('ref') == ref and i.get('status') in ('open', 'resolved', 'dismissed') for i in queue(state))
        if not already:
            added.append(_add_item(
                state, 'complaint', ref=ref, broker=comp.get('broker', ''),
                why=comp.get('why', ''), regulator=comp.get('regulator', ''),
                how=comp.get('how', ''), include=comp.get('include', ''),
            ))
    return added


def auto_check_forms(state, limit=10, auto_noid=True):
    """Automatically inspect pending web forms and convert ID-wall forms when email fallback exists."""
    from . import tracker
    checked, converted, failed = [], [], []
    waiting = [r for r in state.get('requests', {}).values()
               if records.form_waiting(r) and not r.get('form_check') and not r.get('form_check_error')]
    for req in waiting[:max(0, limit)]:
        try:
            found = formcheck.form_check(state, req['ref'])
            checked.append(req['ref'])
            needs = set(found.get('needs') or ())
            if auto_noid and ('identity document' in needs or 'photo of you' in needs):
                res = tracker.form_demands_id(state, req['ref'])
                converted.append({'ref': req['ref'], 'broker': res.get('broker', ''), 'meaning': res.get('meaning', '')})
        except errors.Oops as problem:
            req['form_check_error'] = str(problem)[:200]
            failed.append({'ref': req['ref'], 'error': req['form_check_error']})
    return {'checked': checked, 'converted_noid': converted, 'failed': failed}


def auto_verify_safe_links(state, fetch=None):
    """Verify open click_link items that have exactly one safe same-domain link."""
    verified = []
    for item in open_items(state):
        if item.get('kind') != 'click_link':
            continue
        safe_links = [l for l in item.get('links') or [] if l.get('safe_same_domain')]
        if len(safe_links) == 1:
            req = state.get('requests', {}).get(item.get('ref', ''))
            broker = state.get('brokers', {}).get(req.get('broker', ''), {}) if req else {}
            res = verify_link(safe_links[0]['url'], broker, fetch=fetch)
            if res.get('ok'):
                item['status'] = 'resolved'
                item['resolution'] = 'auto_verified:' + str(res.get('status'))
                item['resolved_at'] = clock.now()
                item['verify_result'] = res
                if req:
                    records.log(req, 'Auto-verified same-domain confirmation link (' + str(res.get('status')) + ').')
                verified.append({'id': item['id'], 'ref': item.get('ref', ''), **res})
    return verified


def apply_manual_classification(state, ref, kind, text='', teach_phrase=''):
    """Apply a user-chosen classification to a request (with optional teach rule)."""
    from . import outbound, replies, templates, tracker
    if kind not in replies.MEANING or kind == 'unclear':
        raise errors.Oops('Invalid classification kind: ' + str(kind))
    req = state.get('requests', {}).get(ref)
    if not req:
        raise errors.Oops('No request with reference ' + str(ref) + '.')
    if teach_phrase:
        replies.teach(state, kind, teach_phrase)
        if text:
            return replies.read_reply(state, ref, text)

    profile = person.need_profile(state)
    broker = state['brokers'][req['broker']]
    mine = person.for_broker(profile, broker)
    result = {'ref': ref, 'broker': broker['name'], 'kind': kind, 'meaning': replies.MEANING[kind], 'answer': None}
    records.log(req, 'Classified manually as: ' + kind + '.')
    if kind in ('done', 'no_record', 'bounced'):
        records.clear_mail(state, lambda m: m['ref'] == ref, sent=False)
        req['state'] = kind
        outbound.maps_cleanup_request(state, req)
    elif kind == 'received':
        if req['state'] == 'sent':
            req['state'] = 'acknowledged'
    elif kind == 'use_form':
        records.clear_mail(state, lambda m: m['ref'] == ref, sent=False)
        if addresses.form_url(broker):
            req.update(state='form', via='form', body=templates.form_text(mine, req['law'], ref))
    elif kind == 'click_link':
        record_click_link(state, ref, text)
    elif kind in templates.ANSWERS:
        records.clear_mail(state, lambda m: m['ref'] == ref, sent=False)
        if kind in req['answers'] or 'final_notice' in req['answers']:
            req['state'] = 'refused'
            if 'final_notice' not in req['answers'] and laws.REGULATOR[req['law']][0]:
                subject, body = templates.final_notice(mine, broker, req['law'], req)
                req['answers'].append('final_notice')
                req['notice_due'] = clock.now() + laws.NOTICE_DAYS * clock.DAY
                draft = records.queue(state, mine, broker, ref, 'final-notice', subject, body) if broker.get('email') else ''
                result['answer'] = {'to': broker.get('email', ''), 'subject': subject, 'body': body, 'draft': draft, 'kind': 'final_notice'}
                records.log(req, 'Final notice written. They have ' + str(laws.NOTICE_DAYS) + ' days.')
        else:
            subject, body = templates.answer_letter(mine, broker, req['law'], req, kind)
            req['answers'].append(kind)
            req['state'] = 'answered'
            draft = records.queue(state, mine, broker, ref, 'answer-' + kind, subject, body) if broker.get('email') else ''
            result['answer'] = {'to': broker.get('email', ''), 'subject': subject, 'body': body, 'draft': draft, 'kind': kind}
            records.log(req, 'Answer written (' + kind + ').')
    elif kind == 'moved':
        emails = sorted(set(EMAIL_RE.findall(str(text or '').lower())))
        if emails:
            broker['email'] = emails[0]
            req.update(state='draft', draft=outbound.write_draft(mine, emails[0], req['subject'], req['body'], ref, 'request'))
            result['meaning'] += ' Reassigned to ' + emails[0] + '.'
    return result


def resolve_item(state, att_id, action, **params):
    """Resolve or dismiss an attention item via 1-click dashboard action."""
    from . import outbound, replies
    item = find_item(state, att_id)
    if action == 'dismiss':
        item['status'] = 'dismissed'
        item['resolution'] = 'dismissed'
        item['resolved_at'] = clock.now()
        if item.get('kind') == 'complaint' and item.get('ref') in state.get('requests', {}):
            state['requests'][item['ref']]['complaint_dismissed'] = clock.now()
        return {'item': item}

    kind = item.get('kind')
    ref = item.get('ref', '')
    if kind == 'unclear' or (kind == 'click_link' and action == 'resolve' and params.get('classify_as')):
        chosen = params.get('classify_as', '')
        teach_phrase = params.get('teach_phrase', '')
        res = apply_manual_classification(state, ref, chosen, item.get('text', ''), teach_phrase=teach_phrase)
        item['status'] = 'resolved'
        item['resolution'] = 'classified:' + chosen
        item['resolved_at'] = clock.now()
        return {'item': item, 'result': res}

    if kind == 'click_link':
        url = params.get('url') or next((l['url'] for l in item.get('links') or [] if l.get('safe_same_domain')), '')
        if not url:
            raise errors.Oops('No URL provided to verify.')
        req = state.get('requests', {}).get(ref)
        broker = state.get('brokers', {}).get(req.get('broker', ''), {}) if req else {}
        res = verify_link(url, broker, allow_external=bool(params.get('allow_external')))
        item['verify_result'] = res
        if res.get('ok'):
            item['status'] = 'resolved'
            item['resolution'] = 'verified:' + str(res.get('status'))
            item['resolved_at'] = clock.now()
            if req:
                records.log(req, 'Verified confirmation link (' + str(res.get('status')) + '): ' + url[:100])
        return {'item': item, 'result': res}

    if kind == 'unmatched_email':
        target_ref = params.get('ref') or ref
        if not target_ref:
            raise errors.Oops('Select a request reference to attach this email to.')
        res = replies.read_reply(state, target_ref, item.get('text', ''))
        item['status'] = 'resolved'
        item['resolution'] = 'attached:' + target_ref + ':' + res.get('kind', '')
        item['resolved_at'] = clock.now()
        return {'item': item, 'result': res}

    if kind == 'moved_untrusted':
        new_email = str(params.get('email', '')).strip().lower()
        if not new_email or '@' not in new_email:
            raise errors.Oops('Provide a valid email address.')
        req = state.get('requests', {}).get(ref)
        if not req:
            raise errors.Oops('No request with reference ' + str(ref) + '.')
        broker = state['brokers'][req['broker']]
        profile = person.for_broker(person.need_profile(state), broker)
        broker['email'] = new_email
        req.update(state='draft', draft=outbound.write_draft(profile, new_email, req['subject'], req['body'], ref, 'request'))
        records.log(req, 'Accepted moved broker email: ' + new_email)
        item['status'] = 'resolved'
        item['resolution'] = 'moved:' + new_email
        item['resolved_at'] = clock.now()
        return {'item': item}

    if kind == 'complaint':
        req = state.get('requests', {}).get(ref)
        if req:
            req['complaint_filed'] = clock.now()
            records.log(req, 'Regulator complaint marked as filed.')
        item['status'] = 'resolved'
        item['resolution'] = 'filed'
        item['resolved_at'] = clock.now()
        return {'item': item}

    raise errors.Oops('Unsupported action for attention item kind: ' + str(kind))

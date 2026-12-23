"""Each request from draft to done: writing, sending, chasing, the whole routine, and where things stand."""

import os
import smtplib

from . import addresses, attention, clock, errors, formcheck, inbound, laws, outbound, pages, person, records, replies, roster, storage, templates


def watchdog_days(state):
    """Configured re-check interval in days for completed brokers (default AGAIN_DAYS)."""
    raw = (state.get('config') or {}).get('watchdog_days', AGAIN_DAYS)
    try:
        return max(7, min(730, int(raw)))
    except (TypeError, ValueError):
        return AGAIN_DAYS


def prepare(state, limit=20, match='', forms=False, everything=False):
    """Write first letters for brokers that have an email address and no request yet. `match` keeps it to
    brokers whose name contains that text. With `forms`, it is the brokers with no email address instead."""
    profile, law = person.need_profile(state), person.law_of(state)
    # A broker that said "done" or "nothing here" is asked again after watchdog_days: they buy the same data again.
    cadence = watchdog_days(state)
    asked = {r['broker'] for r in state['requests'].values() if forms or r['state'] not in ('done', 'no_record') or r['sent_at'] > clock.now() - cadence * clock.DAY}
    asked |= {state['brokers'][key].get('same_as') for key in asked if key in state['brokers']} - {None}  # a letter to one copy of a company asks the company
    prior_by_broker = {}
    for r in state['requests'].values():
        if r['state'] in ('done', 'no_record'):
            prev = prior_by_broker.get(r['broker'])
            if not prev or r.get('sent_at', 0) > prev.get('sent_at', 0):
                prior_by_broker[r['broker']] = r
    skipped, want, made = set(state.get('skip', [])), str(match or '').strip().lower(), []
    for key, broker in sorted(state['brokers'].items(), key=lambda item: item[1]['name'].lower()):
        if len(made) >= limit:
            break
        if key in asked or key in skipped or broker.get('same_as') or want not in broker['name'].lower() or not app_ok(state, key, want) or profile['place'] not in broker.get('only', laws.PLACES) or not business_ok(state, broker, want) or (broker.get('email') or not addresses.form_url(broker) if forms else not broker.get('email')):
            continue
        ref = records.new_ref()
        mine = person.for_broker(profile, broker)
        subject, body = write_letter(mine, broker, key, law, ref, forms, everything)
        prior = prior_by_broker.get(key)
        cycle = (prior.get('cycle', 1) + 1) if prior else 1
        request = {'ref': ref, 'broker': key, 'law': law, 'state': 'draft', 'subject': subject, 'body': body, 'sent_at': 0, 'due_at': 0, 'answers': [], 'cycle': cycle}
        if prior:
            request['prior_ref'] = prior['ref']
        request.update({'via': 'form'} if forms else {'draft': outbound.write_draft(mine, broker['email'], subject, body, ref, 'request')})
        records.log(request, ('Watchdog re-check #' + str(cycle) + ' (prior ' + prior['ref'] + '). ' if prior else '') + ('Form sheet written.' if forms else 'Letter written.'))
        state['requests'][ref] = request
        made.append(request)
    return made


def app_ok(state, key, want):
    """A platform (app-*) is never written to unless named with --match, and never at all when app emails are off."""
    if not roster.is_app(key):
        return True
    return not roster.apps_avoided(state) and bool(want)


def business_ok(state, broker, want):
    """Issue #94: a company that sells the contact details of people at work (B2B lists for sales teams) is a class of
    its own. It gets a letter only when the person asked for that class. Any other broker is always fine here.
    state.get('business') is True once they ran "business on"; `want` is the text given to letters --match, lower case, '' if none.
    Naming one in full writes to that one only: a word that merely appears in its name ("data") never opens the class."""
    return not broker.get('business') or bool(state.get('business')) or want == broker['name'].lower()


def write_letter(profile, broker, key, law, ref, forms, everything=False):
    """A first letter, or the text for the broker's own form. A platform letter asks for everything only when told to."""
    if forms:
        return laws.LAW_NAME[law] + ' [' + ref + ']', templates.form_text(profile, law, ref)
    return templates.first_letter(profile, broker, law, ref, everything if key.startswith('app-') else None)


def not_gone_out(request):
    """True for a request whose letter or form text no broker has seen yet, so it can still be written again:
    a first letter or form sheet not sent, or the form waiting after a first letter bounced."""
    return not request['sent_at'] and request['state'] in ('draft', 'form')


def redraft(state):
    """Your details changed (issue #52): every letter and form text that has not gone out is written again from them,
    so no broker is sent an old name, address or law. One for a broker that holds no one from where you live now is dropped."""
    profile, law, done = person.need_profile(state), person.law_of(state), []
    for ref, request in list(state.get('requests', {}).items()):
        broker, forms = state.get('brokers', {}).get(request['broker']), records.form_waiting(request)
        if not broker or not not_gone_out(request):
            continue
        if roster.apps_avoided(state) and roster.is_app(request['broker']):
            del state['requests'][ref]
            continue
        if profile['place'] not in broker.get('only', laws.PLACES):
            if not request['sent_at']:  # never reached them: thrown away, as forget() does. One that went out keeps its record.
                del state['requests'][ref]
            continue
        mine = person.for_broker(profile, broker)
        subject, body = write_letter(mine, broker, request['broker'], law, ref, forms, templates.APP_ALL in request['body'])
        if not forms and templates.ID_WALL in request['body']:  # it goes by email because their form demanded ID, and still says so
            body = templates.with_id_wall(body, ref)
        if (subject, body, law) == (request['subject'], request['body'], request['law']):
            continue
        request.update(law=law, subject=subject, body=body, **({} if forms else {'draft': outbound.write_draft(mine, broker['email'], subject, body, ref, 'request')}))
        records.log(request, 'Written again with your new details.')
        done.append(ref)
    return done


def prepare_forms(state, limit=10, match=''):
    """For brokers with no email address: the form you fill in yourself, with everything ready to paste.
    You are the person, so you press submit and you do any CAPTCHA. Nothing is bypassed and nothing is submitted for you."""
    return prepare(state, limit, match, forms=True)


def first_wait(law, sent):
    """A reminder interval, not an exact legal deadline. Pause over the New Zealand summer break."""
    days = laws.DEADLINE_DAYS[law]
    if law == 'nz_privacy':
        elapsed = 0
        while days:
            elapsed += 1
            if '01-15' < clock.day(sent + elapsed * clock.DAY)[5:] < '12-25':
                days -= 1
        return elapsed
    return days


def mark_sent(state, refs):
    """Record what the person sent themselves. A reference stands for what waits to go for that request: its first
    letter or form, or its follow-up; REF:LABEL names one of several follow-ups waiting under it."""
    wanted = list(dict.fromkeys(str(ref).strip().partition(':')[::2] for ref in refs))
    first = lambda ref, label: not label and state['requests'].get(ref, {}).get('state') in ('draft', 'form')
    # Every reference is checked before any is recorded: one that does not say which of its emails went records nothing.
    picks = [(ref, None if first(ref, label) else records.follow_up(state, ref, label, 'sent')) for ref, label in wanted]
    done = []
    for ref, pick in picks:
        request = state['requests'].get(ref)
        if not pick and request and request['state'] in ('draft', 'form'):
            reminder = bool(request.get('reminded'))
            words = ('Reminder form' if reminder else 'Form') + ' submitted' if records.form_waiting(request) else 'Sent'
            days = SILENCE_DAYS if reminder else first_wait(request['law'], clock.now())
            request.update(state='sent', sent_at=request['sent_at'] or clock.now(), due_at=clock.now() + days * clock.DAY, **({'reminded': clock.now()} if reminder else {}))
            records.log(request, words + '. They have until ' + clock.day(request['due_at']) + '.')
            done.append(ref)
        done += records.clear_mail(state, pick or (lambda item: item['ref'] == ref))
    return done


HELD = ('An assistant added these companies, so nobody has checked their addresses, and the tool does not send to them on its own. '
        'Their letters are on your send page: look at each address and send it yourself, or run "add" with the same name and address to say you have seen it.')


def held(state):
    """Mail waiting for a company an assistant added and the person has not seen: {reference: company}."""
    return {item['ref']: item['broker'] for item in records.unsent(state) if state['brokers'][state['requests'][item['ref']]['broker']].get('unseen')}


def send_all(state, limit=20, password=None, transport=None, maps_user='', only=None):
    """Send what is waiting: follow-ups first, then first letters, up to the limit, or one specific draft when `only`
    is (ref, label). Each one is recorded the moment the mail server accepts it and the record is saved, so stopping
    half way never sends anything twice. An address the server refuses is a bounce, as if they had written back, and
    never holds up the rest."""
    profile = person.need_profile(state)
    cfg = state.get('config') or {}
    transport = transport or os.environ.get('FDB_TRANSPORT') or cfg.get('transport') or 'smtp'
    maps_user = maps_user or cfg.get('maps_user', '')
    if only:
        ref, label = only
        items = [i for i in records.unsent(state) if i['ref'] == ref and (not label or i['label'] == label)]
        if not items:
            raise errors.Oops('Unsent draft not found.')
    else:
        items = [i for i in records.unsent(state) if i['ref'] not in held(state)]
        items = [i for i in items if i['label'] != 'request'] + [i for i in items if i['label'] == 'request'][:max(0, limit)]  # a negative limit would slice from the end
    done = []
    items = [dict(i, sender=person.for_broker(profile, state['brokers'][state['requests'][i['ref']]['broker']])['email']) for i in items]

    def accepted(item, bounced=False):
        request = state['requests'][item['ref']]
        if bounced:  # as a bounce reply: their form if they have one, otherwise the address is dead
            records.clear_mail(state, lambda m: m['ref'] == item['ref'], sent=False)
            request.update(state='form', via='form', body=templates.form_text(profile, request['law'], item['ref'])) if addresses.form_url(state['brokers'][request['broker']]) else request.update(state='bounced')
            records.log(request, 'Bounced: ' + item['to'] + ' does not exist.')
            done.append(item['ref'] + ' (bounced: ' + item['to'] + ' does not exist)')
            storage.save(state)
            return
        if item.get('message_id'):  # the last few IDs its letters went out with: a bounce that carries one is believed
            request['sent_ids'] = (request.get('sent_ids') or [])[-9:] + [item['message_id']]
        if item['label'] == 'request':
            mark_sent(state, [item['ref']])
            done.append(item['ref'])
        else:
            done.extend(records.clear_mail(state, lambda m: m['ref'] == item['ref'] and m['label'] == item['label']))
        storage.save(state)

    try:
        if transport == 'smtp' and not maps_user:
            outbound.smtp_send(profile, items, password, accepted)
        else:
            outbound.deliver(profile, items, transport=transport, password=password, sent=accepted, maps_user=maps_user)
    except (OSError, smtplib.SMTPException) as problem:
        if done:
            raise errors.Oops(str(len(done)) + ' sent and recorded, then it stopped: ' + outbound.explain(problem) + ' Run "send" again for the rest; nothing will be sent twice.')
        if outbound.limited(problem):  # said plainly to the person and to an AI over MCP, not as a raw server code
            raise errors.Oops(outbound.explain(problem)) from None
        raise
    return done


WALL_WHY = 'takes requests only through a form that demands an identity document'


def form_demands_id(state, ref):
    """Their form wants a photo of your ID. Closing the tab is right, and it is not the end: the request goes on
    in writing, and if they still refuse it goes to the regulator. Refusing to hand over ID is not giving up."""
    profile = person.need_profile(state)
    request = state['requests'].get(str(ref or '').strip())
    if not request:
        raise errors.Oops('No request with reference ' + str(ref) + '.')
    if not (records.form_waiting(request) or request.get('via') == 'form'):
        raise errors.Oops('That request is not waiting on a form.')
    if roster.apps_avoided(state) and roster.is_app(request['broker']) and not request['sent_at']:
        raise errors.Oops('App platforms (app-*) are currently excluded. Run "apps on" first if you want to email this platform.')
    broker = state['brokers'][request['broker']]
    profile = person.for_broker(profile, broker)
    records.log(request, 'Their form demands an identity document.')
    if request['sent_at'] and broker.get('email'):
        # They already have the request by email and sent you to the form: answer the demand as any ID demand.
        return replies.read_reply(state, request['ref'], 'Your form requires a government-issued photo ID.')
    result = {'ref': request['ref'], 'broker': broker['name'], 'kind': 'wants_id', 'answer': None}
    if broker.get('email'):
        subject, body = templates.first_letter(profile, broker, request['law'], request['ref'])
        body = templates.with_id_wall(body, request['ref'])
        request.pop('via', None)
        request.update(state='draft', subject=subject, body=body, draft=outbound.write_draft(profile, broker['email'], subject, body, request['ref'], 'request'))
        result['meaning'] = 'You did the right thing. Your request now goes to them by email instead, and says why. It is on your send page.'
        return result
    request['state'] = 'id_wall'
    regulator, how = laws.REGULATOR[request['law']]
    result['meaning'] = ('This broker publishes no email address and its only form demands your ID. ' +
                         ('That is a refusal. Complain to ' + regulator + '. ' + how if regulator else how))
    return result


def form_refuses_extra(state, ref):
    """Their form demands ID or extra personal details (phone, DOB, street address) we will not hand over."""
    request = state['requests'].get(str(ref or '').strip())
    if not request:
        raise errors.Oops('No request with reference ' + str(ref) + '.')
    needs = set((request.get('form_check') or {}).get('needs') or ())
    if not needs or 'identity document' in needs or 'photo of you' in needs:
        return form_demands_id(state, ref)
    profile = person.need_profile(state)
    broker = state['brokers'][request['broker']]
    profile = person.for_broker(profile, broker)
    records.log(request, 'Their form demands extra personal details (' + ', '.join(sorted(needs)) + ').')
    if request['sent_at'] and broker.get('email'):
        return replies.read_reply(state, request['ref'], 'Please provide additional details: ' + ', '.join(sorted(needs)) + '.')
    if broker.get('email'):
        subject, body = templates.first_letter(profile, broker, request['law'], request['ref'])
        extra_note = 'Your web form requires additional personal details (' + ', '.join(sorted(needs)) + ') which I do not agree to provide. Please act on this written request using the details already provided.'
        body = body.replace('\n\nReference ' + request['ref'] + '.', '\n\n' + extra_note + '\n\nReference ' + request['ref'] + '.')
        request.pop('via', None)
        request.update(state='draft', subject=subject, body=body, draft=outbound.write_draft(profile, broker['email'], subject, body, request['ref'], 'request'))
        return {'ref': request['ref'], 'broker': broker['name'], 'kind': 'wants_details', 'answer': None,
                'meaning': 'Refused extra PII demand. Request switched to email and placed in Unsent Drafts.'}
    request['state'] = 'id_wall'
    regulator, how = laws.REGULATOR[request['law']]
    return {'ref': request['ref'], 'broker': broker['name'], 'kind': 'wants_details', 'answer': None,
            'meaning': 'This broker publishes no email and its form demands extra personal details. ' + (('Complain to ' + regulator + '. ' + how) if regulator else how)}


def form_broken(state, ref):
    """Their web form is broken (unresponsive submit, error on submit, or broken domain): inform them by email."""
    request = state['requests'].get(str(ref or '').strip())
    if not request:
        raise errors.Oops('No request with reference ' + str(ref) + '.')
    if not (records.form_waiting(request) or request.get('via') == 'form'):
        raise errors.Oops('That request is not waiting on a form.')
    if roster.apps_avoided(state) and roster.is_app(request['broker']) and not request['sent_at']:
        raise errors.Oops('App platforms (app-*) are currently excluded. Run "apps on" first if you want to email this platform.')
    profile = person.need_profile(state)
    broker = state['brokers'][request['broker']]
    profile = person.for_broker(profile, broker)
    form_url = formcheck.request_form(state, request)
    request['form_broken'] = True
    records.log(request, 'Their web form is broken' + (' (' + form_url + ')' if form_url else '') + '.')
    if request['sent_at'] and broker.get('email'):
        subject, body = templates.broken_form_letter(profile, broker, request, form_url)
        request.pop('via', None)
        request['state'] = 'answered'
        draft = records.queue(state, profile, broker, request['ref'], 'broken-form', subject, body)
        return {'ref': request['ref'], 'broker': broker['name'], 'kind': 'broken_form', 'form_url': form_url,
                'answer': {'to': broker['email'], 'subject': subject, 'body': body, 'draft': draft, 'kind': 'broken_form'},
                'meaning': 'Broken form reported. Follow-up email placed in Unsent Drafts.'}
    if broker.get('email'):
        subject, body = templates.first_letter(profile, broker, request['law'], request['ref'])
        body = templates.with_broken_form(body, request['ref'], form_url)
        request.pop('via', None)
        request.update(state='draft', subject=subject, body=body, draft=outbound.write_draft(profile, broker['email'], subject, body, request['ref'], 'request'))
        return {'ref': request['ref'], 'broker': broker['name'], 'kind': 'broken_form', 'form_url': form_url, 'answer': None,
                'meaning': 'Broken form reported. Request switched to email and placed in Unsent Drafts.'}
    return {'ref': request['ref'], 'broker': broker['name'], 'kind': 'broken_form', 'form_url': form_url, 'answer': None,
            'meaning': 'This broker publishes no email address, so we cannot email them about their broken form.'}


def skip_form(state, ref):
    """Dismiss a queued form request, clear its unsent mail, and skip future requests to this broker."""
    ref_key = str(ref or '').strip()
    request = state['requests'].get(ref_key)
    if not request:
        raise errors.Oops('No request with reference ' + str(ref) + '.')
    broker_key = request['broker']
    broker_name = state['brokers'].get(broker_key, {}).get('name', broker_key)
    state['skip'] = sorted(set(state.get('skip', [])) | {broker_key})
    records.clear_mail(state, lambda m: m['ref'] == ref_key, sent=False)
    if request['state'] == 'draft' and not request.get('sent_at'):
        del state['requests'][ref_key]
    else:
        request.pop('via', None)
        request['state'] = 'skipped'
        records.log(request, 'Form skipped by user.')
    outbound.maps_cleanup_request(state, request)
    return {'skipped': ref_key, 'broker': broker_name}


SILENCE_DAYS, AGAIN_DAYS = 14, 180


def chase(state):
    """Reminders for brokers that went quiet, and where to complain about the ones that refused twice or never answered."""
    profile, out, skipped = person.need_profile(state), {'reminders': [], 'complaints': []}, set(state.get('skip', []))
    queued = {item['ref'] for item in state.get('mail', [])}
    for request in [r for r in state['requests'].values() if r['broker'] not in skipped]:  # a broker you skip is never written to
        broker, waiting = state['brokers'][request['broker']], request['state'] in ('sent', 'acknowledged', 'answered')
        if waiting and request['due_at'] and request['due_at'] < clock.now() and not request.get('reminded'):
            subject, body = templates.reminder_letter(profile, broker, request['law'], request)
            if broker.get('email'):
                request['reminded'] = clock.now()
                records.log(request, 'Reminder written.')
                out['reminders'].append({'ref': request['ref'], 'broker': broker['name'], 'to': broker['email'], 'subject': subject, 'body': body,
                                         'draft': records.queue(state, profile, broker, request['ref'], 'reminder', subject, body)})
            elif formcheck.request_form(state, request):
                request.update(state='form', via='form', body=body, reminded=clock.now())
                records.log(request, 'Reminder placed on your forms page.')
                out['reminders'].append({'ref': request['ref'], 'broker': broker['name'], 'form': formcheck.request_form(state, request), 'body': body})
            continue
        if request['ref'] in queued:  # a reminder or notice still waiting to go has not been ignored: nobody has it yet (issue 113)
            continue
        regulator, how = laws.REGULATOR[request['law']]
        why = ('refused twice and ignored the final notice' if 'final_notice' in request['answers'] and request.get('notice_due', 0) < clock.now() and request['state'] not in ('done', 'no_record') else
               ('never answered' if request['state'] == 'sent' else 'did not carry it out') + ', even after a reminder' if waiting and request.get('reminded') and request['reminded'] + SILENCE_DAYS * clock.DAY < clock.now() else WALL_WHY if request['state'] == 'id_wall' else '')
        if why and regulator:
            out['complaints'].append({'ref': request['ref'], 'broker': broker['name'], 'why': why, 'regulator': regulator, 'how': how,
                                      'include': 'A screenshot of the form demanding the document, and the address of that page.' if why == WALL_WHY else
                                      'Your original request (' + clock.day(request['sent_at']) + '), anything the broker wrote back, and your reminder or final notice.'})
    return out


def routine(state, limit=20, send=False, read=False, password=None, transport=None, auto_check_forms=False, auto_verify_links=False, auto_noid=True):
    """Everything that needs no decision from you, in one go: refresh the broker list, write the next letters,
    write reminders for brokers that are late, rebuild your pages, and send if you asked for that. Safe to run
    as often as you like and built to be put on a schedule; it never writes to the same broker twice."""
    person.need_profile(state)
    done = {'new_brokers': 0, 'letters_written': 0, 'forms_waiting': 0, 'reminders_written': 0, 'complaints_ready': 0,
            'forms_checked': 0, 'noid_converted': 0, 'links_verified': 0, 'sent': [], 'notes': []}
    try:
        done['new_brokers'] = roster.load_brokers(state)['new']
    except Exception as problem:  # the list you already have is still good
        done['notes'].append('The broker list was not refreshed: ' + (str(problem) or type(problem).__name__)[:120])
    done['letters_written'] = len(prepare(state, limit))
    prepare_forms(state, limit)
    if read:
        try:
            missing = []
            done['notes'].append(str(len(inbound.inbox(state, password=password, missing=missing))) + ' new replies read from your mailbox.')
            if missing:
                done['notes'].append(inbound.MISSING_FOLDERS + ', '.join(missing))
        except Exception as problem:  # whatever went wrong there, the rest of the run still happens
            done['notes'].append('Your mailbox was not read: ' + (str(problem) or type(problem).__name__)[:200])
    if auto_check_forms:
        fc = attention.auto_check_forms(state, limit=min(max(limit, 1), 10), auto_noid=auto_noid)
        done['forms_checked'] = len(fc['checked'])
        done['noid_converted'] = len(fc['converted_noid'])
    if auto_verify_links:
        done['links_verified'] = len(attention.auto_verify_safe_links(state))
    chased = chase(state)
    attention.sync_complaints(state, chased['complaints'])
    done['forms_waiting'] = sum(1 for r in state['requests'].values() if records.form_waiting(r))
    done['reminders_written'], done['complaints_ready'] = len(chased['reminders']), len(chased['complaints'])
    done['waiting_to_send'], done['send_page'], done['forms_page'] = len(records.unsent(state)), pages.write_send_page(state), pages.write_forms_page(state)
    cfg = state.get('config') or {}
    active_transport = transport or os.environ.get('FDB_TRANSPORT') or cfg.get('transport') or 'smtp'
    if send:
        if active_transport == 'smtp' and not (password or os.environ.get('FDB_SMTP_PASS')):
            done['notes'].append('Nothing was sent: set FDB_SMTP_PASS to your app password to send on a schedule, or open the send page.')
        else:
            done['sent'] = send_all(state, max(limit, 20), password=password, transport=active_transport)  # letters already waiting go out whatever today's limit for new ones
            done['waiting_to_send'] = len(records.unsent(state))
    return done


def watchdog_summary(state):
    """Return Watchdog re-appearance monitoring status for completed brokers."""
    cadence = watchdog_days(state)
    now = clock.now()
    latest = {}
    for r in state.get('requests', {}).values():
        if r.get('state') in ('done', 'no_record'):
            prev = latest.get(r['broker'])
            if not prev or r.get('sent_at', 0) > prev.get('sent_at', 0):
                latest[r['broker']] = r
    monitored = []
    for key, r in latest.items():
        broker = state.get('brokers', {}).get(key) or {}
        next_at = (r.get('sent_at') or 0) + cadence * clock.DAY
        days_rem = max(0, int((next_at - now + clock.DAY - 1) // clock.DAY)) if next_at > now else 0
        monitored.append({
            'ref': r['ref'],
            'broker_key': key,
            'broker': broker.get('name', key),
            'state': r['state'],
            'cycle': r.get('cycle', 1),
            'verified_at': r.get('sent_at', 0),
            'next_check_at': next_at,
            'days_remaining': days_rem,
            'due': next_at <= now,
            'repeat_offender': bool(r.get('repeat_offender') or broker.get('repeat_offender')),
        })
    monitored.sort(key=lambda item: (not item['repeat_offender'], not item['due'], item['days_remaining'], item['broker'].lower()))
    repeat = [b.get('name', k) for k, b in state.get('brokers', {}).items() if b.get('repeat_offender')]
    return {
        'cadence_days': cadence,
        'monitored_count': len(monitored),
        'due_now': sum(1 for m in monitored if m['due']),
        'repeat_offenders': sorted(repeat),
        'monitored': monitored,
    }


STATE_WORDS = {'id_wall': 'their only form demands ID', 'form': 'they want their form filled in', 'draft': 'letter written, not sent', 'sent': 'sent, waiting', 'acknowledged': 'they said "received"', 'answered': 'you answered their excuse',
               'answer_waiting': 'answer written, not sent', 'refused': 'refused twice', 'bounced': 'their address is dead', 'done': 'they say deleted', 'no_record': 'they hold nothing', 'skipped': 'skipped'}


def status(state):
    counts, waiting = {}, {item['ref'] for item in state.get('mail', []) if item['label'].startswith('answer-')}
    for request in state['requests'].values():
        # An answer is given when it goes out, not when it is written: until then it waits on the send page.
        key = 'answer_waiting' if request['state'] == 'answered' and request['ref'] in waiting else request['state']
        counts[key] = counts.get(key, 0) + 1
    brokers = state['brokers']
    return {'you': (state['profile'] or {}).get('name', ''), 'brokers_known': len(brokers), 'brokers_with_email': sum(1 for b in brokers.values() if b.get('email')),
            'requests': len(state['requests']), 'by_state': {STATE_WORDS[k]: v for k, v in sorted(counts.items())},
            'overdue': sum(1 for r in state['requests'].values() if r['state'] in ('sent', 'acknowledged', 'answered') and r['due_at'] and r['due_at'] < clock.now()),
            'work_contact_sellers': 'written to' if state.get('business') else 'not written to (run "business on" to change it)',
            'app_platforms': 'excluded; no app-* emails or forms (run "apps on" to change it)' if roster.apps_avoided(state) else 'only when named with --match (run "apps off" to exclude all app-*)',
            'note':'A sent letter is not a deletion. "Done" means the broker said so.'}


def listing(state, text='', page=1, hide=False, size=50):
    """Every request on one line (issue 115): our reference, when it went, where it stands, the broker's own number for
    it once a reply gave one, and the company. By company, then by when the letter went. `hide` leaves the companies and
    their numbers out, for a list to share: the companies a person wrote to say a lot about that person."""
    want = str(text or '').strip().lower()
    company = lambda r: (state['brokers'].get(r['broker']) or {}).get('name', r['broker'])
    every = sorted(state['requests'].values(), key=lambda r: (company(r).lower(), r.get('sent_at') or 0, r['ref']))
    numbered = {key: n for n, key in enumerate(dict.fromkeys(r['broker'] for r in every), 1)}
    chosen = [r for r in every if want in company(r).lower()]
    pages = max(1, -(-len(chosen) // size))
    page = min(max(1, int(page or 1)), pages)
    rows = [{'ref': r['ref'], 'sent': clock.day(r['sent_at']) if r.get('sent_at') else '', 'state': STATE_WORDS.get(r['state'], r['state']),
             'theirs': ('on record' if r.get('their_ref') else '') if hide else r.get('their_ref', ''),
             'company': 'company ' + str(numbered[r['broker']]) if hide else company(r)} for r in chosen[(page - 1) * size:page * size]]
    return {'requests': len(chosen), 'page': page, 'pages': pages, 'rows': rows}


def set_their_ref(state, ref, number):
    """The broker's own number for a request, given by hand: from a reply read somewhere else, or one the reader missed."""
    request = state['requests'].get(str(ref).strip())
    if not request:
        raise errors.Oops('No request with reference ' + str(ref) + '. "list" shows them all.')
    number = ' '.join(str(number).split())
    if not number or len(number) > 60:
        raise errors.Oops('Give their number as they wrote it, up to 60 characters.')
    request['their_ref'] = number
    records.log(request, 'Their reference, given by hand: ' + number + '.')
    return request


def record_sent(state, refs):
    if refs == ['all']:
        avoid = roster.apps_avoided(state)
        drafts = [r['ref'] for r in state['requests'].values() if r['state'] == 'draft' and r.get('via') != 'form' and state['brokers'][r['broker']].get('email') and not (avoid and not r.get('sent_at') and roster.is_app(r['broker']))]
        return mark_sent(state, drafts) + records.clear_mail(state, lambda item: True)
    return mark_sent(state, refs)

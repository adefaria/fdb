"""The letters: first requests, reminders, answers to excuses and the final notice."""

from . import clock, errors, laws, person


def details(profile):
    location = where(profile)
    emails = person.lookup_emails(profile)
    return ['  Full legal name: ' + profile['name'], '  Email address: ' + emails[0]] + ['  Other email address: ' + address for address in emails[1:]] + ['  Location (no street address): ' + location] * bool(location)


def where(profile):
    return ', '.join(profile[key] for key in ('city', 'region', 'country') if profile.get(key))


BROKER_ASK = 'This request covers all records you hold about me, not just a single listing. Please locate only records matching me and the details below; do not affect people who share my name. Delete matching personal information, opt me out of its sale or sharing, and keep only the minimum suppression record needed to prevent re-listing. If you hold no matching record, please confirm that.'
# A platform is not a broker: you probably hold an account there. By default the letter leaves the account alone.
APP_KEEP = 'I am limiting this request. I hold or may hold an account with you, and I am not asking you to close it or to delete what I keep in it. Please apply the request above to the personal information you hold about me outside that account, such as information obtained from other companies, from other websites and apps, or from other people, and to any sale, sharing or use of my personal information for targeted advertising. If you hold nothing of that kind, please confirm that.'
APP_ALL = 'This request covers everything: any account registered to the email address below, everything in it, and any other personal information you hold about me. I understand that this closes the account and cannot be undone. If you need me to confirm it from inside the account, tell me how.'


def first_letter(profile, broker, law, ref, everything=None):
    subject = laws.LAW_NAME[law] + ' from ' + profile['name'] + ' [' + ref + ']'
    body = '\n\n'.join([
        'To the privacy contact at ' + broker['name'] + ',',
        'I am ' + profile['name'] + '. This is my own request about my own personal information.',
        laws.LAW_TEXT[law],
        BROKER_ASK if everything is None else APP_ALL if everything else APP_KEEP,
        'Details, provided only so that you can locate my records:\n' + '\n'.join(details(profile)),
        *filter(None, [person.reply_only_note(profile)]),
        'Please reply to this address with confirmation of the action taken and the date it was completed, or the specific reason any part of this request is declined. Please do not use these details for any purpose other than processing this request.',
        'Reference ' + ref + '.',
        profile['name'],
    ])
    return subject, body


def reminder_letter(profile, broker, law, request):
    return 'Re: ' + request['subject'], '\n\n'.join([
        'To the privacy contact at ' + broker['name'] + ',',
        'I sent you a privacy request on ' + clock.day(request['sent_at']) + ' (reference ' + request['ref'] + '). That was ' + str(max(1, (clock.now() - request['sent_at']) // clock.DAY)) + ' days ago' + (' and I have no answer.' if request['state'] == 'sent' else ', and you have not confirmed that it was carried out.'),
        'Please act on it now and confirm the action taken and the date, or state the specific reason any part is declined. If you hold no record matching the details in that request, a reply saying so settles it.',
        profile['name'],
    ])


ANSWERS = {
    'use_form': 'You have directed this request to your web form or portal. I made it in writing to this address, which you publish for privacy matters. Please act on it using the details in my original request and the information you hold. If you will not accept a request by email, reply stating the legal requirement you rely on.',
    'wants_id': 'You have asked for an identity document. I do not agree to send one. Please verify this request from the details already provided and the information you hold. At the least, act on it as a request to stop publishing, selling and sharing the personal information that matches those details; that part discloses nothing to the requester. If you will not act without a document, reply stating the specific legal requirement you rely on.',
    'wants_details': 'You have asked for more details. The details in my original request are the ones I am providing. Please act on them, or reply stating which single further detail is strictly necessary and why.',
    'refused': 'You have declined this request. Please act on it at least as a request to stop publishing, selling and sharing the personal information that matches the details I provided. If you will not, reply stating the specific legal requirement you rely on.',
}
CCPA_OPT_OUT = 'California\'s regulations (11 CCR section 7026) do not allow a business to require a verifiable consumer request for an opt-out of sale or sharing.'


def answer_letter(profile, broker, law, request, kind):
    parts = ['To the privacy contact at ' + broker['name'] + ',', '', 'This concerns my privacy request ' + request['ref'] + ' of ' + clock.day(request['sent_at']) + '.', '', ANSWERS[kind]]
    if law == 'ccpa' and kind in ('wants_id', 'refused'):
        parts += ['', CCPA_OPT_OUT]
    return 'Re: ' + request['subject'], '\n'.join(parts + ['', profile['name']])


def partial_letter(profile, broker, request, kind, missing):
    """A follow-up to a confirmation that named only some of the addresses: it names only the ones left out."""
    said = {'done': 'confirmed that it was carried out', 'no_record': 'said you hold no record'}[kind]
    those = ' and '.join(missing) if len(missing) < 3 else ', '.join(missing[:-1]) + ' and ' + missing[-1]
    return 'Re: ' + request['subject'], '\n'.join([
        'To the privacy contact at ' + broker['name'] + ',', '',
        'This concerns my privacy request ' + request['ref'] + ' of ' + clock.day(request['sent_at']) + '.', '',
        'You ' + said + ' for some of the email addresses I gave you, but not for ' + ('this one' if len(missing) == 1 else 'these') + ': ' + those + '. '
        'My request covers every address in it. Please apply it to ' + ('that address' if len(missing) == 1 else 'those addresses') + ' too and confirm, '
        'or confirm that you hold no record under ' + ('it' if len(missing) == 1 else 'them') + '.', '',
        profile['name']])


def final_notice(profile, broker, law, request):
    regulator = laws.REGULATOR[law][0]
    if not regulator:
        raise errors.Oops(laws.REGULATOR[law][1])
    deadline = clock.day(clock.now() + laws.NOTICE_DAYS * clock.DAY)
    return 'Re: ' + request['subject'], '\n\n'.join([
        'To the privacy contact at ' + broker['name'] + ',',
        'This concerns my privacy request ' + request['ref'] + ' of ' + clock.day(request['sent_at']) + '. You have declined it again.',
        'I would like to settle this with you directly. Please act on the request, or reply with a way to verify it that I can complete by email, by ' + deadline + '.',
        'If the request is still refused after that date, I will file a complaint about this refusal with ' + regulator + ' and will include this request and your replies.',
        'If you hold no record matching the details I provided, a reply saying so settles this request.',
        profile['name'],
    ])


def form_text(profile, law, ref):
    return laws.LAW_TEXT[law] + ' Please locate only records matching me; do not affect people who share my name. Reference ' + ref + '. ' + profile['name']


ID_WALL = 'Your web form will not accept this request without a government identity document, which I do not agree to provide. This letter is my request, made in writing to the address you publish for privacy matters.'


def with_id_wall(body, ref):
    """A first letter that goes by email because the broker's form demanded ID says why, just before its reference."""
    return body.replace('\n\nReference ' + ref + '.', '\n\n' + ID_WALL + '\n\nReference ' + ref + '.')


def broken_form_note(form_url=''):
    where = ' (' + form_url + ')' if form_url else ''
    return ('I attempted to submit this request through your web form' + where + ', but the form is broken and cannot be submitted '
            '(for example, the submit button remains disabled, submission fails with an error, or the page does not load).')


def with_broken_form(body, ref, form_url=''):
    """A first letter that goes by email because the broker's form is broken says why, just before its reference."""
    note = broken_form_note(form_url) + ' Please fix your web form and act on this written request, made to the address you publish for privacy matters.'
    return body.replace('\n\nReference ' + ref + '.', '\n\n' + note + '\n\nReference ' + ref + '.')


def broken_form_letter(profile, broker, request, form_url=''):
    subject = request.get('subject') or (laws.LAW_NAME[request['law']] + ' from ' + profile['name'] + ' [' + request['ref'] + ']')
    return 'Re: ' + subject, '\n\n'.join([
        'To the privacy contact at ' + broker['name'] + ',',
        'This concerns my privacy request ' + request['ref'] + ' of ' + clock.day(request['sent_at']) + '.',
        broken_form_note(form_url),
        'Please fix your web form and act on this written request using the details already provided in my original email.',
        profile['name'],
    ])

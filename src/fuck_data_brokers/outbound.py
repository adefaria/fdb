"""Sending through your own mailbox: drafts on disk, and SMTP with an app password that is never saved."""

import email
import email.utils
import os
import re
import shlex
import smtplib
import ssl
import subprocess
import time
from email.message import EmailMessage
from pathlib import Path

from . import addresses, errors, storage


# You do not need to pay for an email service. A free mailbox sends these letters fine.
# These are the sending servers of the common free providers; the tool picks one from your address.
FREE_MAIL = {'gmail.com': 'smtp.gmail.com', 'googlemail.com': 'smtp.gmail.com', 'outlook.com': 'smtp-mail.outlook.com', 'hotmail.com': 'smtp-mail.outlook.com',
             'live.com': 'smtp-mail.outlook.com', 'yahoo.com': 'smtp.mail.yahoo.com', 'icloud.com': 'smtp.mail.me.com', 'me.com': 'smtp.mail.me.com'}
SMTP_HELP = ('Sending from here uses your own free mailbox. Create an "app password" in your email account\'s security settings '
             '(the provider needs two-step sign-in turned on first), then run "send" and paste it when asked. It is never saved. '
             'For a provider it does not know, "send" asks for the sending server too (FDB_SMTP_HOST skips that question; add FDB_SMTP_PORT=465 if the server only takes encrypted connections there). No app password? Use the send page instead; it needs nothing.')


def smtp_host(profile):
    return os.environ.get('FDB_SMTP_HOST') or FREE_MAIL.get(addresses.email_domain(profile['email']), '')


# Your own provider refusing to send more is not a dead broker address (issue 139). Posteo answers a new account's 51st
# email in an hour with "521 Spamschutz: Der Versand ist auf 50 E-Mails pro Stunde begrenzt" at the recipient, the same
# step at which a server says an address does not exist. A temporary refusal (4xx) or one that speaks of a limit stops the
# run with nothing marked; what went out before it is recorded, and the rest go on the next run.
LIMIT_WORDS = r'limit|begrenzt|quota|\brate\b|too many|exceed|try again later|temporar|throttl'


class SendingLimit(smtplib.SMTPResponseException):
    """The provider refused to send this email now; it says nothing about the broker's address."""


def sending_limit(answer):
    code, text = answer if isinstance(answer, tuple) and len(answer) == 2 else (0, b'')
    text = text.decode('utf-8', 'replace') if isinstance(text, bytes) else str(text)
    return 400 <= (code or 0) < 500 or bool(re.search(LIMIT_WORDS, text, re.I))


def limited(problem):
    """Whether an error from the mail server is the provider's sending limit."""
    if isinstance(problem, smtplib.SMTPRecipientsRefused):
        return bool(problem.recipients) and all(sending_limit(answer) for answer in problem.recipients.values())
    return isinstance(problem, smtplib.SMTPResponseException) and sending_limit((problem.smtp_code, problem.smtp_error))


def check_sign_in(profile):
    """Outlook.com, Hotmail and Live take only Microsoft's own sign-in (Modern Auth, OAuth2), never a password or an app
    password: https://support.microsoft.com/office/d088b986-291d-42b8-9564-9c414e2aa040 (issue 52). Say so before
    asking for a password the mailbox refuses whatever it is."""
    if smtp_host(profile) == FREE_MAIL['outlook.com']:
        raise errors.Oops('Outlook.com, Hotmail and Live mailboxes take only Microsoft\'s own sign-in, not a password or app password, '
                   'so this tool cannot send or read mail there. Use the send page instead; it needs nothing.')


def make_email(profile, to, subject, body, cte=None, ref=''):
    message = EmailMessage()
    message['From'], message['To'], message['Subject'] = profile['email'], to, subject
    if ref:
        message['X-FDB-Ref'] = ref
    message.set_content(body, cte=cte)
    return message


def write_draft(profile, to, subject, body, ref, label):
    # A draft is written as plain text, with none of the quoted-printable "=" line breaks that some mail programs
    # misread, showing "eras=re" for "erasure" (issue 53). Mail the tool sends itself is still encoded for the wire.
    storage.outbox(ref + '-' + label + '.eml').write_bytes(bytes(make_email(profile, to, subject, body, '8bit', ref=ref)))
    return str(storage.outbox(ref + '-' + label + '.eml'))


def smtp_send(profile, items, password=None, sent=lambda item, bounced=False: None):
    """Send through your own mailbox. The password is read from the environment or asked for, and never saved.
    The connection is encrypted and the server's identity is checked before the password is given.
    `sent` is called after each email the server accepts, so a failure half way never causes a second copy,
    and with bounced=True for one whose address the server says does not exist; the rest still go."""
    if not smtp_host(profile):
        raise errors.Oops('This tool does not know the sending server for ' + (addresses.email_domain(profile['email']) or 'your address') + '. Your provider\'s help pages list it (search its name and "SMTP server"). '
                   'Type it when "send" asks, or set FDB_SMTP_HOST to it. No server or app password? Use the send page instead; it needs nothing.')
    check_sign_in(profile)
    raw_port = os.environ.get('FDB_SMTP_PORT') or '587'
    try:
        port = int(raw_port)
    except ValueError:
        raise errors.Oops('FDB_SMTP_PORT must be a port number between 1 and 65535.') from None
    if not 1 <= port <= 65535:
        raise errors.Oops('FDB_SMTP_PORT must be a port number between 1 and 65535.')
    host = smtp_host(profile)
    context, implicit = ssl.create_default_context(), port == 465 or os.environ.get('FDB_SMTP_SSL') == '1'  # 465 is encrypted from the first byte (SMTPS); 587 upgrades with STARTTLS
    with (smtplib.SMTP_SSL(host, port, local_hostname='localhost', timeout=60, context=context) if implicit
          else smtplib.SMTP(host, port, local_hostname='localhost', timeout=60)) as server:  # your computer's name is never given; outlook.com also refuses some names
        if not implicit:
            server.starttls(context=context)
        server.login(os.environ.get('FDB_SMTP_USER') or profile['email'], password or os.environ.get('FDB_SMTP_PASS') or '')
        for number, item in enumerate(items):
            if number:
                time.sleep(2)  # no need to look like the spammers we are writing to
            message = make_email({**profile, 'email': item.get('sender') or profile['email']}, item['to'], item['subject'], item['body'], ref=item.get('ref', ''))
            if message['From'] != profile['email']:
                message['Bcc'] = profile['email']  # sent from a per-broker address: your own copy, since SMTP mail is not filed in Sent
            # A mail app adds these to a draft; sent from here they are ours to add. Without them mail is spam or refused.
            # The Message-ID uses the sender's own domain, so the computer's name is never given.
            message['Date'], message['Message-ID'] = email.utils.formatdate(), email.utils.make_msgid(domain=message['From'].rsplit('@', 1)[-1])
            try:
                refused = server.send_message(message) or {}  # with a Bcc, a dead broker address no longer refuses the whole message
            except smtplib.SMTPRecipientsRefused as problem:
                refused = problem.recipients or {item['to']: None}
            if item['to'] in refused:
                if sending_limit(refused[item['to']]):
                    code, text = refused[item['to']]
                    raise SendingLimit(code, text)
                sent(item, bounced=True)
            else:
                sent(dict(item, message_id=message['Message-ID']))  # a true bounce carries this ID back; see inbound.believed_bounce


def explain(problem):
    if isinstance(problem, smtplib.SMTPAuthenticationError):
        return 'Your email provider refused that password. It wants an app password, not your normal one. ' + SMTP_HELP
    if limited(problem):
        said = problem.smtp_error if isinstance(problem, smtplib.SMTPResponseException) else next(iter(problem.recipients.values()))[1]
        said = ' '.join((said.decode('utf-8', 'replace') if isinstance(said, bytes) else str(said)).split())[:300]
        return ('Your email provider stopped sending: it limits how many emails you may send, and said "' + said + '". That email did not go out, '
                'and nothing after it was tried. A new account is often held to a few dozen an hour and a few hundred a day for its first week. '
                'Wait an hour, or until tomorrow if it speaks of a day, before sending more.')
    return 'That did not work: ' + str(problem)


MAPS_LIB = Path('/opt/clearscm/maps/lib')


def maps_whitelist(target_email, broker_name='', ref='', maps_user='', retention='60 days'):
    """Best-effort auto-whitelist in MAPS with auto-aging retention so broker replies are not blocked permanently."""
    if not target_email or not maps_user or not MAPS_LIB.exists():
        return False
    comment = ('FDB: ' + str(broker_name or target_email) + (' (' + ref + ')' if ref else ''))[:120]
    script = (
        'use MAPS; MAPS::SetContext($ARGV[0]); '
        'my ($ok) = MAPS::OnWhitelist($ARGV[1], $ARGV[0]); '
        'if (!$ok) { MAPS::Add2Whitelist(userid => $ARGV[0], sender => $ARGV[1], comment => $ARGV[2], retention => $ARGV[3]); }'
    )
    try:
        res = subprocess.run(
            ['perl', '-I' + str(MAPS_LIB), '-e', script, str(maps_user), str(target_email).lower(), comment, str(retention)],
            capture_output=True, text=True, timeout=10, check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def maps_unwhitelist(target_email, maps_user=''):
    """Best-effort removal of FDB-added MAPS whitelist entries once a broker request is finished."""
    if not target_email or not maps_user or not MAPS_LIB.exists():
        return False
    script = (
        'use MAPS; MAPS::SetContext($ARGV[0]); '
        'MAPS::FindList(userid => $ARGV[0], type => "white", sender => $ARGV[1]); '
        'my @seqs; '
        'while (my $r = MAPS::GetList()) { push @seqs, $r->{sequence} if ($r->{comment} // "") =~ /^FDB(?:\\s+reply)?:/i; } '
        'for my $seq (@seqs) { MAPS::DeleteList(userid => $ARGV[0], type => "white", sequence => $seq); }'
    )
    try:
        res = subprocess.run(
            ['perl', '-I' + str(MAPS_LIB), '-e', script, str(maps_user), str(target_email).lower()],
            capture_output=True, text=True, timeout=10, check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def maps_cleanup_request(state, request):
    """Remove FDB's MAPS whitelist entry for a finished request when maps_user is configured."""
    cfg = state.get('config') or {}
    maps_user = cfg.get('maps_user', '')
    if not maps_user or cfg.get('transport') == 'sandbox' or not request:
        return False
    email = (state.get('brokers', {}).get(request.get('broker', ''), {}).get('email') or '').strip()
    return maps_unwhitelist(email, maps_user=maps_user) if email else False


def _prepare_wire_message(profile, item):
    sender = item.get('sender') or profile['email']
    message = make_email({**profile, 'email': sender}, item['to'], item['subject'], item['body'], ref=item.get('ref', ''))
    if message['From'] != profile['email']:
        message['Bcc'] = profile['email']
    message['Date'] = email.utils.formatdate()
    message['Message-ID'] = email.utils.make_msgid(domain=message['From'].rsplit('@', 1)[-1])
    return message


def sendmail_send(profile, items, sent=lambda item, bounced=False: None, mail_cmd=None):
    """Send emails via local sendmail binary (for production deployment, e.g. /usr/sbin/sendmail -t)."""
    cmd_str = mail_cmd or os.environ.get('FDB_MAIL_CMD') or '/usr/sbin/sendmail -t'
    cmd = shlex.split(cmd_str)
    if not cmd or not os.path.exists(cmd[0]):
        raise errors.Oops('Sendmail command not found: ' + cmd_str + '. Use SMTP or sandbox mode on staging.')
    for number, item in enumerate(items):
        if number:
            time.sleep(0.5)
        message = _prepare_wire_message(profile, item)
        proc = subprocess.run(cmd, input=bytes(message), capture_output=True, timeout=30, check=False)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or b'').decode('utf-8', 'replace').strip()[:200]
            raise errors.Oops('sendmail failed (' + str(proc.returncode) + '): ' + err)
        sent(dict(item, message_id=message['Message-ID']))


def sandbox_send(profile, items, sent=lambda item, bounced=False: None):
    """Staging/sandbox delivery: writes .eml to outbox/sandbox/ and marks sent without touching external mail."""
    sandbox_dir = storage.home() / 'outbox' / 'sandbox'
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    storage.only_you(sandbox_dir, 0o700)
    for item in items:
        message = _prepare_wire_message(profile, item)
        fname = (item.get('ref') or 'msg') + '-' + (item.get('label') or 'mail') + '.eml'
        (sandbox_dir / fname).write_bytes(bytes(message))
        sent(dict(item, message_id=message['Message-ID'], sandbox=True))


def deliver(profile, items, transport='smtp', password=None, sent=lambda item, bounced=False: None, maps_user=''):
    """Deliver queued emails using the selected transport ('smtp', 'sendmail', or 'sandbox')."""
    if maps_user and transport != 'sandbox':
        for item in items:
            maps_whitelist(item.get('to', ''), item.get('broker', ''), item.get('ref', ''), maps_user=maps_user)
    if transport == 'sandbox':
        return sandbox_send(profile, items, sent)
    if transport == 'sendmail':
        return sendmail_send(profile, items, sent)
    return smtp_send(profile, items, password, sent)

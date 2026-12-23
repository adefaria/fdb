"""Each request from draft to done: writing, forms, chasing, the routine and where things stand."""

import contextlib
import io
import json
import os
import tempfile
import urllib.request
from pathlib import Path
from unittest import mock

from fuck_data_brokers import addresses, cli, clock, commands, errors, mcp_server, pages, person, records, registry, replies, roster, storage, tracker

from .support import FdbCase


class RequestTests(FdbCase):
    def test_letters_are_written_once_per_broker_and_respect_the_limit(self):
        self.person()
        self.assertEqual(len(tracker.prepare(self.state, 5)), 5)
        self.assertEqual(len(tracker.prepare(self.state, 100)), 25)
        self.assertEqual(tracker.prepare(self.state, 100), [], 'nobody is written to twice')
        refs = list(self.state['requests'])
        self.assertEqual(len(tracker.mark_sent(self.state, refs)), 30)
        self.assertEqual(tracker.mark_sent(self.state, refs), [], 'sent once')
        request = self.state['requests'][refs[0]]
        self.assertEqual(request['due_at'] - request['sent_at'], 45 * clock.DAY)

    def test_form_sheets_can_be_kept_to_brokers_the_person_names(self):
        self.person()
        for key, name in (('form-a', 'Alpha Forms Inc'), ('form-b', 'Beta Lookup LLC'), ('form-c', 'Gamma Forms Ltd')):
            self.state['brokers'][key] = {'name': name, 'email': '', 'website': 'https://' + key + '.example.com'}
        self.assertEqual([self.state['brokers'][r['broker']]['name'] for r in tracker.prepare_forms(self.state, 10, 'beta')], ['Beta Lookup LLC'])
        storage.save(self.state)
        result = mcp_server.mcp_reply({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'fdb_forms', 'arguments': {'match': 'gamma'}}})['result']
        self.assertFalse(result['isError'])
        named = [form['broker'] for form in json.loads(result['content'][0]['text'])['forms']]
        self.assertEqual(sorted(named), ['Beta Lookup LLC', 'Gamma Forms Ltd'], 'over MCP too, only the named broker gets a new sheet; the earlier one is still waiting')
        self.assertNotIn('Alpha Forms Inc', named)

    def test_an_id_demand_is_answered_once_then_gets_a_final_notice_then_the_regulator(self):
        request = self.sent_request('california')
        ref = request['ref']
        first = replies.read_reply(self.state, ref, 'Please send a copy of your driver\'s license.')
        self.assertEqual(first['kind'], 'wants_id')
        self.assertIn('I do not agree to send one', first['answer']['body'])
        self.assertIn('11 CCR section 7026', first['answer']['body'])
        self.assertEqual(first['answer']['to'], 'privacy@broker1.example.com')
        tracker.mark_sent(self.state, [ref])  # an answer counts once it has gone out
        second = replies.read_reply(self.state, ref, 'We still require your photo ID.')
        self.assertEqual(second['answer']['kind'], 'final_notice')
        self.assertIn('I will file a complaint about this refusal with the California Privacy Protection Agency', second['answer']['body'])
        tracker.mark_sent(self.state, [ref])  # the final notice went out too
        third = replies.read_reply(self.state, ref, 'We still require your photo ID.')
        self.assertIsNone(third['answer'], 'the notice is never repeated')
        self.assertEqual(tracker.chase(self.state)['complaints'], [], 'not before the notice period ends')
        self.state['requests'][ref]['notice_due'] = clock.now() - 1
        complaint = tracker.chase(self.state)['complaints'][0]
        self.assertEqual(complaint['regulator'], 'the California Privacy Protection Agency')
        self.assertIn('https://cppa.ca.gov/webapplications/complaint', complaint['how'])

    def test_a_broker_that_insists_on_its_form_goes_to_the_forms_page_for_the_person_to_fill(self):
        request = self.sent_request()
        result = replies.read_reply(self.state, request['ref'], 'Please submit your request through our privacy portal.')
        self.assertEqual(result['form'], 'https://broker1.example.com/privacy')
        self.assertIsNone(result['answer'])
        self.assertEqual(self.state['requests'][request['ref']]['state'], 'form')
        page = Path(pages.write_forms_page(self.state)).read_text(encoding='utf-8')
        self.assertIn('href="https://broker1.example.com/privacy"', page)
        self.assertIn('data-copy="Avery Exampleton"', page)
        self.assertIn('data-copy="Sampleville">Copy locality', page)
        self.assertIn('data-copy="CA">Copy region', page)
        self.assertIn('data-copy="USA">Copy country or territory', page)
        self.assertIn('do their CAPTCHA', page)
        self.assertEqual(tracker.mark_sent(self.state, [request['ref']]), [request['ref']])
        self.assertEqual(self.state['requests'][request['ref']]['state'], 'sent')
        # A form address that is not a plain web address is never offered.
        self.assertEqual(addresses.form_url({'rights_url': 'javascript:alert(1)'}), '')
        self.assertEqual(addresses.form_url({'rights_url': 'https://x.example.com/a b'}), '')
        # Brokers often register the address without https:// in front; that is still their page.
        self.assertEqual(addresses.form_url({'rights_url': 'www.example.com'}), 'https://www.example.com')
        self.assertEqual(addresses.form_url({'rights_url': 'example.com/privacy;'}), 'https://example.com/privacy')
        self.assertEqual(addresses.form_url({'rights_url': 'call us', 'website': 'https://example.com'}), 'https://example.com')
        self.assertEqual(addresses.form_url({'rights_url': 'call us on the phone', 'website': ''}), '')

    def test_done_and_no_record_close_the_request_and_quiet_brokers_get_one_reminder(self):
        self.person()
        a, b, c = tracker.prepare(self.state, 3)
        tracker.mark_sent(self.state, [a['ref'], b['ref'], c['ref']])
        replies.read_reply(self.state, a['ref'], 'Your information has been deleted.')
        replies.read_reply(self.state, b['ref'], 'We could not find any records matching your details.')
        self.assertEqual((a['state'], b['state']), ('done', 'no_record'))
        self.assertEqual(tracker.chase(self.state)['reminders'], [])
        c['due_at'] = clock.now() - 1
        reminders = tracker.chase(self.state)['reminders']
        self.assertEqual([r['ref'] for r in reminders], [c['ref']])
        self.assertRegex(reminders[0]['body'], r'That was \d+ days ago and I have no answer')
        self.assertEqual(tracker.chase(self.state)['reminders'], [], 'one reminder, not a campaign')

    def test_answers_reminders_and_notices_wait_on_the_send_page_and_go_out_with_send(self):
        request = self.sent_request('california')
        ref = request['ref']
        replies.read_reply(self.state, ref, 'Please send a copy of your passport.')
        self.assertEqual([m['label'] for m in self.state['mail']], ['answer-wants_id'])
        page = Path(pages.write_send_page(self.state)).read_text(encoding='utf-8')
        self.assertIn('answer wants id', page)
        self.assertIn('I do not agree to send one', page)
        person.set_profile(self.state, 'Avery Exampleton', 'avery@gmail.com', 'Sampleville', 'CA', 'USA', 'california')
        seen, server, no_wait = self.mail_server()
        with server, no_wait:
            done = tracker.send_all(self.state, 20, 'x')
        self.assertEqual(done, [ref + ' (answer-wants_id)'])
        self.assertEqual(self.state['mail'], [])
        self.assertTrue(seen['messages'][0]['Subject'].startswith('Re: '))
        # Marking a request as sent by hand clears its follow-ups too.
        replies.read_reply(self.state, ref, 'We still need your passport.')
        self.assertEqual([m['label'] for m in self.state['mail']], ['final-notice'])
        tracker.mark_sent(self.state, [ref])
        self.assertEqual(self.state['mail'], [])

    def test_what_they_say_next_takes_back_what_was_written_to_them_and_not_yet_sent(self):  # issues 49 and 50
        ref = self.sent_request('california')['ref']
        request = self.state['requests'][ref]
        # The same excuse twice, read before anything went out (an automatic reply, then a person): one answer, no final notice.
        replies.read_reply(self.state, ref, 'We need additional information to process your request.')
        again = replies.read_reply(self.state, ref, 'We need additional information to process your request.')
        self.assertEqual(again['answer']['kind'], 'wants_details')
        self.assertEqual(([m['label'] for m in self.state['mail']], request['answers']), (['answer-wants_details'], ['wants_details']))
        # Then they say it is done: the answer to their excuse never goes out, and nothing says it did.
        replies.read_reply(self.state, ref, 'Your information has been deleted.')
        self.assertEqual((self.state['mail'], request['answers'], request['state']), ([], [], 'done'))
        self.assertEqual(records.unsent(self.state), [], 'send has nothing to mail them')
        self.assertNotIn('Answer wants details sent.', ' '.join(request['log']))

    def test_skip_with_a_reference_sets_aside_unsent_mail_without_calling_it_sent(self):  # issue 49
        ref = self.sent_request('california')['ref']
        request = self.state['requests'][ref]
        replies.read_reply(self.state, ref, 'Please send a copy of your passport.')
        tracker.mark_sent(self.state, [ref])  # the person sent that answer themselves
        replies.read_reply(self.state, ref, 'We still need your passport.')
        self.assertEqual([m['label'] for m in self.state['mail']], ['final-notice'])
        self.assertEqual(roster.skip_brokers(self.state, ref)['set_aside'], [ref + ' (final-notice)'])
        self.assertEqual((self.state['mail'], request['answers'], 'notice_due' in request), ([], ['wants_id'], False))
        self.assertNotIn('Final notice sent.', ' '.join(request['log']))
        request['due_at'] = clock.now() - 30 * clock.DAY
        self.assertEqual(tracker.chase(self.state)['complaints'], [], 'nobody ignored a notice they never got')
        self.assertEqual(self.state.get('skip', []), [], 'only the mail is set aside, not the broker')
        # Skipping a broker by name also throws away an answer still waiting for it.
        replies.read_reply(self.state, ref, 'Your request has been denied.')
        self.assertTrue(self.state['mail'])
        roster.skip_brokers(self.state, self.state['brokers'][request['broker']]['name'])
        self.assertEqual(self.state['mail'], [])
        self.assertEqual(tracker.chase(self.state), {'reminders': [], 'complaints': []}, 'nor reminded, though it is late')
        storage.save(self.state)
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            self.assertEqual(cli.main(['skip', ref]), 0)
        self.assertIn('nothing was waiting', shown.getvalue())

    def test_skip_with_the_reference_of_an_unsent_first_letter_leaves_that_broker_out(self):  # issue 64
        self.person()
        storage.save(self.state)
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            self.assertEqual(cli.main(['letters', '--limit', '2']), 0)
            alpha, beta = storage.load()['requests'].values()
            self.assertEqual(cli.main(['skip', alpha['ref']]), 0)  # what the send page says to do to leave one out
            self.assertEqual(cli.main(['sent', 'all']), 0)
        state, said = storage.load(), shown.getvalue()
        name = state['brokers'][alpha['broker']]['name']
        self.assertIn('Skipping 1 brokers: ' + name, said)
        self.assertEqual((alpha['ref'] in state['requests'], state['skip']), (False, [alpha['broker']]), 'thrown away, as when skipped by name')
        self.assertNotIn(name, (Path(self.folder.name) / 'outbox' / 'send.html').read_text(encoding='utf-8'))
        self.assertEqual(said.split('Marked as sent:')[1].split(), [beta['ref']])
        self.assertNotIn(alpha['broker'], [r['broker'] for r in tracker.prepare(state, 100)], 'and never written again')

    def test_sent_and_skip_take_only_the_email_named_when_several_share_a_reference(self):  # issue 67
        ref = self.sent_request('california')['ref']
        request = self.state['requests'][ref]
        replies.read_reply(self.state, ref, 'Please send a copy of your passport.')
        request['due_at'] = clock.now() - 1
        tracker.chase(self.state)  # the deadline passed while the answer still waits: two emails under one reference
        self.assertEqual([m['label'] for m in self.state['mail']], ['answer-wants_id', 'reminder'])
        page = Path(pages.write_send_page(self.state)).read_text(encoding='utf-8')
        self.assertTrue(ref + ':answer-wants_id' in page and ref + ':reminder' in page, 'each card shows what to type for it')
        storage.save(self.state)
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            self.assertEqual(cli.main(['sent', ref]), 1)
            self.assertEqual(cli.main(['skip', ref]), 1)
        self.assertIn('sent ' + ref + ':answer-wants_id', shown.getvalue(), 'it says how to name the one that went')
        self.assertIn('skip ' + ref + ':answer-wants_id', shown.getvalue())
        state = storage.load()
        self.assertEqual(len(state['mail']), 2, 'nothing is recorded or set aside when it is not clear which one')
        aside = json.loads(json.dumps(state))
        self.assertEqual(roster.skip_brokers(aside, ref + ':reminder')['set_aside'], [ref + ' (reminder)'])
        self.assertEqual([m['label'] for m in aside['mail']], ['answer-wants_id'], 'leaving out the reminder keeps the answer')
        self.assertEqual(tracker.record_sent(state, [ref + ':answer-wants_id']), [ref + ' (answer-wants_id)'])
        self.assertEqual([m['label'] for m in state['mail']], ['reminder'], 'the reminder still waits on the send page')
        self.assertEqual(tracker.record_sent(state, [ref]), [ref + ' (reminder)'], 'with one left, the reference alone is enough')
        log = ' '.join(state['requests'][ref]['log'])
        self.assertEqual((log.count('Answer wants id sent.'), log.count('Reminder sent.')), (1, 1))

    def test_status_tells_an_answer_written_from_an_answer_sent(self):  # issue 65
        ref = self.sent_request('california')['ref']
        replies.read_reply(self.state, ref, 'Please send a copy of your passport.')
        self.assertEqual(tracker.status(self.state)['by_state'], {'answer written, not sent': 1})
        tracker.mark_sent(self.state, [ref])  # the person sent it and said so
        self.assertEqual(tracker.status(self.state)['by_state'], {'you answered their excuse': 1})

    def test_find_tells_a_letter_waiting_to_go_from_one_sent(self):  # issue 66
        self.person()
        status = lambda name: roster.find_brokers(self.state, name)['brokers'][0]['status']
        letter, sheet = tracker.prepare(self.state, 1)[0], tracker.prepare(self.state, 1, 'Example Broker 2')[0]
        sheet.update(via='form')  # the same request as a form sheet, for a broker with only a form
        first, second = (self.state['brokers'][r['broker']]['name'] for r in (letter, sheet))
        self.assertEqual((status(first), status(second)), ('letter written, not sent', 'form sheet written, not submitted'))
        tracker.mark_sent(self.state, [letter['ref'], sheet['ref']])
        self.assertEqual((status(first), status(second)), ('already asked', 'already asked'))

    def test_a_broker_that_never_answers_a_reminder_can_be_reported_too(self):
        request = self.sent_request('canada_other')
        request['due_at'] = clock.now() - 1
        self.assertEqual(len(tracker.chase(self.state)['reminders']), 1)
        self.assertEqual([m['label'] for m in self.state['mail']], ['reminder'])
        self.assertEqual(tracker.chase(self.state)['complaints'], [], 'not straight after the reminder')
        request['reminded'] = clock.now() - 15 * clock.DAY
        self.assertEqual(tracker.chase(self.state)['complaints'], [], 'a reminder still waiting to go has not been ignored (issue 113)')
        tracker.mark_sent(self.state, [request['ref']])  # the reminder went
        self.assertEqual(tracker.chase(self.state)['complaints'], [], 'its days start when it goes')
        request['reminded'] = clock.now() - 15 * clock.DAY
        complaint = tracker.chase(self.state)['complaints'][0]
        self.assertEqual(complaint['why'], 'never answered, even after a reminder')
        self.assertEqual(complaint['regulator'], 'the Office of the Privacy Commissioner of Canada')
        # With no law behind the request there is nobody to report to.
        state = {'profile': None, 'brokers': {}, 'requests': {}}
        person.set_profile(state, 'Avery Exampleton', 'avery@example.com', '', '', '', 'other')
        roster.add_broker(state, 'Example Broker', 'privacy@broker.example.com')
        quiet = tracker.prepare(state)[0]
        tracker.mark_sent(state, [quiet['ref']])
        quiet.update(due_at=clock.now() - 40 * clock.DAY, reminded=clock.now() - 30 * clock.DAY)
        self.assertEqual(tracker.chase(state)['complaints'], [])

    def test_a_broker_that_only_said_received_is_reminded_once_and_can_be_reported_too(self):
        # "We received your request" is not a deletion: when the deadline passes with nothing more, the broker is asked
        # to confirm what it did, once, and a broker that stays quiet after that is reported like a silent one.
        request = self.sent_request('canada_other')
        self.assertEqual(replies.read_reply(self.state, request['ref'], 'Thank you. We have received your request.')['kind'], 'received')
        self.assertEqual(request['state'], 'acknowledged')
        self.assertEqual(tracker.chase(self.state)['reminders'], [], 'not before the deadline')
        request['due_at'] = clock.now() - 1
        reminders = tracker.chase(self.state)['reminders']
        self.assertEqual([r['ref'] for r in reminders], [request['ref']])
        self.assertRegex(reminders[0]['body'], r'That was \d+ days ago, and you have not confirmed that it was carried out\.')
        self.assertEqual(tracker.chase(self.state)['reminders'], [], 'one reminder, not a campaign')
        tracker.mark_sent(self.state, [request['ref']])  # the reminder went
        self.assertEqual(request['state'], 'acknowledged', 'they still said "received" and nothing more')
        self.assertEqual(tracker.chase(self.state)['complaints'], [], 'not straight after the reminder')
        request['reminded'] = clock.now() - 15 * clock.DAY
        complaint = tracker.chase(self.state)['complaints'][0]
        self.assertEqual(complaint['why'], 'did not carry it out, even after a reminder')
        self.assertEqual(complaint['regulator'], 'the Office of the Privacy Commissioner of Canada')

    def test_a_reminder_or_final_notice_counts_from_when_it_goes_not_when_it_is_written(self):
        # Issue 113: a complaint must never describe a notice the broker never got.
        request, start = self.sent_request('california'), clock.now()
        ref = request['ref']
        at = lambda days: mock.patch.object(clock, 'now', return_value=start + days * clock.DAY)
        replies.read_reply(self.state, ref, 'Please send a copy of your driver\'s license.')
        tracker.mark_sent(self.state, [ref])
        replies.read_reply(self.state, ref, 'We still require your photo ID.')
        self.assertEqual([m['label'] for m in self.state['mail']], ['final-notice'])
        with at(8):
            self.assertEqual(tracker.chase(self.state)['complaints'], [], 'written 8 days ago and never sent')
        with at(10):
            tracker.mark_sent(self.state, [ref])  # it went on day 10, so the broker has until day 17
        self.assertEqual(request['notice_due'], start + 17 * clock.DAY)
        with at(16):
            self.assertEqual(tracker.chase(self.state)['complaints'], [])
        with at(18):
            self.assertEqual(tracker.chase(self.state)['complaints'][0]['why'], 'refused twice and ignored the final notice')
        # A reminder is the same: written on day 0, sent on day 20, ignored only from day 20 + SILENCE_DAYS.
        quiet = self.sent_request('california')
        quiet['due_at'] = clock.now() - 1
        tracker.chase(self.state)
        with at(20):
            self.assertNotIn(quiet['ref'], [c['ref'] for c in tracker.chase(self.state)['complaints']], 'still waiting to go')
            tracker.mark_sent(self.state, [quiet['ref']])
        with at(20 + tracker.SILENCE_DAYS - 1):
            self.assertNotIn(quiet['ref'], [c['ref'] for c in tracker.chase(self.state)['complaints']])
        with at(20 + tracker.SILENCE_DAYS + 1):
            self.assertIn(quiet['ref'], [c['ref'] for c in tracker.chase(self.state)['complaints']])

    def test_a_broker_that_wrote_back_is_never_told_it_did_not_answer(self):
        request = self.sent_request('california')
        replies.read_reply(self.state, request['ref'], 'To process your request, please provide a copy of a government-issued photo ID.')
        request['due_at'] = clock.now() - 1
        reminder = tracker.chase(self.state)['reminders'][0]
        self.assertNotIn('no answer', reminder['body'], 'they did answer: a broker could wave the reminder away on that')
        self.assertIn('you have not confirmed that it was carried out', reminder['body'])
        tracker.mark_sent(self.state, [request['ref'] + ':answer-wants_id', request['ref'] + ':reminder'])  # the answer and the reminder went
        request['reminded'] = clock.now() - 40 * clock.DAY
        self.assertEqual(tracker.chase(self.state)['complaints'][0]['why'], 'did not carry it out, even after a reminder')

    def test_state_survives_a_restart_and_is_one_plain_file(self):
        self.sent_request()
        storage.save(self.state)
        again = storage.load()
        self.assertEqual(again, self.state)
        self.assertEqual(tracker.status(again)['by_state'], {'sent, waiting': 1})
        self.assertEqual([p.name for p in Path(self.folder.name).iterdir() if p.is_file()], ['state.json'])

    def test_a_form_that_demands_id_is_not_the_end_of_the_request(self):
        # 1. They already had the request by email and sent you to a form that wants ID: the demand is answered.
        request = self.sent_request('california')
        replies.read_reply(self.state, request['ref'], 'Please submit your request through our privacy portal.')
        self.assertEqual(request['state'], 'form')
        result = tracker.form_demands_id(self.state, request['ref'])
        self.assertEqual(result['kind'], 'wants_id')
        self.assertIn('I do not agree to send one', result['answer']['body'])
        self.assertEqual(request['state'], 'answered')
        self.assertEqual([m['label'] for m in self.state['mail']], ['answer-wants_id'])
        # 2. A broker that also has an email address, and whose form was never submitted: the letter goes by email and says why.
        self.state['brokers']['me-both'] = {'name': 'Both Ways Broker', 'email': 'privacy@both.example.com', 'website': 'both.example.com', 'rights_url': 'both.example.com/privacy', 'source': 'added by you'}
        ref = records.new_ref()
        self.state['requests'][ref] = {'ref': ref, 'broker': 'me-both', 'law': 'ccpa', 'state': 'draft', 'via': 'form', 'subject': 'x', 'body': 'x', 'sent_at': 0, 'due_at': 0, 'answers': []}
        result = tracker.form_demands_id(self.state, ref)
        moved = self.state['requests'][ref]
        self.assertEqual((moved['state'], 'via' in moved), ('draft', False))
        self.assertIn('will not accept this request without a government identity document', moved['body'])
        self.assertIn('1798.105', moved['body'])
        self.assertIn(ref, [item['ref'] for item in records.unsent(self.state)], 'it is on the send page now')
        self.assertIn('send page', result['meaning'])
        # 3. No email anywhere and the only form wants ID: that is a refusal, and the regulator is next.
        self.state['brokers']['me-wall'] = {'name': 'Form Only Broker', 'email': '', 'website': 'wall.example.com', 'rights_url': '', 'source': 'added by you'}
        wall = tracker.prepare_forms(self.state, 5)[0]
        result = tracker.form_demands_id(self.state, wall['ref'])
        self.assertEqual(wall['state'], 'id_wall')
        self.assertIn('Complain to the California Privacy Protection Agency', result['meaning'])
        complaints = [c for c in tracker.chase(self.state)['complaints'] if c['ref'] == wall['ref']]
        self.assertEqual(complaints[0]['why'], 'takes requests only through a form that demands an identity document')
        self.assertIn('screenshot of the form', complaints[0]['include'])
        self.assertIn('their only form demands ID', tracker.status(self.state)['by_state'])
        # A request that is not on a form cannot be marked this way.
        other = tracker.prepare(self.state, 1)[0]
        with self.assertRaises(errors.Oops):
            tracker.form_demands_id(self.state, other['ref'])
        with self.assertRaises(errors.Oops):
            tracker.form_demands_id(self.state, 'req-nope')

    def test_broken_form_switches_to_email_and_includes_form_url(self):
        # 1. Previously emailed, broker replied pointing to a form, and the form is broken.
        request = self.sent_request('california')
        replies.read_reply(self.state, request['ref'], 'Please submit your request at https://portal.example.com/optout.')
        self.assertEqual(request['state'], 'form')
        result = tracker.form_broken(self.state, request['ref'])
        self.assertEqual(result['kind'], 'broken_form')
        self.assertEqual(result['form_url'], 'https://portal.example.com/optout')
        self.assertEqual(request['state'], 'answered')
        self.assertIn('https://portal.example.com/optout', result['answer']['body'])
        self.assertIn('broken and cannot be submitted', result['answer']['body'])
        self.assertEqual([m['label'] for m in self.state['mail']], ['broken-form'])
        self.assertTrue(request['form_broken'])

        # 1b. If that broken-form email bounces (or they reply use_form again), do not re-queue the broken form.
        bounce_res = replies.read_reply(self.state, request['ref'], '550 5.1.10 User unknown: dataprivacy@example.com')
        self.assertEqual(bounce_res['kind'], 'bounced')
        self.assertEqual(request['state'], 'bounced')
        self.assertFalse(records.form_waiting(request))
        self.assertIn('already marked broken', bounce_res['meaning'])

        # 2. Form-first request for a broker that also has an email: switches to email draft with form link.
        self.state['brokers']['me-broken'] = {
            'name': 'Broken Form Broker',
            'email': 'privacy@broken.example.com',
            'website': 'broken.example.com',
            'rights_url': 'https://broken.example.com/privacy',
            'source': 'added by you',
        }
        ref = records.new_ref()
        self.state['requests'][ref] = {
            'ref': ref, 'broker': 'me-broken', 'law': 'ccpa', 'state': 'draft',
            'via': 'form', 'subject': 'x', 'body': 'x', 'sent_at': 0, 'due_at': 0, 'answers': [],
        }
        result2 = tracker.form_broken(self.state, ref)
        moved = self.state['requests'][ref]
        self.assertEqual((moved['state'], 'via' in moved), ('draft', False))
        self.assertIn('https://broken.example.com/privacy', moved['body'])
        self.assertIn('broken and cannot be submitted', moved['body'])
        self.assertIn(ref, [item['ref'] for item in records.unsent(self.state)])
        self.assertIn('Unsent Drafts', result2['meaning'])

        # 3. No email on file: explains we cannot email them.
        self.state['brokers']['me-noemail'] = {
            'name': 'No Email Broker', 'email': '', 'website': 'noemail.example.com',
            'rights_url': 'https://noemail.example.com/form', 'source': 'added by you',
        }
        ref3 = records.new_ref()
        self.state['requests'][ref3] = {
            'ref': ref3, 'broker': 'me-noemail', 'law': 'ccpa', 'state': 'form',
            'via': 'form', 'subject': '', 'body': 'x', 'sent_at': 0, 'due_at': 0, 'answers': [],
        }
        result3 = tracker.form_broken(self.state, ref3)
        self.assertIn('no email address', result3['meaning'])

        # 4. Guards against non-form or missing request.
        other = tracker.prepare(self.state, 1)[0]
        with self.assertRaises(errors.Oops):
            tracker.form_broken(self.state, other['ref'])
        with self.assertRaises(errors.Oops):
            tracker.form_broken(self.state, 'req-nope')

    def test_one_command_does_the_whole_routine_and_can_run_again_and_again(self):
        self.person('california')
        storage.save(self.state)
        offline = mock.patch.object(urllib.request, 'urlopen', side_effect=OSError('offline'))
        with offline, mock.patch.object(registry, 'BUNDLED_LIST', Path(self.folder.name, 'none.json')):
            first = tracker.routine(self.state, 5)
            self.assertEqual((first['letters_written'], first['waiting_to_send'], first['sent']), (5, 5, []))
            self.assertIn('not refreshed', first['notes'][0], 'a list that cannot be refreshed does not stop the run')
            self.assertTrue(Path(first['send_page']).exists() and Path(first['forms_page']).exists())
            again = tracker.routine(self.state, 5)
            self.assertEqual(again['letters_written'], 5, 'the next five brokers, never the same ones')
            self.assertEqual(len({r['broker'] for r in self.state['requests'].values()}), 10)
            # A late broker gets its reminder on the next run, once.
            ref = next(iter(self.state['requests']))
            tracker.mark_sent(self.state, [ref])
            self.state['requests'][ref]['due_at'] = clock.now() - 1
            self.assertEqual(tracker.routine(self.state, 0)['reminders_written'], 1)
            self.assertEqual(tracker.routine(self.state, 0)['reminders_written'], 0)
            # Asked to send with no password set: nothing goes out, and it says why.
            quiet = tracker.routine(self.state, 0, send=True)
            self.assertEqual(quiet['sent'], [])
            self.assertIn('Nothing was sent', quiet['notes'][-1])
            # With the password set, it sends and records.
            person.set_profile(self.state, 'Avery Exampleton', 'avery@gmail.com', 'Sampleville', 'CA', 'USA', 'california')
            seen, server, no_wait = self.mail_server()
            with server, no_wait, mock.patch.dict(os.environ, {'FDB_SMTP_PASS': 'app-password-for-test'}):
                sent = tracker.routine(self.state, 0, send=True)
            self.assertEqual(len(sent['sent']), len(seen['messages']))
            self.assertGreater(len(seen['messages']), 0)
            self.assertEqual(sent['waiting_to_send'], 0)
            storage.save(self.state)
            with contextlib.redirect_stdout(io.StringIO()) as shown:
                self.assertEqual(cli.main(['auto', '--limit', '2']), 0)
        self.assertIn('Letters written:         2', shown.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            os.environ['FDB_HOME'] = tempfile.mkdtemp(dir=self.folder.name)
            self.assertEqual(cli.main(['auto']), 1, 'before setup it explains itself')
        self.assertIn('setup', shown.getvalue())

    def test_overdue_form_only_broker_never_queues_a_broken_reminder(self):
        self.person('california')
        self.state['brokers']['form-only'] = {'name': 'Form Only Broker Inc', 'email': '', 'website': 'https://formonly.example.com', 'rights_url': 'https://formonly.example.com/privacy'}
        sheet = tracker.prepare_forms(self.state, 1)[0]
        tracker.mark_sent(self.state, [sheet['ref']])
        sheet['due_at'] = clock.now() - 1
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            commands.do_chase(self.state)
        self.assertIn('placed on your forms page', shown.getvalue())
        self.assertIn('forms.html', shown.getvalue())
        self.assertEqual(self.state.get('mail', []), [])
        self.assertEqual(records.unsent(self.state), [])
        self.assertEqual(sheet['state'], 'form')
        self.assertTrue(sheet.get('reminded'))
        page = Path(storage.home(), 'outbox', 'forms.html').read_text(encoding='utf-8')
        self.assertIn('Form Only Broker Inc', page)
        self.assertIn('<small>reminder</small>', page)
        self.assertEqual(tracker.chase(self.state), {'reminders': [], 'complaints': []}, 'no duplicate reminder or premature complaint before submitting')
        self.assertEqual(tracker.mark_sent(self.state, [sheet['ref']]), [sheet['ref']])
        self.assertEqual(sheet['state'], 'sent')
        self.assertEqual(sheet['due_at'] - sheet['reminded'], tracker.SILENCE_DAYS * clock.DAY)
        self.assertEqual(tracker.chase(self.state), {'reminders': [], 'complaints': []}, 'not before SILENCE_DAYS after the reminder')
        sheet['reminded'] = clock.now() - (tracker.SILENCE_DAYS + 1) * clock.DAY
        chased = tracker.chase(self.state)
        self.assertEqual(chased['reminders'], [])
        self.assertEqual(len(chased['complaints']), 1)
        self.assertEqual(chased['complaints'][0]['ref'], sheet['ref'])
        self.assertEqual(chased['complaints'][0]['why'], 'never answered, even after a reminder')
        self.assertEqual(chased['complaints'][0]['regulator'], 'the California Privacy Protection Agency')
        self.assertEqual(self.state.get('mail', []), [])
        # Without a governing law there is a form reminder, then no regulator complaint and still no broken email.
        person.set_profile(self.state, 'Avery Exampleton', 'avery@example.com', '', '', '', 'other')
        self.state['brokers']['form-other'] = {'name': 'Form Only Other LLC', 'email': '', 'website': 'https://otherform.example.com'}
        other_sheet = tracker.prepare_forms(self.state, 1, 'other')[0]
        tracker.mark_sent(self.state, [other_sheet['ref']])
        other_sheet['due_at'] = clock.now() - 1
        chased_other = tracker.chase(self.state)
        self.assertEqual([r['ref'] for r in chased_other['reminders']], [other_sheet['ref']])
        self.assertNotIn('to', chased_other['reminders'][0])
        self.assertEqual(chased_other['reminders'][0]['form'], 'https://otherform.example.com')
        tracker.mark_sent(self.state, [other_sheet['ref']])
        other_sheet['reminded'] = clock.now() - (tracker.SILENCE_DAYS + 1) * clock.DAY
        self.assertEqual([c for c in tracker.chase(self.state)['complaints'] if c['ref'] == other_sheet['ref']], [])
        self.assertEqual(self.state.get('mail', []), [])

    def test_duplicate_mark_sent_logs_once_and_dead_email_clears_queued_mail(self):
        request = self.sent_request('california')
        draft = tracker.prepare(self.state, 1)[0]
        self.assertEqual(tracker.mark_sent(self.state, [draft['ref'], draft['ref']]), [draft['ref']])
        self.assertEqual(sum('Sent.' in line for line in draft['log']), 1)
        replies.read_reply(self.state, request['ref'], 'Please send a copy of your passport.')
        self.assertEqual([m['label'] for m in self.state['mail']], ['answer-wants_id'])
        roster.take(self.state, {request['broker']: {'name': self.state['brokers'][request['broker']]['name'], 'email': '', 'website': 'https://broker1.example.com'}})
        self.assertEqual(self.state['mail'], [])
        self.assertEqual(records.unsent(self.state), [])

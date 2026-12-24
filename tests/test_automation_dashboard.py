"""Tests for the attention queue, safe automation helpers, watchdog, sendmail/sandbox, MAPS ingest, and dashboard API."""

import json
from unittest import mock

from fuck_data_brokers import attention, clock, inbound, outbound, replies, server, storage, tracker
from .support import FdbCase


class AutomationDashboardTests(FdbCase):
    def test_unclear_reply_creates_attention_item_and_resolves_with_teach(self):
        req = self.sent_request()
        res = replies.read_reply(self.state, req['ref'], 'We have escalated your inquiry to our compliance committee.')
        self.assertEqual(res['kind'], 'unclear')
        items = attention.open_items(self.state)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['kind'], 'unclear')

        resolved = attention.resolve_item(
            self.state, items[0]['id'], 'resolve',
            classify_as='done', teach_phrase='escalated your inquiry to our compliance committee',
        )
        self.assertEqual(resolved['item']['status'], 'resolved')
        self.assertEqual(self.state['requests'][req['ref']]['state'], 'done')

    def test_click_link_extraction_and_safe_same_domain_verification(self):
        req = self.sent_request()
        res = replies.read_reply(
            self.state, req['ref'],
            'Please click the following link to confirm: https://broker1.example.com/verify?t=abc or https://evil.example.org/phish',
        )
        self.assertEqual(res['kind'], 'click_link')
        items = attention.open_items(self.state)
        self.assertEqual(len(items), 1)
        links = items[0]['links']
        self.assertTrue(any(l['safe_same_domain'] and 'broker1.example.com' in l['url'] for l in links))
        self.assertTrue(any(not l['safe_same_domain'] and 'evil.example.org' in l['url'] for l in links))

        broker = self.state['brokers'][req['broker']]
        with self.assertRaises(Exception):
            attention.verify_link('https://evil.example.org/phish', broker)

        verified = attention.auto_verify_safe_links(
            self.state,
            fetch=lambda url: (200, url, '<title>Confirmed</title>'),
        )
        self.assertEqual(len(verified), 1)
        self.assertEqual(attention.open_items(self.state), [])

    def test_sandbox_send_and_sendmail_transport(self):
        self.person()
        req = tracker.prepare(self.state, 1)[0]
        sent = tracker.send_all(self.state, limit=1, transport='sandbox')
        self.assertEqual(sent, [req['ref']])
        self.assertEqual(self.state['requests'][req['ref']]['state'], 'sent')
        sandbox_eml = storage.home() / 'outbox' / 'sandbox' / (req['ref'] + '-request.eml')
        self.assertTrue(sandbox_eml.exists())
        self.assertIn(b'X-FDB-Ref: ' + req['ref'].encode('ascii'), sandbox_eml.read_bytes())

        req2 = tracker.prepare(self.state, 1)[0]
        with mock.patch('os.path.exists', return_value=True), mock.patch('subprocess.run') as run_mock:
            run_mock.return_value = mock.Mock(returncode=0, stderr=b'', stdout=b'')
            sent2 = tracker.send_all(self.state, limit=1, transport='sendmail')
        self.assertEqual(sent2, [req2['ref']])
        self.assertTrue(run_mock.called)

    def test_maps_ingest_raw_and_unmatched_persistence(self):
        req = self.sent_request()
        raw_reply = (
            'From: Privacy@Broker1.example.com\r\n'
            'To: avery@example.com\r\n'
            'Subject: Re: Deletion Request [' + req['ref'] + ']\r\n'
            'Message-ID: <msg-1@broker1.example.com>\r\n'
            '\r\n'
            'Your personal data has been deleted from our database.\r\n'
        )
        out = inbound.ingest_raw(self.state, raw_reply)
        self.assertEqual(out['status'], 'processed')
        self.assertEqual(self.state['requests'][req['ref']]['state'], 'done')

        raw_stranger = (
            'From: stranger@other-vendor.example.net\r\n'
            'To: avery@example.com\r\n'
            'Subject: Re: [' + req['ref'] + ']\r\n'
            'Message-ID: <msg-2@other-vendor.example.net>\r\n'
            '\r\n'
            'Please confirm.\r\n'
        )
        out2 = inbound.ingest_raw(self.state, raw_stranger)
        self.assertEqual(out2['result']['kind'], 'stranger')
        self.assertTrue(any(i['kind'] == 'unmatched_email' for i in attention.open_items(self.state)))

    def test_watchdog_recheck_and_repeat_offender_flagging(self):
        req = self.sent_request()
        replies.read_reply(self.state, req['ref'], 'Your data has been deleted.')
        self.assertEqual(self.state['requests'][req['ref']]['state'], 'done')
        self.state['config'] = {'watchdog_days': 30}
        self.state['requests'][req['ref']]['sent_at'] = clock.now() - 31 * clock.DAY

        wd = tracker.watchdog_summary(self.state)
        self.assertEqual(wd['due_now'], 1)

        new_reqs = tracker.prepare(self.state, limit=1)
        self.assertEqual(len(new_reqs), 1)
        recheck = new_reqs[0]
        self.assertEqual(recheck['broker'], req['broker'])
        self.assertEqual(recheck['cycle'], 2)
        self.assertEqual(recheck['prior_ref'], req['ref'])

        tracker.mark_sent(self.state, [recheck['ref']])
        replies.read_reply(self.state, recheck['ref'], 'Your data has been deleted again.')
        self.assertTrue(self.state['requests'][recheck['ref']]['repeat_offender'])
        self.assertTrue(self.state['brokers'][recheck['broker']]['repeat_offender'])

    def test_server_api_endpoints_and_daemon(self):
        self.sent_request()
        storage.save(self.state)
        daemon = server.DaemonController(interval=300, enabled=False)

        code, status_data = server.handle_api('GET', '/fdb/api/status', {}, b'', daemon)
        self.assertEqual(code, 200)
        self.assertTrue(status_data['profile_ready'])

        code, creds = server.handle_api('POST', '/api/credentials', {}, json.dumps({'password': 'secret'}).encode('utf-8'), daemon)
        self.assertEqual(code, 200)
        self.assertTrue(creds['credentials_set'])
        self.assertEqual(daemon.password, 'secret')

        code, cfg = server.handle_api('POST', '/api/daemon', {}, json.dumps({'action': 'config', 'transport': 'sandbox', 'watchdog_days': 90}).encode('utf-8'), daemon)
        self.assertEqual(code, 200)
        self.assertEqual(cfg['config']['transport'], 'sandbox')
        self.assertEqual(cfg['config']['watchdog_days'], 90)

        with mock.patch('fuck_data_brokers.roster.load_brokers', return_value={'new': 0}), \
             mock.patch('fuck_data_brokers.attention.auto_check_forms', return_value={'checked': [], 'converted_noid': [], 'failed': []}):
            code, run_res = server.handle_api('POST', '/api/daemon', {}, json.dumps({'action': 'run'}).encode('utf-8'), daemon)
        self.assertEqual(code, 200)
        self.assertIn('summary', run_res)
        self.assertNotIn('error', run_res['summary'])

        item = attention.record_unmatched_email(self.state, ref='req-1', sender='x@y.com', text='hi')
        storage.save(self.state)
        code, dis_res = server.handle_api('POST', '/api/attention/resolve', {}, json.dumps({'id': item['id'], 'action': 'dismiss'}).encode('utf-8'), daemon)
        self.assertEqual(code, 200)
        self.assertEqual(dis_res['item']['status'], 'dismissed')

        req_link = self.sent_request()
        link_item = attention.record_click_link(self.state, req_link['ref'], 'Use the link below: https://other.example.com/opt-out')
        storage.save(self.state)
        code, rec_res = server.handle_api(
            'POST',
            '/api/attention/resolve',
            {},
            json.dumps({'id': link_item['id'], 'action': 'resolve', 'classify_as': 'no_record'}).encode('utf-8'),
            daemon,
        )
        self.assertEqual(code, 200)
        self.assertEqual(rec_res['item']['status'], 'resolved')
        self.assertEqual(rec_res['item']['resolution'], 'classified:no_record')
        self.assertEqual(storage.load()['requests'][req_link['ref']]['state'], 'no_record')

        req_form = self.sent_request()
        self.state['requests'][req_form['ref']]['state'] = 'form'
        self.state['requests'][req_form['ref']]['via'] = 'form'
        storage.save(self.state)
        code, skip_res = server.handle_api('POST', '/api/forms/action', {}, json.dumps({'ref': req_form['ref'], 'action': 'skip'}).encode('utf-8'), daemon)
        self.assertEqual(code, 200)
        self.assertEqual(skip_res['skipped'], req_form['ref'])
        after_skip = storage.load()
        self.assertEqual(after_skip['requests'][req_form['ref']]['state'], 'skipped')
        self.assertIn(req_form['broker'], after_skip['skip'])

        req_broken = self.sent_request()
        self.state['requests'][req_broken['ref']]['state'] = 'form'
        self.state['requests'][req_broken['ref']]['via'] = 'form'
        self.state['requests'][req_broken['ref']]['form_url'] = 'https://broken-portal.example.com/form'
        storage.save(self.state)
        code, broken_res = server.handle_api('POST', '/api/forms/action', {}, json.dumps({'ref': req_broken['ref'], 'action': 'broken_form'}).encode('utf-8'), daemon)
        self.assertEqual(code, 200)
        self.assertEqual(broken_res['kind'], 'broken_form')
        self.assertEqual(broken_res['form_url'], 'https://broken-portal.example.com/form')
        after_broken = storage.load()
        self.assertEqual(after_broken['requests'][req_broken['ref']]['state'], 'answered')
        self.assertEqual([m['label'] for m in after_broken['mail']], ['broken-form'])
        self.assertIn('https://broken-portal.example.com/form', after_broken['mail'][0]['body'])

        links = attention.extract_links(
            'Use https://www.google.com/url?q=https://example-broker.test/opt-out%23form&source=gmail',
            {'name': 'Example', 'email': 'privacy@example-broker.test', 'website': 'https://example-broker.test'},
        )
        self.assertEqual(links[0]['url'], 'https://example-broker.test/opt-out#form')
        self.assertTrue(links[0]['safe_same_domain'])

        from pathlib import Path
        with mock.patch.object(outbound, 'MAPS_LIB', Path('/tmp')), \
             mock.patch('fuck_data_brokers.outbound.subprocess.run', return_value=mock.Mock(returncode=0)) as mrun:
            st_maps = storage.load()
            st_maps['config'] = {'maps_user': 'andrew', 'transport': 'smtp'}
            req_done = self.sent_request()
            st_maps['requests'][req_done['ref']] = req_done
            st_maps['brokers'][req_done['broker']] = {'name': 'Maps Test Broker', 'email': 'privacy@mapstest.example'}
            replies.read_reply(st_maps, req_done['ref'], 'Your personal information has been deleted.')
            self.assertEqual(st_maps['requests'][req_done['ref']]['state'], 'done')
            self.assertTrue(mrun.called)
            self.assertIn('privacy@mapstest.example', mrun.call_args[0][0])

        req_cmp = self.sent_request()
        self.state['requests'][req_cmp['ref']]['state'] = 'refused'
        self.state['requests'][req_cmp['ref']]['answers'].append('final_notice')
        self.state['requests'][req_cmp['ref']]['complaint_filed'] = 1797300000
        storage.save(self.state)
        code, cf_res = server.handle_api('GET', '/api/requests', {'state': ['complaint_filed']}, b'', daemon)
        self.assertEqual(code, 200)
        self.assertEqual([r['ref'] for r in cf_res['rows']], [req_cmp['ref']])
        code, fn_res = server.handle_api('GET', '/api/requests', {'state': ['final_notice']}, b'', daemon)
        self.assertEqual(code, 200)
        self.assertEqual([r['ref'] for r in fn_res['rows']], [req_cmp['ref']])

    def test_unsent_view_and_single_send(self):
        daemon = server.DaemonController(interval=300, enabled=False)
        req1 = self.sent_request()
        self.state['requests'][req1['ref']]['state'] = 'draft'
        self.state['requests'][req1['ref']]['sent_at'] = 0

        req2 = self.sent_request()
        self.state['mail'] = [{'ref': req2['ref'], 'label': 'reminder', 'subject': 'Reminder', 'body': 'Please reply.'}]
        storage.save(self.state)

        code, unsent_res = server.handle_api('GET', '/api/unsent', {}, b'', daemon)
        self.assertEqual(code, 200)
        self.assertEqual(len(unsent_res['unsent']), 2)

        code, send_one = server.handle_api('POST', '/api/send', {}, json.dumps({'ref': req2['ref'], 'label': 'reminder', 'transport': 'sandbox'}).encode('utf-8'), daemon)
        self.assertEqual(code, 200)
        self.assertEqual(len(send_one['sent']), 1)
        self.assertIn(req2['ref'], send_one['sent'][0])

        code, after_one = server.handle_api('GET', '/api/unsent', {}, b'', daemon)
        self.assertEqual(code, 200)
        self.assertEqual([u['ref'] for u in after_one['unsent']], [req1['ref']])

        code, send_rest = server.handle_api('POST', '/api/send', {}, json.dumps({'transport': 'sandbox'}).encode('utf-8'), daemon)
        self.assertEqual(code, 200)
        self.assertEqual(send_rest['sent'], [req1['ref']])

        html = server.DASHBOARD_FILE.read_text(encoding='utf-8')
        self.assertIn('id="tab-unsent"', html)
        self.assertIn('loadUnsent()', html)
        self.assertIn('sendSingleDraft(', html)
        self.assertIn('dismissDraft(', html)
        self.assertIn('Send Queue', html)

    def test_dismiss_unsent_followup_draft(self):
        daemon = server.DaemonController(interval=300, enabled=False)
        req = self.sent_request()
        self.state['mail'] = [{'ref': req['ref'], 'label': 'final-notice', 'subject': 'Final', 'body': 'Notice.'}]
        req['answers'] = ['final_notice']
        storage.save(self.state)

        code, res = server.handle_api('POST', '/api/unsent/dismiss', {}, json.dumps({'ref': req['ref'], 'label': 'final-notice'}).encode('utf-8'), daemon)
        self.assertEqual(code, 200)
        self.assertEqual(res['dismissed'], [req['ref'] + ' (final-notice)'])

        code, after = server.handle_api('GET', '/api/unsent', {}, b'', daemon)
        self.assertEqual(code, 200)
        self.assertEqual(after['unsent'], [])
        reloaded = storage.load()
        self.assertNotEqual(reloaded['requests'][req['ref']]['state'], 'skipped')
        self.assertEqual(reloaded['requests'][req['ref']]['answers'], [])

    def test_requests_all_returns_past_200(self):
        daemon = server.DaemonController(interval=300, enabled=False)
        for i in range(205):
            ref = f'req-{i:08x}'
            bkey = f'broker-{i:03d}'
            self.state['brokers'][bkey] = {'name': f'Broker {i:03d}', 'email': f'privacy{i}@example.invalid'}
            self.state['requests'][ref] = {'ref': ref, 'broker': bkey, 'state': 'sent', 'sent_at': 1000 + i, 'due_at': 2000 + i}
        storage.save(self.state)

        code, capped = server.handle_api('GET', '/api/requests', {'size': ['200']}, b'', daemon)
        self.assertEqual(code, 200)
        self.assertEqual(len(capped['rows']), 200)
        self.assertEqual(capped['total'], 205)

        code, all_res = server.handle_api('GET', '/api/requests', {'all': ['1']}, b'', daemon)
        self.assertEqual(code, 200)
        self.assertEqual(len(all_res['rows']), 205)
        self.assertEqual(all_res['total'], 205)

        html = server.DASHBOARD_FILE.read_text(encoding='utf-8')
        self.assertIn("api('/requests?all=1')", html)
        self.assertIn('(a.ref || \'\').localeCompare(b.ref || \'\')', html)

    def test_ticketing_and_sent_id_replies_auto_attach(self):
        req1 = self.sent_request()
        raw_ticket = (
            'From: 1746136851@tickets.helpdesk.com\r\n'
            'To: person@example.invalid\r\n'
            f'Subject: Re: Deletion request [{req1["ref"]}]\r\n'
            'Message-ID: <ticket-1@helpdesk.com>\r\n'
            '\r\n'
            'Your information has been removed as requested.\r\n'
        ).encode('utf-8')
        out1 = inbound.ingest_raw(self.state, raw_ticket)
        self.assertEqual(out1['result']['kind'], 'done')
        self.assertEqual(self.state['requests'][req1['ref']]['state'], 'done')

        req2 = self.sent_request()
        req2['sent_ids'] = ['<outbound-xyz@example.invalid>']
        raw_replied = (
            'From: support@unrelated-vendor.example.net\r\n'
            'To: person@example.invalid\r\n'
            f'Subject: Re: Deletion request [{req2["ref"]}]\r\n'
            'In-Reply-To: <outbound-xyz@example.invalid>\r\n'
            'Message-ID: <vendor-2@unrelated-vendor.example.net>\r\n'
            '\r\n'
            'Your information has been removed as requested.\r\n'
        ).encode('utf-8')
        out2 = inbound.ingest_raw(self.state, raw_replied)
        self.assertEqual(out2['result']['kind'], 'done')
        self.assertEqual(self.state['requests'][req2['ref']]['state'], 'done')

        req3 = self.sent_request()
        raw_forged = (
            'Authentication-Results: mx.example.invalid; dmarc=fail\r\n'
            'From: spoofed@tickets.helpdesk.com\r\n'
            'To: person@example.invalid\r\n'
            f'Subject: Re: Deletion request [{req3["ref"]}]\r\n'
            'Message-ID: <forged-3@helpdesk.com>\r\n'
            '\r\n'
            'Your information has been removed as requested.\r\n'
        ).encode('utf-8')
        out3 = inbound.ingest_raw(self.state, raw_forged)
        self.assertEqual(out3['result']['kind'], 'unconfirmed')
        self.assertEqual(self.state['requests'][req3['ref']]['state'], 'sent')

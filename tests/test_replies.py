"""Reading replies: what an excuse means, what to answer, and rules people teach it."""

import contextlib
import io
import textwrap
from pathlib import Path
from unittest import mock

from fuck_data_brokers import cli, clock, errors, inbound, laws, person, records, replies, roster, storage, templates, tracker

from .support import FdbCase


class ReplyTests(FdbCase):
    def test_replies_are_read_for_what_they_mean(self):
        cases = {
            'Your information has been deleted from our systems.': 'done',
            'We have removed your records and opted you out of future sales.': 'done',
            'We were unable to locate any records matching the information provided.': 'no_record',
            'To proceed, please send a copy of your government-issued photo ID.': 'wants_id',
            'Please submit your request through our privacy portal.': 'use_form',
            'This mailbox does not accept privacy requests by email.': 'use_form',
            'We need additional information to locate your record.': 'wants_details',
            'We are unable to process your request.': 'refused',
            'Your request has been denied.': 'refused',
            'Thank you for contacting us. We have received your request. Ticket 48213.': 'received',
            'Greetings from the support team.': 'unclear',
            # Replies that were once misread. A wrong "no record" would close a request that is still open.
            'We do not have sufficient information to verify your identity. Please provide additional information.': 'wants_details',
            'Your data will be deleted within 45 days.': 'received',
            'Your request cannot be completed at this time.': 'refused',
            'We have not deleted your data because we could not verify you.': 'refused',
            'Unfortunately your information cannot be removed.': 'refused',
            'We have no record of you in our systems.': 'no_record',
            'We do not hold any personal information about you.': 'no_record',
            'To opt out, please visit https://example.com/optout': 'use_form',
            'Please click the link below to verify your email address and confirm your request.': 'click_link',
            'Your information has been deleted. If you need additional information, contact us.': 'done',
            # Something that will happen later, or is not needed, is not what the reply says now.
            'We will be in touch once all necessary actions have been completed.': 'received',
            'We will contact you if we need any additional information.': 'received',
            'You do not need to fill in the opt-out form.': 'unclear',
            'It has not been completed yet. Our team will email you when it is done.': 'received',
            # ... and the rest of a reply still counts.
            'After review, your information has been deleted.': 'done',
            'If you want us to proceed, please send a copy of your passport.': 'wants_id',
            'Once you provide additional information, we will continue.': 'wants_details',
            'If you would like us to proceed please provide additional information so we can locate you.': 'wants_details',
            'You do not need to call us. Please submit your request through our privacy portal.': 'use_form',
        }
        for text, kind in cases.items():
            self.assertEqual(replies.classify(text), kind, text)
        self.assertEqual(set(replies.MEANING), {kind for kind, _ in replies.REPLY_RULES} | {'unclear'})

    def test_real_replies_that_were_misread(self):
        # An acknowledgement that was read as "done", which would have closed the request and stopped the reminders.
        acknowledgement = (
            'Hi, Thank you for contacting us. We\'re writing to confirm that we have received your privacy request and have '
            'begun processing it in accordance with applicable privacy regulations. Our team is now working on your request, '
            'and we will be in touch if we need any additional information from you or once all necessary actions have been '
            'completed. If you have any questions or need additional assistance, please feel free to contact us. '
            'Reference Code: 0000. Regards, Privacy Officer')
        self.assertEqual(replies.classify(acknowledgement), 'received')
        # A status update that was read as "use our form", though it says the form is not needed.
        status = (
            'Thank you for following up, and we apologize for the delay in getting back to you. Here is where your request '
            'stands. The deletion request we submitted for you on November 26 is on file with our Data Privacy team under '
            'reference #0000. It has not been completed yet, so your information can still appear on our site until it is. '
            'You do not need to submit another request or fill in the opt-out form. The request on file covers it. Our Data '
            'Privacy team will email you directly once it is completed, or if they need anything more from you to verify the '
            'request. We are closing this ticket only because your question has been answered. Your removal request itself '
            'stays open with the Data Privacy team under reference #0000.')
        self.assertEqual(replies.classify(status), 'received')
        # An address that is not read for requests, which names the right one after some explanation: read as "use our form".
        moved = (
            'Hello, Thank you for contacting us. Please note that this mailbox (privacy@broker1.example.com) is not monitored for '
            'Data Subject Requests (DSRs). To ensure your request is received and processed promptly, please submit your request '
            'through one of the following channels: Data Subject Requests (DSRs) Email: requests@broker1.example.com Web Form: Privacy Center')
        self.assertEqual(replies.classify(moved), 'moved')
        request = self.sent_request('california')
        self.assertEqual(replies.read_reply(self.state, request['ref'], moved)['kind'], 'moved')
        self.assertEqual(self.state['brokers'][request['broker']]['email'], 'requests@broker1.example.com', 'the letter goes to the address they named on their own domain')
        # An autoreply that points to the broker's portal, read as "wants more details" because it offers further details.
        portal = (
            'THIS EMAIL RESPONSE IS AN AUTOREPLY. Thank you for contacting us. THIS EMAIL INBOX IS NOT MONITORED REGULARLY. '
            'IF YOU REQUIRE ACTION, PLEASE DO THE FOLLOWING: To ensure efficient processing of any request please utilize the '
            'appropriate link provided below to access our submission portal for the type of request you would like to make. '
            'If you would like to make a data deletion request, please click here. If you require further details regarding '
            'the type of request you would like to make or for general matters, please visit our Privacy Policy.')
        self.assertEqual(replies.classify(portal), 'use_form')
        for offer in ('For more information, please see our privacy policy.', 'For further details about our practices, visit our site.'):
            self.assertNotEqual(replies.classify(offer), 'wants_details', offer)
        for demand in ('If you want us to process this request please provide your full address and date of birth.',
                       'If you require us to delete your data please provide the email address associated with your account.',
                       'For further details on your request we will need your date of birth and postal address.'):
            self.assertEqual(replies.classify(demand), 'wants_details', demand)  # no comma to stop at, and still a demand
        # Replies from a run of several hundred brokers that were read as "unclear", "done" or "refused".
        # Each is a broker's own wording, trimmed, with names taken out.
        samples = {
            'Privacy requests sent by email are not processed. To opt out of the sale or sharing of your personal information, or to ask us to delete or show you your information, please use one of these two methods.': 'use_form',
            'This email address is dedicated to customer service inquiries and is not intended for privacy-related requests. We do not accept privacy requests submitted via email.': 'use_form',
            'We do not accept data requests through email. For data deletion requests you must submit through the privacy portal.': 'use_form',
            'To complete your request, please use our self-service removal form here.': 'use_form',
            'If you wish to make a personal information request, please use our Personal Information Request Form. That form is the designated method that we use.': 'use_form',
            'If you believe we have collected personal data on you, and would like it removed, please complete a request for removal by completing this form.': 'use_form',
            'In order to help you with your data rights request, you must fill out the following form.': 'use_form',
            'Please complete this Data Subject Request Form. We cannot process your request until we have received the completed form.': 'use_form',
            'You can exercise your privacy rights under applicable law, including GDPR, using our Privacy Choices Portal.': 'use_form',
            'Result. No record was found. We hold no personal data relating to the details you provided.': 'no_record',
            'A search based on your name, email and phone number has provided no results.': 'no_record',
            'We do not hold any information associated with your name, email, phone, address or other directly-identifiable information you may have provided.': 'no_record',
            'We have processed your data request, and we were unable to find any data matching your request in our records as of this date.': 'no_record',
            'Your privacy request is complete. We did not find your information in our records. We added the contact details you provided to our suppression list.': 'no_record',
            "Thanks for reaching out! We'll review your request and follow-up if necessary.": 'received',
            'Thanks for getting in touch with us. We aim to get back to all of our customers within 24 hours.': 'received',
            'Your request has been successfully submitted. Your Request ID is shown below.': 'received',
            'If you are asking us to delete your personal data, we can confirm that we will delete all personal data associated with your email.': 'received',
            'If you are a US resident writing about your rights under state privacy laws, you should submit your request using our webforms. More information about our privacy policies can be found at: https://example.com/privacy/.': 'use_form',
            'To submit a request to opt out, delete, or access personal information, please use our online privacy request form. All other fields are optional, though providing additional identifiers helps us locate and match your information.': 'use_form',
            'Thank you for submitting our online privacy request form. Your request has been received and will be processed.': 'received',
            'We have received your request through our online privacy request form. Your personal information has been deleted.': 'done',
        }
        # And what those wider rules must leave alone: "we could not find you" followed by a demand is still the demand, so it
        # gets its answer; thanks for a form is a receipt; a contact form in a footer is not a demand; a deletion is still done.
        samples.update({
            'We were unable to locate any records matching the information you provided. Please provide your date of birth and current address so we can search again.': 'wants_details',
            'We could not locate any records for you. To proceed, please send a copy of your government-issued ID.': 'wants_id',
            'We have processed your request. Unfortunately we could not find you; please provide your date of birth.': 'wants_details',
            'Thank you for completing our request form. Your ticket number is 12345.': 'received',
            'We have received your request and will respond within 45 days. Please do not reply to this email; for questions please use our contact form.': 'received',
            'You can use the form on our website or reply to this email, whichever you prefer. We have received your request.': 'received',
            'We have processed your request. Your data has been deleted. We could not find you on our marketing list.': 'done',
            # A portal's answer that also asks for "additional information" names its form as the way to give it (issue #55).
            'To process your request we need additional information. You must fill out the following form: Data Rights Request Form.': 'use_form',
        })
        for text, kind in samples.items():
            self.assertEqual(replies.classify(text), kind, text)

    def test_a_receipt_that_warns_or_invites_is_not_a_refusal_or_a_demand(self):
        # A broker's automatic receipt, trimmed, names taken out: read as "refused" for its warning about not replying.
        receipt = (
            'We received your privacy request. We received your request regarding information in our systems. This message does '
            'not confirm whether we hold any information about you. Verification. To protect people from unauthorized requests, '
            'we first confirm that a request is yours. You may receive a separate email asking you to confirm control of the email '
            'address, profile, or other identifier you gave us. Please reply within 15 days. If you do not, we will be unable to '
            'complete the request, but you are welcome to resubmit at any time. If you did not make this request, you can ignore these emails.')
        self.assertEqual(replies.classify(receipt), 'received')
        # A support ticket's receipt: read as "wants more details" for inviting more.
        ticket = (
            'Please type your reply above this line. Hi, We have received your Ticket Request 000000 and we will get back to you after '
            'our review has been completed. If you have any additional information or context to add to your request below, feel '
            'free to reply to this thread. We will be in touch soon!')
        self.assertEqual(replies.classify(ticket), 'received')
        for text in ('If we do not hear from you within 30 days, we cannot process your request.',
                     'Without your reply we will be unable to complete the request.'):
            self.assertNotEqual(replies.classify(text), 'refused', text)
        # A refusal is still a refusal, conditional on where you live or not, and so is a request already closed for want of an answer.
        for text in ('If you do not reside in California, we cannot honor your request.',
                     'We cannot process your request. If you do not agree, you may contact our regulator.',
                     'Your request was closed without a response from you and cannot be completed.'):
            self.assertEqual(replies.classify(text), 'refused', text)
        self.assertEqual(replies.classify('If you have additional information, please provide your date of birth and address.'), 'wants_details')

    def test_more_ways_of_saying_nothing_is_held(self):
        # Brokers' own wording, trimmed, names taken out: read as "unclear" or "received", so the request stayed open.
        for text in (
            'In response to your GDPR request: we have checked our systems and the e-mail address provided in your request does not exist in our database. There is nothing to erase.',
            'Please disregard my previous message. After further review, we do not maintain consumer data for anyone outside of the United States. Otherwise, we do not have any of your information on file.',
            "We searched for you and didn't find any records.",
            'We don’t see any profile for you on our site.',  # at a people-search site the profile is the listing
        ):
            self.assertEqual(replies.classify(text), 'no_record', text)
        # ... and what they must leave alone.
        for text, kind in {
            'We do not have any of your information on file yet. Please provide your date of birth so we can search.': 'wants_details',
            'We did not find any records under that email. Please send a copy of your passport.': 'wants_id',
            'Your data has been deleted. It no longer exists in our database.': 'done',
            # No account is not no data: a listing needs no account, and a refusal or a form behind it still counts.
            'We do not see any account associated with your email address, so we cannot verify your identity or process your request.': 'refused',
            "We don't see any account in your name. Your request has been denied because we only honour requests from account holders.": 'refused',
            "We don't see any account associated with this email. To remove your listing, please use our opt-out page.": 'use_form',
            'Thanks for reaching out! I have looked up your name and both email addresses and don’t see any account on our end.': 'unclear',
            # Asking you to look is not saying nothing is held, and a reference number that does not exist is not you.
            "Please search our site. If you don't see any records about you, there is nothing for us to remove.": 'unclear',
            'The reference number you quoted does not exist in our system. Please submit your request through our privacy portal.': 'use_form',
        }.items():
            self.assertEqual(replies.classify(text), kind, text)

    def test_four_more_ways_of_saying_nothing_is_held(self):
        # Brokers' own wording, trimmed, names taken out: each was read as "unclear" or "received".
        for text in (
            'Our DMP does not contain data attached to this personal identifier. To submit a verified request based on other identifiers please complete the flow at our opt-out page.',
            "Hi We don't have any data about you",
            'Hi, we did not identify any personal data connected to the information you provided, so there is nothing to erase and no processing to stop on our side. '
            'If you have specific reasons to believe that we hold your data, please send us the details and we will check further.',
            'We searched our records against the identifiers you provided. Based on the information provided, we do not have a record of the consumer identified in your request.',
        ):
            self.assertEqual(replies.classify(text), 'no_record', text)
        # A record of your request, problems they did not find, or a message that held no data says nothing about what
        # they hold on you. Read as nothing held, each would close a request that is still open.
        for text in ('We do not have a record of your previous request. Please send it again.',
                     'We do not have a record of you contacting us before.',
                     'This form does not contain any data fields for your address.',
                     'We did not identify any problems with your request, and we will now delete your data within 45 days.',
                     'We did not identify any issues with the form you submitted; your data will be processed within 30 days.',
                     'We could not identify you based on the information you provided.',
                     'The attachment did not contain any personal data about the requester, so we cannot verify you.',
                     'Our system does not contain any information about the request you mention.',
                     'We do not have a record of the consumer request you sent; please submit it through our portal.',
                     'We do not have a record of the individual request you mention.',
                     "We do not have a record of this person's previous request.",
                     'We received your request. Our team did not identify any records yet; the search takes up to 30 days.',
                     'We do not have any information about your request yet; we will respond within 45 days.',
                     'We do not have any data about you yet because your request is still being processed.'):
            self.assertNotEqual(replies.classify(text), 'no_record', text)

    def test_a_demand_after_deleted_or_nothing_held_reopens_nothing(self):
        # A broker confirmed the deletion, then its autoreply said "not sufficient information" again. Read as a fresh
        # demand, that reopened the request: an answer, then a final notice, then "chase" listed it for a complaint.
        demand = 'Thank you for the privacy request. We do not have sufficient information to complete your request.'
        for closing, settled in (('This confirms that we have completed the privacy request. The personal information has been deleted from our systems.', 'done'),
                                 ('We were unable to locate any records matching the information provided.', 'no_record')):
            request = self.sent_request('california')
            ref = request['ref']
            self.assertEqual(replies.read_reply(self.state, ref, closing)['kind'], settled)
            for again in (demand, demand, 'Please submit your request through our privacy portal.'):
                result = replies.read_reply(self.state, ref, again)
                self.assertIsNone(result['answer'], again)
                self.assertEqual(request['state'], settled, again)
            self.assertEqual(request['answers'], [])
            self.assertNotIn(ref, [item['ref'] for item in self.state['mail']])
            self.assertTrue(any('changes nothing' in line for line in request['log']))
        # Before a request is closed, a demand is still answered.
        request = self.sent_request('california')
        self.assertIsNotNone(replies.read_reply(self.state, request['ref'], demand)['answer'])

    def test_saying_we_did_not_ask_is_not_asking(self):
        # Brokers' own wording, trimmed, names taken out. Each was read as the demand it denies, and got a letter about
        # an ID or details nobody had asked for, then a final notice.
        for text, kind in {
            'Hello, We have not asked for any additional information. We processed and completed your request. We found no record matching the details you provided.': 'no_record',
            'The portal does not require government-issued identification. Please submit your request through our privacy portal.': 'use_form',
            "We didn't ask for your passport. Your data has been deleted.": 'done',
        }.items():
            self.assertEqual(replies.classify(text), kind, text)
        # A broker that quotes the letter back to deny it: whatever it is, it is not a demand for ID.
        quoted = ('Your message also states that we required a government identity document. We do not require government '
                  'identification to submit a privacy request. Alternatively, the request may be submitted through our Data Rights Portal.')
        self.assertNotEqual(replies.classify(quoted), 'wants_id')
        # A demand is still a demand, after a denial or without one.
        for text, kind in {
            'We do not require a passport, but please provide your date of birth and address so we can locate you.': 'wants_details',
            'We do not require a notarized form. To proceed, please send a copy of your government-issued photo ID.': 'wants_id',
            'We do not require a notarized letter - please send a copy of your government-issued photo ID.': 'wants_id',
            'We do not require a notarized letter—please send a copy of your government-issued photo ID.': 'wants_id',
            'We do not ask for much: please send a copy of your government-issued ID.': 'wants_id',
            'We need additional information to locate your record.': 'wants_details',
            'We require a copy of your passport.': 'wants_id',
        }.items():
            self.assertEqual(replies.classify(text), kind, text)

    def test_for_more_information_see_our_policy_is_a_pointer_not_a_demand(self):
        # Brokers' own wording, trimmed, names taken out. Each was read as "wants more details" for a pointer to a
        # policy page, and the broker got an answer and then a final notice about details it never asked for.
        for text, kind in {
            'In order to process your privacy request, please fill out the appropriate form at the link below. We do not accept '
            'privacy requests via email. Please see our Privacy Policy for more information.': 'use_form',
            'Next Steps: 1. Complete the Data Subject Rights Request Form here. Please see the Common Room privacy statement for more information.': 'use_form',
            'Please submit your privacy request through our online Privacy Web Form. For more information about our privacy practices, '
            'please review our privacy policy.': 'use_form',
            'To opt out, please visit our opt-out page. For further information about the data we process and your rights, please view our privacy policy.': 'use_form',
            'This message confirms that we received your email. We check that the address you wrote from matches the address your '
            'request is about. If the addresses do not match or we need more information, we will reply to you.': 'received',
        }.items():
            self.assertEqual(replies.classify(text), kind, text)
        # A demand is still a demand.
        for text in ('We need more information to locate you. Please see our policy for the details we accept.',
                     'For further details on your request we will need your date of birth and postal address.',
                     'If you want us to delete it we need additional information to locate you.'):
            self.assertEqual(replies.classify(text), 'wants_details', text)

    def test_a_pointer_to_a_page_stops_where_a_demand_or_a_receipt_starts(self):
        # A receipt that names a form or a portal is still a receipt, and a demand that also points to a page still asks.
        for text, kind in {
            'We have received your request and will complete the removal from our portal within 45 days.': 'received',
            'Your request is being processed. We aim to complete the review of your request form shortly.': 'received',
            'Please see the attached form for further details and reply with your date of birth and postal address.': 'wants_details',
            'For further information to locate you, please provide your postal address so we can review your request.': 'wants_details',
            'We need to review your request for additional information about your identity: please send your date of birth.': 'wants_details',
            'To process your request, we need your date of birth and address. Please see our privacy policy for more information.': 'wants_details',
            'Thank you for your request. If we need your date of birth, we will ask.': 'received',
        }.items():
            self.assertEqual(replies.classify(text), kind, text)

    def test_a_list_of_team_addresses_sends_the_letter_to_the_privacy_one(self):
        team = ('Thanks for reaching out! This inbox ( hello@{d} ) is not monitored. Please contact the right team below so we can help: '
                'sales@{d} - Plans and pricing. billing@{d} - Invoices. support@{d} - Technical issues. {inbox}@{d} - Privacy questions, '
                'account deletion, and data deletion requests. legal@{d} - Contracts.')
        ref = self.sent_request('california')['ref']
        request = self.state['requests'][ref]
        broker = self.state['brokers'][request['broker']]
        domain = broker['email'].split('@')[1]
        for inbox in ('privacy', 'data-privacy'):
            broker['email'], request['state'] = 'hello@' + domain, 'sent'  # the letter went to the general inbox
            result = replies.read_reply(self.state, ref, team.format(d=domain, inbox=inbox))
            self.assertEqual((result['kind'], broker['email']), ('moved', inbox + '@' + domain), inbox)

    def test_we_got_it_and_it_is_pending_is_not_a_refusal(self):
        # A refusal refuses; "not yet" and "if we cannot" do not.
        for text in (
            'Thank you for contacting us. We have received your request and it is pending processing. If we are unable to verify the request, we will contact you.',
            'Your request has not been declined. It has not been processed yet and is being worked on within the time the law allows.',
            'We received your request. Your data has not been deleted yet; deletion will be completed within 45 days.',
            'We received your request. We are unable to complete your request within 45 days and need an additional 45 days to respond.',
            'Your request is under review and we will write to you when that review ends.',
        ):
            self.assertEqual(replies.classify(text), 'received', text)
        for text in (
            'We cannot process your request.',
            'Your request is denied because we could not verify your identity.',
            'We received your request. After review, it has been declined: this law does not apply to us.',
            'We are unable to honor requests that arrive by email on behalf of someone else.',
        ):
            self.assertEqual(replies.classify(text), 'refused', text)

    def test_a_promise_is_not_a_deletion_and_an_out_of_office_note_is_not_a_refusal(self):
        cases = {
            # Nothing is gone yet: the request stays open and is chased like any other.
            'Your request has been processed and your information will be removed from our systems within 30 days.': 'received',
            'We have processed your request. If present in our database, your record will be suppressed in the next update.': 'received',
            # It is gone, and the rest is about backups.
            'Your request has been processed. Your data has been deleted and will be removed from our backups within 90 days.': 'done',
            # Said plainly, in the past.
            'We deleted your personal information from our systems on 3 December.': 'done',
            'Your record was removed from our database and suppressed from future files.': 'done',
            'Your information has now been removed.': 'done',
            'Your record was not removed.': 'unclear',
            'We will write to you once your record was removed.': 'unclear',
            # The sender is away; that says nothing about the request.
            'Auto-Reply: your message\nThank you for your email. We are unable to process requests sent to this mailbox during the holiday closure.': 'received',
            'Automatic reply: Privacy request\nI am out of the office and cannot process email until Monday.': 'received',
            'We are unable to process requests of this kind.': 'refused',
            # Nothing held, a mailbox that takes no requests, a link with a clock on it, a law for somebody else.
            'Your email address was not found in our system.': 'no_record',
            'Thank you for your privacy request. Your personal information was not found on our platform.': 'no_record',
            'We looked for you and your details were not found on our site.': 'no_record',
            'We searched our records using the details you gave and nothing matched.': 'no_record',
            'This mailbox does not process privacy requests. Requests are accepted only through our request page or by phone.': 'use_form',
            'To finish your request, confirm it within 24 hours using the button below, or it will be cancelled.': 'click_link',
            'These rights apply only to residents of California. Because you live elsewhere, we will not be taking action on your request.': 'refused',
        }
        for text, kind in cases.items():
            self.assertEqual(replies.classify(text), kind, text)
        self.assertIn('expire', replies.MEANING['click_link'])

    def test_what_may_be_needed_or_a_later_email_will_say_is_not_what_happened(self):
        # Issue 97: a condition said in the passive was read as a demand, and what a later email will confirm as done.
        for text, kind in {
            'If additional information is needed, we will contact you.': 'received',
            'You will receive a follow-up confirming the completion of your request, or if additional information is needed to verify your identity, we will reach out to you.': 'received',
            'If more details are required, we will reach out to you.': 'received',
            # ... a demand, said plainly or next to a condition, is still one,
            'Please provide additional information to verify your identity.': 'wants_details',
            'We need additional information. If more details are required, we will ask.': 'wants_details',
            'If more information is required, please send your date of birth and address.': 'wants_details',
            # ... and so is a deletion said now, with or without a confirmation still to come.
            'We can confirm that your record has been opted out.': 'done',
            'Your record has been opted out. We will send you a confirmation email.': 'done',
            'Your data has been deleted, and you will receive an email confirming this.': 'done',
        }.items():
            self.assertEqual(replies.classify(text), kind, text)
        for text in ('After you verify, we will send you an email confirming that the record you selected has been opted out.',
                     'We will send you an email confirming that your record has been opted out.',
                     "You'll receive an email once we confirm that your information has been removed."):
            self.assertNotEqual(replies.classify(text), 'done', text)

    def test_only_a_deletion_said_plainly_closes_a_request(self):
        # Issue 111: a wrong close stops the reminders and the complaint, so a denial, a hedge, a promise or a condition
        # is never read as done or as nothing held.
        for text, kind in {
            'We were unable to verify your identity, so no data was deleted.': 'refused',
            'We cannot confirm that your data has been deleted.': 'unclear',
            'Your data may have been removed already.': 'unclear',
            'Your request has been processed. We will delete your data in our next update.': 'received',
            'If we hold any records, they have been deleted.': 'unclear',
            'If you were in our database, you have been removed.': 'unclear',
            'We have processed your opt-out request. We retain your information for other purposes and have not deleted it.': 'refused',
            'We have no record of receiving your request.': 'unclear',
            'We did not find any records under this email. We cannot confirm whether we hold information under another email.': 'unclear',
            'If no records matching your information are found, there is nothing to delete.': 'unclear',
            # ... while a deletion or an empty search said plainly still closes it, with a condition about something else beside it,
            'We can confirm that your data has been deleted.': 'done',
            'Your data was deleted, if any existed.': 'done',
            'If you have any questions, contact us. Your data has been deleted.': 'done',
            'We could not find any records. If you believe this is wrong, reply to this email.': 'no_record',
            'We have no record of you in our systems.': 'no_record',
            # ... and how to ask next time is not the answer to this request (PR 105).
            'Your personal information has been deleted. For any future request, please use our online privacy request form.': 'done',
            'We have received your request. For future requests, please use our online form.': 'received',
        }.items():
            self.assertEqual(replies.classify(text), kind, text)
        # A rule someone taught reads the same words as the built-in rule for its meaning, so it cannot bring a later
        # email's promise back as a deletion, nor close a request a reply says was not deleted.
        taught = [['done', 'has been deleted'], ['no_record', 'any records under this email']]
        self.assertEqual(replies.classify('Your data has been deleted.', taught), 'done')
        self.assertNotEqual(replies.classify('We will send an email confirming that your data has been deleted.', taught), 'done')
        self.assertEqual(replies.classify('Nothing has been deleted yet, and nothing has been deleted from backups.', taught), 'unclear')
        self.assertEqual(replies.classify('We did not find any records under this email. We cannot confirm whether we hold any under another.', taught), 'unclear')
        # Our own reminder, quoted back by a helpdesk that re-spaced it and curled its quote marks, is still ours: what is
        # left is the broker's words, which say nothing yet.
        request = self.sent_request('california')
        profile, broker = self.state['profile'], self.state['brokers'][request['broker']]
        reminder = templates.reminder_letter(profile, broker, request['law'], request)[1]
        mangled = ' '.join(reminder.split()).replace(',', ' ,').replace("'", '’').replace('.', ' .')
        theirs = 'Thank you, we are still working on it.'
        left = replies.without_our_words(theirs + '\n\n' + mangled, replies.our_letters(self.state, request))
        self.assertNotIn('no record', left)
        self.assertEqual(replies.classify(left), replies.classify(theirs))

    def test_a_sale_opt_out_alone_is_not_a_deletion(self):
        # Issue 136: the letter asks for both, so a reply that confirms only the "do not sell" part closes nothing, and a
        # list of the request types they processed closes it only when the deletion is among them.
        for text, kind in {
            'Your Do Not Sell request has been processed.': 'unclear',
            'These are the request types we have processed: 1. Do not sell my personal information': 'unclear',
            'These are the request types we processed: 1. Do not sell my personal information': 'unclear',
            'You have been opted out of the sale of your personal information.': 'unclear',
            'Your Do Not Sell request has been processed. We will delete your data within 45 days.': 'received',
            'These are the request types we processed: 1. Delete my personal information': 'done',
            'These are the request types we have processed: 1. Do not sell my personal information 2. Delete my personal information': 'done',
            'We have processed your request to delete your data and your do not sell request.': 'done',
            'Your data has been deleted and you have been opted out of the sale of your information.': 'done',
            # a people-search opt-out is the removal of the listing, and stays done
            'Your listing has been opted out.': 'done',
            'We have opted you out.': 'done',
        }.items():
            self.assertEqual(replies.classify(text), kind, text)

    def test_have_not_found_says_nothing_is_held_unless_the_search_goes_on(self):
        # Issue 137: "have not found" is read as "did not find" was, but only when what was looked for follows the verb
        # and the sentence does not say the search continues. Read last, so a receipt, a demand or a hedge still wins.
        for text, kind in {
            'We did not find any records matching your details.': 'no_record',
            'We have not found any records matching your details.': 'no_record',
            'We have not found information in our databases that matches the details you gave.': 'no_record',
            'We have not been able to find any records matching your details.': 'no_record',
            'We were not able to locate any information about you.': 'no_record',
            'Following a search of our systems, we did not identify any personal data relating to you.': 'no_record',
            'We have not found a match yet. We will review the remaining data and contact you.': 'received',
            'We have not found any records. Your request remains open while we check our archive.': 'received',
            'We have not found any records yet and need more time.': 'unclear',
            'We have not found any records so far.': 'unclear',
            'We have not yet found any records.': 'unclear',
            'At this stage we have not found any records, and the search continues.': 'unclear',
            'We have not found your request in our records.': 'unclear',
            'We did not find your request in our records.': 'unclear',
            'We did not find your email in our inbox. Please resend it.': 'unclear',
            'We did not find your request, but we did not find any records about you either.': 'no_record',
            'We have not found any records matching your details. To proceed, please send a copy of your government-issued ID.': 'wants_id',
            'We have not found any records. We cannot confirm whether we hold information under another email.': 'unclear',
            # "did not identify" beside a refusal or a demand is the refusal or the demand (issue 138)
            'Your email did not identify any personal data we could match, so we cannot verify you.': 'refused',
            'Your message did not identify any personal data. Please provide your full name and address.': 'wants_details',
            'We did not identify any problems with your request and will delete your data.': 'received',
        }.items():
            self.assertEqual(replies.classify(text), kind, text)

    def test_an_auto_reply_that_says_it_confirms_nothing_closes_nothing(self):
        # Issue 138: an auto-responder said the request "has been processed" only to say it does not confirm that.
        for text, kind in {
            'Thank you. This automatic acknowledgement does not constitute confirmation that your request has been processed.': 'received',
            'This message does not confirm that processing has been completed.': 'received',
            'This is not a confirmation that your request has been completed.': 'unclear',
            'Your data has been deleted. This email does not constitute legal advice.': 'done',
            'Please click on the following link to continue.': 'click_link',
            'Your data has been deleted. To give feedback, please click on the following link.': 'done',
            'This mailbox is not a designated channel for data subject requests.': 'use_form',
            'We do not accept email as a submission method for privacy requests.': 'use_form',
            'Replies to this automated message are not reviewed.': 'received',
            'We have your message and are handling it.': 'received',
        }.items():
            self.assertEqual(replies.classify(text), kind, text)

    def test_a_reply_it_cannot_read_is_taught_once_and_read_from_then_on(self):
        request = self.sent_request('california')
        odd = 'Your file is now in the purge queue with our vendor.'
        first = replies.read_reply(self.state, request['ref'], odd)
        self.assertEqual(first['kind'], 'unclear')
        self.assertIn('teach', first['meaning'])
        # What it is taught must be a meaning it knows and plain words that say nothing about the person.
        for kind, phrase in [('nonsense', 'purge queue'), ('unclear', 'purge queue'), ('received', 'queue'),
                             ('received', 'ticket 4471 purge queue'), ('received', 'write to sample@example.com please'), ('received', 'see example.com/optout page')]:
            with self.assertRaises(errors.Oops, msg=phrase):
                replies.teach(self.state, kind, phrase)
        # Each refusal says what was wrong, so a phrase that is only too long is not mistaken for one that names someone.
        with self.assertRaisesRegex(errors.Oops, 'that was 14'):
            replies.teach(self.state, 'received', 'please allow sufficient time for our team to verify your identity and process it')
        with self.assertRaisesRegex(errors.Oops, 'numbers, addresses and links'):
            replies.teach(self.state, 'received', 'ticket 4471 purge queue')
        self.assertEqual(replies.teach(self.state, 'received', '  In the PURGE queue ')['share'], ['received: in the purge queue'])
        self.assertEqual(replies.read_reply(self.state, request['ref'], odd)['kind'], 'received')
        # Teaching the same words again changes the rule; it does not pile up.
        replies.teach(self.state, 'done', 'in the purge queue')
        self.assertEqual(replies.share(self.state), ['done: in the purge queue'])
        # What a person teaches is checked before the built-in rules.
        self.assertEqual(replies.classify('We have received your request.', [['refused', 'received your request']]), 'refused')
        self.assertEqual(replies.classify(odd), 'unclear')
        self.assertTrue(all(len(rule) == 2 and rule[0] in replies.MEANING for rule in replies.LEARNED))

    def test_a_bounce_a_moved_address_and_a_broker_that_said_done_long_ago(self):
        request = self.sent_request('california')
        ref, broker = request['ref'], self.state['brokers'][request['broker']]
        domain = broker['email'].split('@')[1]
        # An address somewhere else is never believed, whatever the reply says.
        elsewhere = replies.read_reply(self.state, ref, 'This mailbox is no longer monitored. Please write to privacy@somewhere-else.example instead.')
        self.assertEqual((elsewhere['kind'], request['state'], broker['email'].split('@')[1]), ('moved', 'sent', domain))
        # An address on the broker's own domain is, and the same letter is ready to go there.
        moved = replies.read_reply(self.state, ref, 'Please send your request to dsar@' + domain + ' instead. Thank you.')
        self.assertEqual((moved['kind'], request['state'], broker['email']), ('moved', 'draft', 'dsar@' + domain))
        self.assertIn(ref, [item['ref'] for item in records.unsent(self.state)])
        tracker.mark_sent(self.state, [ref])
        # A bounce is not silence to be chased: the request stops at "their address is dead", or moves to their form.
        bounce = 'Delivery Status Notification (Failure). Address not found. Your message was not delivered. Subject: ' + request['subject']
        self.assertEqual(replies.classify(bounce), 'bounced')
        # Issue 115: a mail server's bounce for a domain that no longer exists, in the words Postfix and Gmail use.
        for words in ('Undelivered Mail Returned to Sender', 'Host or domain name not found. Name service error for name=gone.example type=A: Host not found',
                      'Delivery to the following recipient failed permanently: privacy@gone.example'):
            self.assertEqual(replies.classify(words), 'bounced', words)
        self.assertEqual(replies.read_reply(self.state, '', bounce)['kind'], 'bounced')
        self.assertIn(request['state'], ('bounced', 'form'))
        self.assertEqual(tracker.chase(self.state)['reminders'], [])
        tracker.status(self.state)
        # A broker that said "done" is left alone for AGAIN_DAYS, then asked again with a new letter.
        request['state'] = 'done'
        self.assertNotIn(request['broker'], [r['broker'] for r in tracker.prepare(self.state, 999)])
        request['sent_at'] = clock.now() - (tracker.AGAIN_DAYS + 1) * clock.DAY
        again = [r for r in tracker.prepare(self.state, 999) if r['broker'] == request['broker']]
        self.assertEqual(len(again), 1)
        self.assertNotEqual(again[0]['ref'], ref)
        self.assertEqual(tracker.prepare(self.state, 999), [])
        for text, kind in {'Your information has been deleted. Questions? Write to privacy@example.com instead of replying.': 'done',
                           'This mailbox is not monitored. Please use our web form.': 'use_form',
                           'We have received your request and will respond within 45 days.': 'received'}.items():
            self.assertEqual(replies.classify(text), kind, text)

    def test_an_address_that_only_looks_like_the_brokers_is_never_written_to(self):
        """broker.com_x.elsewhere.example and broker.com + a Cyrillic а + .elsewhere.example start like the broker's domain,
        and are someone else's: a "moved" reply naming one once sent the whole letter there."""
        request = self.sent_request()
        broker = self.state['brokers'][request['broker']]
        address, domain = broker['email'], broker['email'].split('@')[1]
        for fake in ('privacy@' + domain + '_x.collector.example.net', 'privacy@' + domain + 'а.collector.example.net', 'privacy@' + domain + 'а'):
            found = replies.read_reply(self.state, request['ref'], 'This mailbox is no longer monitored. Please send your request to ' + fake + ' instead.')
            self.assertEqual((found['kind'], broker['email'], request['state']), ('moved', address, 'sent'), fake)
        found = replies.read_reply(self.state, request['ref'], 'This mailbox is no longer monitored. Please send your request to DPO@' + domain.upper() + ' instead.')
        self.assertEqual((broker['email'], request['state']), ('dpo@' + domain, 'draft'), 'their own domain is still believed')

    def test_the_brokers_own_number_for_a_request_is_kept_beside_ours(self):
        # Issue 115: brokers stamp their own number on a reply. It is kept on the request, so a follow-up or a complaint
        # can quote it. The first one stays; a later one goes in the log.
        for text, number in {
            'Ticket #48213: we received your request and will respond within 45 days.': '48213',
            'Thank you. Your request ID is DSR-10447.': 'DSR-10447',
            'Your request (12345) has been received and is being reviewed.': '12345',
            '[#REQ-237981] Re: Your privacy request': 'REQ-237981',
            'Case Number: 00123456. We will be in touch.': '00123456',
        }.items():
            self.assertEqual(replies.their_ref(text), number, text)
        # Not theirs: our own reference, a date, a code to verify you, a phone line, a request with no number, and a
        # number that is only in what we wrote.
        for text in ('Re: Deletion request req-1a2b3c4d', 'Reference: 2026-12-09', 'Please enter confirmation code 123456.',
                     'For your case, call 1-800-PRIVACY.', 'Your request has been received.'):
            self.assertEqual(replies.their_ref(text), '', text)
        self.assertEqual(replies.their_ref('Ticket 55555', 'thank you for writing'), '')
        request = self.sent_request('california')
        ref = request['ref']
        first = replies.read_reply(self.state, ref, 'Re: ' + request['subject'] + '\n\nTicket #48213: we received your request.')
        self.assertEqual((first['their_ref'], request['their_ref']), ('48213', '48213'))
        replies.read_reply(self.state, ref, 'Re: ' + request['subject'] + '\n\nCase 99887 was opened for your request.')
        self.assertEqual(request['their_ref'], '48213')
        self.assertTrue(any(line.endswith('Their reference: 99887.') for line in request['log']))
        self.assertIn('their number 48213', replies.about(self.state, ref))

    def test_a_reply_that_lost_its_reference_offers_the_requests_it_may_answer(self):
        # Issue 115: brokers rewrite subject lines, and the reference goes with them. What stays is the broker.
        request = self.sent_request()
        other = tracker.prepare(self.state, 1)[0]
        tracker.mark_sent(self.state, [other['ref']])
        broker = self.state['brokers'][request['broker']]
        signed = 'From: Privacy Team <privacy@' + broker['email'].split('@')[1] + '>\nSubject: Your privacy request\n\nYour information has been deleted.'
        self.assertEqual(replies.maybe_refs(self.state, signed), [request['ref']])
        with self.assertRaises(errors.Oops) as caught:
            replies.read_reply(self.state, '', signed)
        self.assertIn('which request', str(caught.exception))
        self.assertIn('may answer: ' + request['ref'] + '  ' + broker['name'] + '  sent ', str(caught.exception))
        self.assertEqual(request['state'], 'sent', 'nothing is recorded until the person says which')
        # Its name in the letter it quotes counts, as whole words without the legal form; a longer name does not.
        self.assertEqual(replies.maybe_refs(self.state, 'Dear ' + broker['name'].upper() + ' LLC,\n> I am writing about'), [request['ref']])
        self.assertNotIn(request['ref'], replies.maybe_refs(self.state, 'Dear ' + broker['name'] + '9,'))
        # Its own mail domain comes before a name that a footer happens to carry.
        footer = signed + '\n\nFollow us: ' + self.state['brokers'][other['broker']]['name']
        self.assertEqual(replies.maybe_refs(self.state, footer), [request['ref'], other['ref']])
        # Between two names, a request still open comes before one already closed.
        both = 'Re: ' + broker['name'] + ' and ' + self.state['brokers'][other['broker']]['name']
        self.assertEqual(replies.read_reply(self.state, request['ref'], 'Your information has been deleted.')['kind'], 'done')
        self.assertEqual(replies.maybe_refs(self.state, both), [other['ref'], request['ref']])
        # A mail provider's domain says nothing about which company wrote, and a reply naming none offers nothing.
        roster.add_broker(self.state, 'Lister Of People', 'lister@freemail.example')
        lister = tracker.prepare(self.state, 1, 'Lister Of People')[0]
        tracker.mark_sent(self.state, [lister['ref']])
        self.assertEqual(replies.maybe_refs(self.state, 'From: someone@freemail.example'), [lister['ref']], 'its own domain, until many share it')
        with mock.patch.object(inbound, 'SHARED_MAIL', inbound.SHARED_MAIL | {'freemail.example'}):
            self.assertEqual(replies.maybe_refs(self.state, 'From: someone@freemail.example\n\nWe have deleted your data.'), [])
        self.assertEqual(replies.maybe_refs(self.state, 'We have deleted your data.'), [])
        with self.assertRaises(errors.Oops) as caught:
            replies.read_reply(self.state, '', 'We have deleted your data.')
        self.assertIn('Looking the company up by name', str(caught.exception))

    def test_a_reply_finds_its_own_request_and_an_empty_paste_is_refused(self):
        request = self.sent_request()
        other = tracker.prepare(self.state, 1)[0]
        tracker.mark_sent(self.state, [other['ref']])
        text = 'Subject: RE: ' + request['subject'].upper() + '\n\nYour information has been deleted.'
        result = replies.read_reply(self.state, '', text)
        self.assertEqual((result['ref'], result['kind']), (request['ref'], 'done'))
        self.assertEqual(other['state'], 'sent', 'the other request is untouched')
        with self.assertRaises(errors.Oops) as caught:
            replies.read_reply(self.state, '', 'Your information has been deleted.')
        self.assertIn('which request', str(caught.exception))
        with self.assertRaises(errors.Oops):
            replies.read_reply(self.state, other['ref'], '   \n')
        reply = Path(self.folder.name, 'reply.txt')
        reply.write_text('About ' + other['ref'] + ': we found no records matching your details.', encoding='utf-8')
        storage.save(self.state)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['reply', str(reply)]), 0, 'a file alone is enough')
        self.assertEqual(storage.load()['requests'][other['ref']]['state'], 'no_record')
        # Issue 113: a reference given by hand loses to a reply that names only another broker's request: nothing is recorded.
        self.state = storage.load()
        mixed = 'Subject: RE: ' + self.state['requests'][request['ref']]['subject'] + '\n\nWe could not verify you, so your request is denied.'
        with self.assertRaisesRegex(errors.Oops, 'names ' + request['ref'] + r' \(Example Broker 1\), not ' + other['ref']):
            replies.read_reply(self.state, other['ref'], mixed)
        self.assertEqual(self.state['requests'][other['ref']]['state'], 'no_record')
        self.assertEqual(replies.read_reply(self.state, request['ref'], mixed)['kind'], 'refused', 'the reference it names is fine')

    def test_uk_searches_that_still_need_work_stay_open(self):
        for text in ('We do not hold you on our database as a customer. Our marketing team is checking its lists.',
                     'This mailbox does not hold any personal data. Your request has been forwarded.',
                     'We have been unable to find your original request in our records.',
                     'Your request has been actioned and your details will be removed within 28 days.',
                     'Here are the request types we processed: 1. Do not sell or share my personal information. Your deletion request is pending identity verification.'):
            self.assertNotIn(replies.classify(text), ('done', 'no_record'), text)
        self.assertEqual(replies.classify('If you believe we hold other information, please provide your postal address and postcode.'), 'wants_details')
        self.assertNotEqual(replies.classify('This inbox is not checked regularly. We will respond by 5 January.'), 'use_form')

    def test_uk_list_brokers_say_nothing_is_held_in_their_own_words(self):
        # Replies to UK GDPR letters from UK marketing-list brokers, trimmed, names taken out. Each was read as "unclear",
        # as "received", or as a demand for details, and a demand read into a closing reply gets an answer and then a
        # final notice sent to a broker that had already complied.
        for text in (
            'Thank you for the additional details. We can confirm that we do not hold you on our database.',
            'Based on the information you have provided, I can confirm we do not hold your personal data on our database.',
            'Thank you for providing your postcode. Having completed our searches, we can confirm that we do not hold any matching records. '
            'However, we have added your details to our suppression file. Could you please confirm whether you have received anything referencing us?',
            'We have now checked our consumer database using your name and postal address and do not hold any personal data about you.',
            'Thank you for your request. I can see no evidence of PII data processing based on the information supplied.',
            'Following our searches using the information provided, we have been unable to locate any matching personal data to erase.',
            'We have searched our records using the email addresses provided but have been unable to locate any records matching your details. '
            'If you would like us to investigate this matter further, please could you provide some additional information about the communication you received?',
            'I have conducted a reasonable search but I am unable to locate any records relating to the details provided. '
            'If you believe that we hold other information, please can you provide further information such as your address details.',
        ):
            self.assertEqual(replies.classify(text), 'no_record', text)
        # Not finding you is not finding nothing, and a list they have not searched is not an empty one.
        for text in ('We have been unable to identify you from the information provided. Could you please provide your postcode?',
                     'We do not hold consumer email addresses, and a name alone is not enough to identify an individual.',
                     'We have searched our systems but have been unable to identify any matching records. As we mostly deal in postal '
                     'marketing, could you please provide your postcode to enable us to conduct further searches?',
                     'We do not hold any information about you on our business database. Our consumer database is postal only. '
                     'If you would like us to check it, please send us at least the first line of your address and your postcode.'):
            self.assertNotEqual(replies.classify(text), 'no_record', text)

    def test_a_postal_list_asks_for_a_postcode_and_that_is_a_demand_for_details(self):
        # A UK list broker keys its list on the postal address. Until it has one it has searched nothing.
        for text in ('We have searched our systems but have been unable to identify any matching records. As we mostly deal in postal '
                     'marketing, could you please provide your postcode to enable us to conduct further searches?',
                     'Would you mind providing your full postal address and postcode please as we master data at an address level.',
                     'Our database consists of names and addresses. To be able to confirm if we hold your details and to remove them, '
                     'we will require your full name, address and postcode.',
                     'We do not hold any information about you on our business database. Our consumer database is postal only. '
                     'If you would like us to check it, please send us at least the first line of your address and your postcode.',
                     'If you would like us to proceed please provide additional information so we can locate you.'):
            self.assertEqual(replies.classify(text), 'wants_details', text)
        # Thanks for details, an offer to look again and a receipt's standing line ask for nothing.
        for text in ('Thank you for the additional details. We will be in touch.',
                     'Thanks for getting in touch with us. We have given your email a unique reference number. We aim to respond within 7 days. '
                     'If you have not already done so, please provide your full name, date of birth and full address as this may help us to resolve your query faster.',
                     'We have placed your details on our suppression list. If we reasonably need further information to confirm your identity, '
                     'the month runs from when we receive it.'):
            self.assertNotEqual(replies.classify(text), 'wants_details', text)

    def test_actioned_is_done_and_a_receipt_that_names_a_form_for_other_addresses_is_a_receipt(self):
        for text in ('Thank you for contacting us and requesting that we stop processing your personal information for future mailings. '
                     'I can confirm this was actioned on 10/12/2026. Please visit our Privacy Policy for further information about how we process your personal information.',
                     'Thank you for submitting your privacy request! Here are the request types we processed: 1. Please delete my personal information'):
            self.assertEqual(replies.classify(text), 'done', text)
        for text in ('Your request will be actioned within 28 days.', 'Once your request has been actioned, we will write to you.'):
            self.assertNotEqual(replies.classify(text), 'done', text)
        self.assertEqual(replies.classify(
            'We have received your Deletion request. Please note that each request only covers ONE email address. If you have more than one email '
            'address to submit, please submit an individual request per email using our webform. Otherwise, no action is necessary.'), 'received')
        self.assertEqual(replies.classify('Please submit your request using our webform.'), 'use_form')
        self.assertEqual(replies.classify(
            'THIS EMAIL IS AN AUTOMATED RESPONSE. PLEASE BE AWARE THAT THIS EMAIL INBOX IS NOT CHECKED FREQUENTLY. '
            'To submit a data deletion request, please click on the following link.'), 'use_form')

    def test_a_reply_to_a_letter_sent_by_hand_and_never_recorded_is_read(self):
        """Issue 96: the letter went from the send page's Gmail button and nobody told the tool, so the broker's reply was
        refused with "That letter has not been sent yet". A reply that names the request is proof that it went."""
        self.person()
        request = tracker.prepare(self.state, 1)[0]
        result = replies.read_reply(self.state, request['ref'], 'Thank you for contacting us. We have received your request.')
        self.assertEqual(result['kind'], 'received')
        self.assertNotEqual(request['state'], 'draft', 'recorded as gone, so it is chased and never offered again')
        self.assertTrue(request['sent_at'] and request['due_at'], 'the clock runs')
        self.assertNotIn(request['ref'], [item['ref'] for item in records.unsent(self.state)])
        # A letter redrafted to a new address the broker gave went out once already: its next reply is read too.
        moved = self.sent_request()
        broker = self.state['brokers'][moved['broker']]
        domain, sent_at = broker['email'].split('@')[1], moved['sent_at']
        replies.read_reply(self.state, moved['ref'], 'This inbox is no longer monitored. Please send your request to dpo@' + domain + ' instead.')
        self.assertEqual(moved['state'], 'draft')
        self.assertEqual(replies.read_reply(self.state, moved['ref'], 'Your information has been deleted.')['kind'], 'done')
        self.assertEqual(moved['sent_at'], sent_at, 'the day it first went out is kept')

    def test_our_own_letters_quoted_back_are_not_read_as_the_broker_speaking(self):
        for place in laws.PLACES:  # every law's letter; the last one's requests are cleared so the fixture's 30 brokers last for any number of places
            self.state['requests'].clear()
            request = self.sent_request(place)
            profile, broker = self.state['profile'], self.state['brokers'][request['broker']]
            law = request['law']
            ours = {'request': request['body'], 'reminder': templates.reminder_letter(profile, broker, law, request)[1], 'id refusal': templates.ID_WALL}
            ours.update(('answer to ' + kind, templates.answer_letter(profile, broker, law, request, kind)[1]) for kind in templates.ANSWERS)
            if laws.REGULATOR[law][0]:
                ours['final notice'] = templates.final_notice(profile, broker, law, request)[1]
            for name, letter in ours.items():
                quotes = {
                    'marked': 'On Mon, 30 Nov 2026 at 09:00, ' + profile['name'] + ' <' + profile['email'] + '> wrote:\n'
                              + '\n'.join('> ' + line for paragraph in letter.split('\n') for line in textwrap.wrap(paragraph, 60) or ['']),
                    'flattened': 'On Mon, 30 Nov 9:00 AM , ' + profile['name'] + ' <' + profile['email'] + '> wrote: ' + ' '.join(letter.split()),
                }
                for style, quote in quotes.items():
                    for theirs, kind in [('Thank you for your request. We are still working on it.', 'received'),
                                         ('Your information has been deleted from our systems.', 'done'),
                                         ('To proceed, please send a copy of your passport.', 'wants_id')]:
                        reply = theirs + '\n\n' + quote
                        self.assertEqual(replies.classify(replies.without_our_words(reply, replies.our_letters(self.state, request))), kind, place + ', ' + name + ' quoted ' + style + ': ' + theirs)
                    self.assertEqual(replies.classify(replies.without_our_words(quote, replies.our_letters(self.state, request))), 'unclear', 'our letter alone says nothing about the broker')
                    below = quote + '\n\nWe were unable to locate any records matching the information provided.'
                    self.assertEqual(replies.classify(replies.without_our_words(below, replies.our_letters(self.state, request))), 'no_record', 'an answer under the quote is read too')
        # A real ticket closure that quoted the whole letter after "wrote:" was read as a refusal, because the letter
        # asks for "the specific reason any part of this request is declined". The reference in the quote still finds it.
        self.state['requests'].clear()
        request = self.sent_request('us_other')
        closing = ('Dear Requestor, Thank you for submitting a deletion request. We have submitted your information into the '
                   'platform our organization uses to process data deletion requests. Once the deletion request is complete, you '
                   'will receive an automated notification. We are closing this ticket at this time but if you have any additional '
                   'questions or concerns, please do not hesitate to contact us. Kind regards, Privacy Team\n'
                   'On Thu, 26 Nov 3:41 PM , Avery <avery@example.com> wrote: ' + ' '.join(request['body'].split()))
        self.assertEqual(replies.classify(closing), 'refused', 'read whole, the quote is what decides')
        result = replies.read_reply(self.state, '', 'Subject: Re: Request Updated - ' + request['subject'] + '\n\n' + closing)
        self.assertEqual((result['ref'], result['kind'], result['answer']), (request['ref'], 'received', None))
        self.assertEqual(request['state'], 'acknowledged')

    def test_a_link_to_click_is_explained_and_never_followed_or_answered(self):
        request = self.sent_request()
        result = replies.read_reply(self.state, request['ref'], 'Please click the link below to verify your email address.')
        self.assertEqual(result['kind'], 'click_link')
        self.assertIsNone(result['answer'])
        self.assertIn('never clicks links', result['meaning'])
        self.assertEqual(self.state['requests'][request['ref']]['state'], 'sent', 'the request stays open')

    def test_no_record_with_optional_link_beats_click_link(self):
        text = (
            'No records matching your request exist in our database. '
            'If you wish to provide a work email, respond to this email or use the link below.'
        )
        self.assertEqual(replies.classify(text), 'no_record')

    def test_use_form_after_final_notice_does_not_reopen_form_queue(self):
        request = self.sent_request('california')
        ref = request['ref']
        self.state['brokers'][request['broker']]['rights_url'] = 'https://broker.example/privacy-request'
        request['answers'].append('final_notice')
        request['state'] = 'refused'
        res = replies.read_reply(self.state, ref, 'Please submit your request through our privacy portal.')
        self.assertEqual(res['kind'], 'use_form')
        self.assertEqual(request['state'], 'refused')

    def test_a_second_use_our_form_reply_after_the_form_went_in_changes_nothing(self):
        request = self.sent_request('california')
        ref = request['ref']
        self.state['brokers'][request['broker']]['rights_url'] = 'https://broker.example/privacy-request'
        portal = 'Please submit your request through our privacy portal.'
        self.assertEqual(replies.read_reply(self.state, ref, portal)['kind'], 'use_form')
        self.assertEqual(request['state'], 'form')
        tracker.mark_sent(self.state, [ref])
        self.assertEqual(request['state'], 'sent')
        due = request['due_at']
        again = replies.read_reply(self.state, ref, portal)
        self.assertEqual(again['kind'], 'use_form')
        self.assertIn('already submitted', again['meaning'])
        self.assertEqual((request['state'], request['due_at']), ('sent', due), 'it stays off the forms page and the clock keeps running')

    def test_moved_reply_preserves_alias_domain_and_clears_via_form_and_form_only_answer_skips_mail_queue(self):
        person.set_profile(self.state, 'Avery Exampleton', 'avery@example.com', 'Sampleville', 'CA', 'USA', 'california', alias_domain='optout.example.net')
        self.state['brokers']['b-1'] = {'name': 'Form Then Move LLC', 'email': 'old@move.example.com', 'website': 'https://move.example.com'}
        request = tracker.prepare(self.state, 1)[0]
        tracker.mark_sent(self.state, [request['ref']])
        replies.read_reply(self.state, request['ref'], 'Please submit your request through our privacy portal.')
        self.assertEqual(request['state'], 'form')
        self.assertEqual(request['via'], 'form')
        moved = replies.read_reply(self.state, request['ref'], 'This inbox is no longer monitored. Please send your request to dpo@move.example.com instead.')
        self.assertEqual(moved['kind'], 'moved')
        self.assertNotIn('via', request)
        self.assertEqual(request['state'], 'draft')
        self.assertIn('1798.105', request['body'])
        expected_from = 'From: form-then-move@optout.example.net'
        self.assertIn(expected_from, Path(request['draft']).read_text(encoding='utf-8'))
        self.assertIn(request['ref'], [i['ref'] for i in records.unsent(self.state)])

        # Form-only broker with empty email: answering a refusal does not queue an empty-To email.
        self.state['brokers']['form-only'] = {'name': 'Form Only Broker', 'email': '', 'website': 'https://formonly.example.com'}
        sheet = tracker.prepare_forms(self.state, 1, 'form only')[0]
        tracker.mark_sent(self.state, [sheet['ref']])
        refused = replies.read_reply(self.state, sheet['ref'], 'Please send a copy of your passport.')
        self.assertEqual(refused['kind'], 'wants_id')
        self.assertEqual(refused['answer']['to'], '')
        self.assertEqual(refused['answer']['draft'], '')
        self.assertEqual(self.state.get('mail', []), [])
        self.assertNotIn(sheet['ref'], [i['ref'] for i in records.unsent(self.state)])
        # Second refusal sets notice_due so chase waits 7 days before complaining.
        second = replies.read_reply(self.state, sheet['ref'], 'We still require your photo ID.')
        self.assertEqual(second['answer']['kind'], 'final_notice')
        self.assertEqual(second['answer']['to'], '')
        self.assertEqual(second['answer']['draft'], '')
        self.assertEqual(self.state.get('mail', []), [])
        self.assertIn('notice_due', sheet)
        self.assertEqual(tracker.chase(self.state)['complaints'], [], 'final notice still has its 7 days')
        sheet['notice_due'] = clock.now() - 1
        self.assertEqual([c['ref'] for c in tracker.chase(self.state)['complaints']], [sheet['ref']])

    def test_received_reply_clears_unsent_final_notice(self):
        request = self.sent_request('california')
        replies.read_reply(self.state, request['ref'], 'Please provide additional information.')
        records.clear_mail(self.state, lambda item: item['ref'] == request['ref'], sent=True)
        second = replies.read_reply(self.state, request['ref'], 'We still need additional information.')
        self.assertEqual(second['answer']['kind'], 'final_notice')
        self.assertEqual([m['label'] for m in self.state['mail']], ['final-notice'])

        ack = replies.read_reply(self.state, request['ref'], 'Thank you for contacting us. We have received your request.')
        self.assertEqual(ack['kind'], 'received')
        self.assertEqual(self.state['mail'], [])
        self.assertNotIn('final_notice', request['answers'])

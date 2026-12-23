"""Reading what a broker wrote back: what the excuse means, and what to answer."""

import json
import re

from . import addresses, attention, clock, errors, formcheck, inbound, laws, outbound, person, records, registry, storage, templates, tracker


# What a broker's reply usually means. Checked in this order; the first match wins.
REPLY_RULES = [
    ('bounced', r'\b(?:undeliverable|delivery (?:status notification|has failed|failed|incomplete)|could ?n[o\']t be delivered|undelivered mail returned|failed permanently|host or domain name not found|address (?:not found|couldn\'?t be found)|mailbox (?:unavailable|not found|is full)|user unknown|no such (?:user|recipient|address)|recipient address rejected|mailer-daemon)\b'),
    ('done', r'\b(?:has|have) (?:now |since |already )?been (?:deleted|removed|erased|suppressed|opted out|processed|completed)\b|\b(?:we have|we\'ve) (?:now |since |already )?(?:deleted|removed|erased|suppressed|completed|processed|opted you out)\b|\bwe (?:deleted|removed|erased|suppressed)\b|\b(?:was|were) (?:deleted|removed|erased|suppressed)\b|\bsuccessfully (?:deleted|removed|opted|processed)\b|\brequest (?:is|has been) complete'),
    ('use_form', r'\bto submit (?:a |your )?(?:data )?(?:deletion|privacy|removal) request,? (?:please )?click (?:on )?the following link\b'),
    ('wants_id', r'\b(?:government[- ]issued|photo id|driver\'?s licen[cs]e|passport|identity document|proof of identity|copy of (?:your )?id|notari[sz]ed|power of attorney)\b'),
    ('wants_details', r'\b(?:(?:would you mind|could you|please|kindly)(?: please)? (?:provid(?:e|ing)(?: us with)?|send(?:ing)?(?: us)?|confirm(?:ing)?) (?:the |your )?|we (?:will )?(?:need|require) your )[^.!?;]{0,70}\b(?:post ?code|postal address)\b'),
    ('wants_details', r'\b(?:additional|more|further) (?:information|details|identifiers)\b|\b(?:insufficient|not (?:have )?(?:sufficient|enough)|(?:do|does) not have (?:sufficient|enough)) information\b|\bplease (?:provide|reply with|send)\b[^.!?]{0,80}\b(?:date of birth|address|phone|full name)\b'
                      r'|\bwe(?: will|[\'’]ll)? (?:need|require) (?:your|the|you to provide)\b[^.!?]{0,40}?\b(?:date of birth|address|phone|full name)\b'),
    # A scoped search or one still in progress cannot settle the whole request.
    ('no_record', r'\b(?:we )?do not hold (?:you|your personal data) on our database(?= *(?:[.!?;]|$))'
                  r'|\b(?:do|does) not (?:have|hold) any (?:matching (?:records?|data|information)|personal (?:records?|data|information) (?:about|on|for|relating to) you)(?= *(?:[.!?;]|$))'
                  r'|\b(?:am|was|been) unable to (?:locate|find) any (?:matching )?(?:personal )?(?:records?|data|information)\b(?: to erase| (?:matching|relating to) (?:your details|the details provided))?(?= *(?:[.!?;]|$))'
                  r'|\bno evidence of (?:pii|personal data) (?:data )?processing based on the information supplied\b'),
    ('done', r'\b(?:this|your request) (?:was|has been) actioned(?: on \d[\d/.-]*)?(?= *(?:[.!?;]|$))'),
    # Nothing held is about you, not about your request: "no record of the consumer request you sent", "no information
    # about your request yet" and "did not identify any records yet" leave the request open.
    # The search is theirs: "your email did not identify any personal data we could match" is a refusal.
    ('no_record', r'\b(?:found no|did not (?:locate|find)|(?:were|are) unable to (?:locate|find)|could not (?:find|locate)|no records? (?:matching|found|were found|was found))\b[^.!?]{0,120}\b(?:records?|information|data|match)|\b(?:have|has|hold|holds) no (?:personal )?(?:records?|data|information)\b|\b(?:provided|returned|produced) no (?:results|matches)\b|\bnot (?:found|located) (?:in|on|within) our (?:systems?|records|databases?|files|platforms?|(?:web)?sites?|services?)\b|\bnothing (?:matched|was found)\b|\b(?:(?:do|does) not|don[\'’]?t|doesn[\'’]?t) (?:have|hold) (?:any )?(?:of your )?(?:records?|data|(?:personal )?information)\b[^.!?]{0,60}\b(?:about|on|for|matching|associated)\b(?!\s+(?:your|the|this|that) (?:request|enquiry|inquiry|ticket)\b)(?![^.!?]*\byet\b)'
                  r'|\b(?:do|does) not (?:have|hold) (?:a|any) record of (?:the |this )?(?:consumer|individual|person|data subject)\b(?![\'’]|\s+requests?\b)'
                  r'|\b(?:we|i|our [\w-]+) did not identify any (?:personal )?(?:data|information|records?)\b(?!\s+yet\b)'
                  r'|\b(?:do|does|did) not contain (?:any )?(?:personal )?(?:data|information|records?) (?:attached to|matching|associated with|linked to|connected to)\b'
                  # Only your address, name or data "does not exist": a reference number or a mailbox that does not exist says nothing
                  # about what they hold. "We don't see any account" is left out: a listing needs no account, and "no account, so we
                  # cannot verify you" is a refusal. "If you don't see any records about you" asks you to look; it says nothing is held.
                  r'|\b(?:e-?mail(?: address)?|address|name|data|information|details|records?|profile)\b[^.!?]{0,60}?\b(?:does|do) not exist in our (?:systems?|records|databases?|files)\b'
                  r'|(?<!\bif you )(?<!\bif we )\b(?:do not|don[\'’]?t|did not|didn[\'’]?t) (?:see|find|locate) any (?:records?|data|information|profiles?)\b'),
    ('click_link', r'\b(?:click|follow|open|use) (?:on )?(?:the|this) (?:following )?(?:link|button)\b|\bverification (?:link|code)\b|\b(?:verify|confirm) your e-?mail\b|\b(?:verify|confirm)\b[^.!?]{0,60}\b(?:link|button)\b'),
    ('moved', r'\b(?:instead|no longer (?:monitored|used|in use|active)|not monitored|new (?:e-?mail )?address|(?:send|direct|forward|submit|resubmit) (?:your|this|the|all|any|such)\b[^.!?]{0,60}\bto)\b[^!?]{0,260}?[\w.+-]+@[\w-]+\.\w'),
    # "Complete the Data Subject Rights Request Form here" opens a sentence or a step and tells you to; "we will complete the
    # removal from our portal" is a receipt, so words between "complete the" and "form" count only at the start.
    ('use_form', r'\b(?:web ?form|online form|our form|privacy (?:portal|center|request page)|opt[- ]?out (?:form|page|portal)|submit (?:your|the|a) request (?:through|via|using|at|on)|complete (?:the|our) (?:form|portal)|(?:^|(?<=[.!?:;)] ))complete (?:the|our) (?:[\w-]+ ){1,5}?(?:form|portal)|(?:do|does) not (?:accept|process)[^.!?]{0,60}(?:by|via|through|over) e-?mail|(?:sent|submitted|received) (?:by|via|through) e-?mail (?:are|is) not (?:processed|accepted)|not intended for privacy[- ]related requests|not monitored)\b|\b(?:this|the|our) (?:e-?mail address|address|inbox|mailbox)\b[^.!?]{0,40}\b(?:does not|cannot|will not) (?:accept|process|take)\b|\b(?:please|you (?:must|need to|will need to|have to))\b[^.!?]{0,80}\b(?:use|complete|submit|fill (?:in|out))\b[^.!?]{0,60}\b(?<!contact )(?:form|portal|privacy (?:choices|cent(?:er|re)))\b|\b(?:to|can|may) (?:opt[- ]?out|submit (?:a|your) request|exercise your (?:privacy )?rights)\b[^.!?]{0,80}\b(?:visit|go to|use|using)\b|\bplease visit\b[^.!?]{0,80}\b(?:opt[- ]?out|privacy|request)'),
    ('refused', r'\b(?:unable to (?:process|verify|honou?r|complete|fulfil)|cannot (?:process|verify|honou?r|complete|fulfil)|can\'?t (?:process|verify)|(?:is|has been|are) (?:denied|declined|rejected)|we (?:deny|decline)|not (?:subject to|covered by|applicable)|does not apply|exempt|(?:only|solely) (?:to|for) residents|will not be (?:taking action|acting) on)\b|\b(?:have|has) not (?:been )?(?:deleted|removed|erased|processed)\b|\bcannot be (?:deleted|removed|erased|processed|completed|honou?red)\b'),
    ('received', r'\b(?:received|receipt of|acknowledge|thank you for (?:contacting|your)|ticket|case (?:number|id)|(?:will|\'ll) (?:respond|review|process|get back|delete|remove|erase)|will be (?:deleted|removed|erased|suppressed|processed|completed)|(?:aim|try|strive) to (?:respond|reply|get back)|request has been (?:successfully )?(?:submitted|logged|created))\b'
                 r'|\b(?:not (?:been )?(?:completed|processed|finished) yet|(?:stays?|remains?) open|on file|in progress|pending|under review|being (?:processed|reviewed)|will (?:email|contact|notify|update|reach out to) you|will be in touch)\b'),
    # Checked last, so each reads only a reply nothing above could: a receipt, a demand or a refusal beside it still wins.
    # Issue 136: a list of the request types they processed that names the deletion. A list naming only "do not sell" is
    # set aside for "done" (SALE_ONLY), so it does not reach this.
    ('done', r'\brequest types? (?:that )?(?:we|you) (?:have )?(?:processed|completed|fulfilled)\b[^!?;]{0,200}?\b(?:delete|deletion|erase|erasure)\b'),
    # Issue 137: "we have not found any records" and "we were not able to locate any information" say nothing is held, as
    # "we did not find" does; so does "we did not identify any personal data" (issue 138), read here and not as a taught
    # phrase, which is checked first and would close a reply that refuses or asks for details beside it. What was looked for must follow the verb ("we have not found your request" is about the
    # letter), and a sentence that says the search goes on ("yet", "so far", "the search continues") closes nothing. The
    # look ahead stops after 200 characters, so a long reply with no full stops costs no more than it did.
    ('no_record', r'\b(?:(?:have|has) not (?:found|located|identified|been able to (?:find|locate|identify))|(?:were|was|are|is) not able to (?:find|locate|identify)|(?:did|could) not identify)'
                  r' (?:any |a |your )?(?:personal |matching )?(?:records?|information|data|details|match(?:es)?|profiles?|listings?|entries)\b'
                  r'(?![^.!?;]{0,200}\b(?:yet|so far|still|continu\w*|ongoing|further|more time|remain\w*|at this (?:stage|time|point))\b)'),
]

MEANING = {
    'done': 'They say it is done. A broker saying so is a claim, not proof, but it is the answer you wanted.',
    'no_record': 'They say they hold nothing on you. Fine. One down.',
    'click_link': 'They want you to click a link to confirm. This tool never clicks links for you. Look at where the link goes: if it is on the broker\'s own website, click it yourself. If it goes anywhere else, ignore it. Decide soon: these links expire, some within the hour, and a request nobody confirms is usually cancelled.',
    'wants_id': 'They want your ID. A company that sells personal data wants more personal data. No.',
    'use_form': 'They want you to use their web form. You already asked in writing; they just prefer a form with a CAPTCHA.',
    'wants_details': 'They want more details about you before they will delete the details they have about you.',
    'refused': 'They refused. Answer once; if they refuse again, send the final notice.',
    'received': 'An automatic "we got it". Means nothing yet. The clock keeps running.',
    'bounced': 'Your letter bounced: that address is dead and nothing reached them. Look on their own website for a privacy address or a form.',
    'moved': 'They want the request sent to a different address. I only believe an address on the broker\'s own domain; check any other one on their website before you use it.',
    'unclear': 'I cannot tell what this means. Read it yourself; if they ask for a link click or an ID, do not.',
}


# Words that mention something without saying it happened or is wanted. Each runs to the next comma or the end of the
# sentence, and is removed before the rules named for it are checked.
# "You do not need to fill in the opt-out form" is not a demand to use the form (checked for every rule).
NOT_NEEDED = r'\b(?:(?:do|does|did) not|don\'?t|doesn\'?t|no) need to\b[^.!?;]*'
# "We have not asked for any additional information" and "we do not require government identification" deny a demand;
# read as the demand, they got an answer about an ID or details nobody asked for. Set aside to the next comma or "but",
# so "we do not require ID, but please send your date of birth" is still a demand for details.
NOT_ASKED = (r'\b(?:(?:do|does|did|have|has|had) not|don[\'’]?t|doesn[\'’]?t|didn[\'’]?t|haven[\'’]?t|hasn[\'’]?t|never)'
             r' (?:ask(?:ed)?|request(?:ed)?|require[ds]?|need(?:ed)?|demand(?:ed)?)\b(?:(?!\bbut\b| - |[–—])[^.!?;,:])*'
             # "Your message states that we required an identity document" quotes our letter back to deny it
             r'|\b(?:states?|claims?|says|said|suggests?) that (?:we|[\w.\'’ -]{1,40}) (?:required|asked|demanded|requested)\b(?:(?! - |[–—])[^.!?;,:])*')
# A colon or a dash ends the denial as a comma does: "we do not require a notarized letter - please send a copy of your ID"
# still asks for the ID.
# "We will write once all actions have been completed" is not done; "after review, it has been deleted" still is.
NOT_YET = r'\b(?:once|when|after|until|as soon as|if)\b[^,.!?;]*'
# "We will be in touch if we need any additional information" is not a request for more details,
# and nor is "if you require further details ... please visit our privacy policy": that offers details and points to a page.
# "If you have any additional information to add, feel free to reply" invites more; it does not demand it.
# "If additional information is needed, we will contact you" says it in the passive (issue 97).
IF_WE_NEED = r'\bif (?:[^,.!?;]{0,60}?\bor )?(?:we|they|our team) (?:reasonably )?(?:need|require)s?\b[^,.!?;]*|\bif (?:any )?(?:additional|more|further|other) (?:information|details|identifiers) (?:is|are) (?:needed|required|necessary)\b[^,.!?;]*|\bif you have (?:any )?(?:additional|more|further|other) (?:information|details|context)\b[^.!?;]{0,300}?\b(?:feel free|you (?:may|can)|(?:are|be) welcome)\b[^.!?;]*|\b(?:if you (?:need|require|want)|for) (?:any )?(?:additional|more|further) (?:information|details)\b[^.!?;]{0,300}?\b(?:see|visit|refer|consult|click|go to|please (?:review|view|read))\b'
# ("Please review our policy" points to a page; "please provide your address so we can review your request" does not.)
# ... and the same pointer the other way round: "please see our privacy policy for more information". Only where it ends
# the sentence: "please see the attached form for further details and reply with your date of birth" still asks.
IF_WE_NEED += (r'|\b(?:see|visit|refer to|consult|review|view|read) (?:our|the)\b[^.!?;]{0,80}?\bfor (?:any )?(?:additional|more|further) '
               r'(?:information|details)\b(?: (?:about|on|regarding|concerning)\b[^,.!?;:]*)?(?= *(?:[.!?;]|$))')
# "We have processed your request and were unable to find any data" is not a deletion: nothing was held.
NOTHING_FOUND = r'\b(?:processed|completed?)\b(?:(?!delet|remov|eras|suppress)[^!?]){0,80}?\b(?:(?:unable to|did not|could not|cannot) (?:find|locate)|found no)\b'
# "It has not been processed yet" and "we need an additional 45 days" are not refusals: a sentence that says the
# request is still open is set aside, and so is "if we are unable to verify it, we will write".
STILL_OPEN_WORDS = r'\b(?:yet|pending|in progress|under review|being (?:processed|reviewed)|additional (?:time|\d+ (?:calendar |business )?days))\b'
STILL_OPEN = r'[^.!?;]*' + STILL_OPEN_WORDS + r'[^.!?;]*'
# "Your request has been processed and your record will be removed within 30 days" is a promise, not a deletion:
# nothing is gone yet, so the request stays open and is chased like any other.
PROMISED = r'\b(?:processed|completed?|actioned)\b(?:(?!delet|remov|eras|suppress)[^!?]){0,120}?\b(?:if (?:present|found|it exists)|will be (?:deleted|removed|erased|suppressed)|(?:will|[\'’]ll|shall) (?:delete|remove|erase|suppress)|within \d+ (?:business |calendar |working )?days)\b'
# Issue 111: a deletion they cannot vouch for, that only may have happened, or that depends on whether they held anything
# says nothing happened. "We cannot confirm that your data has been deleted", "it may have been removed" and "if we hold
# any records, they have been deleted" are set aside to the end of their sentence; "we can confirm it has been deleted" stays.
NOT_SAID = (r'\b(?:cannot|can ?not|can[\'’]?t|could ?n[o\'’]?t|unable to|not able to)\b (?:confirm|verify|guarantee|say|tell|state|determine)\b[^.!?;]*'
            r'|\b(?:may|might|could|should) (?:already |now )?have been\b[^.!?;]*'
            r'|\bif (?:any|there (?:is|are|was|were)|you (?:were|are|appear\w*) (?:in|on|listed)|(?:we|they|it|our (?:company|systems?|records|databases?)) (?:holds?|held|have|has|had|maintain\w*|stores?|stored|possess\w*|keeps?|kept|retain\w*|finds?|found|locate[sd]?))\b[^.!?;]*'
            # An auto-responder that "does not constitute confirmation that your request has been processed" says it has
            # not been (issue 138).
            r'|\b(?:does|do|did|is|are) not (?:constitute|represent|amount to|serve as|mean|indicate|imply|confirm)\b[^.!?;]*'
            r'|\b(?:is|are) not (?:a|an|your) (?:confirmation|notice|notification)\b[^.!?;]*')
# Issue 136: the letter asks for deletion and for an end to the sale of your data. "Your Do Not Sell request has been
# processed" confirms only the second, so a sentence that names a sale opt-out and no deletion is set aside for "done".
# A list of processed request types is one sentence: "1." numbers an item and ends nothing.
SALE_ONLY = r'\b(?:do[- ]not[- ](?:sell|share)|opt(?:ed)?[- ]?out of (?:the )?(?:sale|sharing))\b'
DELETION_WORDS = r'\b(?:delet|eras|remov)'
LIST_SENTENCE = r'(?<!\d)[.!?;]'
# "No data was deleted", "it has not been removed": said anywhere in the reply, the deletion did not happen, whatever else it
# says was "processed". Checked over the whole reply, unlike what is set aside, which takes words out of one sentence.
DENIED = (r'\b(?:have|has|had|was|were|is|are) not (?:yet )?(?:been )?(?:deleted|removed|erased|suppressed)\b'
          r'|\b(?:no|none of (?:your|the|our)) (?:personal )?(?:data|information|records?|details)\b[^.!?;]{0,30}?\b(?:was|were|has been|have been|is being|will be) (?:deleted|removed|erased|suppressed)\b'
          r'|\bnothing (?:was|has been|will be) (?:deleted|removed|erased|suppressed)\b')
# "We cannot confirm whether we hold information under another email": a search they say may have missed you closes nothing.
HEDGED = r'\b(?:cannot|can ?not|can[\'’]?t|could ?n[o\'’]?t|unable to|not able to)\b (?:confirm|say|tell|determine|rule out|guarantee)\b (?:whether|if)\b'
# "We have no record of receiving your request" is about the letter, not the person; "if no records are found, there is
# nothing to delete" says what would happen. Neither says they hold nothing on you.
NO_RECORD_OF_US = r'\bno (?:records?|trace) of (?:(?:your|the|a|an|any|this|our) )?(?:receiv|request|e-?mail|letter|message|correspondence|previous|prior|earlier)\w*\b[^.!?;]*|\bif\b[^,.!?;]*'
# "We did not find your request in our records" is about the letter too (issue 137).
NO_RECORD_OF_US += r'|\b(?:did|do|have|has|could) not (?:find|found|locate|located) (?:your|the|this|that|our|a|an|any) (?:request|e-?mail|letter|message|correspondence|ticket|submission)\w*\b[^.!?;,]*'
# "Your data has been deleted. For any future request, please use our online form" says how to ask next time; the
# deletion is the answer (PR 105).
NEXT_TIME = r'\b(?:for|in|with) (?:any |all )?(?:future|further|other|new|subsequent|additional) (?:requests?|enquir\w*|inquir\w*|questions?|privacy matters)\b[^.!?;]*'
# "We will send you an email confirming that your record has been opted out" tells what a later email will say (issue 97).
# Set aside from the promise to the end of its sentence; "we can confirm it has been deleted" and "it has been deleted,
# and you will receive a confirmation" still say it happened.
WILL_TELL = r'\b(?:will|[\'’]ll|shall) (?:send|e-?mail|notify|write|confirm|let you know|receive)\b[^.!?;]*'
# An out-of-office note says "unable to respond" or "cannot process email" about the sender's week, not about the request.
AUTOMATIC = r'(?:(?:re|fwd?|aw|tr) ?: ?)*(?:auto(?:matic)?[- ]?(?:reply|response)|out of (?:the )?office) ?:'
# Separate thanks and optional offers from a new request for a postal identifier.
IF_WE_NEED += (r'|\bthank(?:s| you) for (?:[\w-]+ ){0,4}?(?:additional|more|further) (?:information|details)\b'
               r'|\bif you (?:would like us to investigate (?:this matter )?further|believe (?:that )?we hold other information),? please (?:could|can) you provide (?:some )?(?:additional|further) information\b'
               r'|\bif you have not already done so, please provide [^.!?;]{1,90} as this may help us\b')
NEXT_TIME += r'|\bif you have (?:more than one|another|additional) e-?mail address\b[^.!?;]{0,200}?\b(?:web ?form|online form)\b'
SET_ASIDE = {'done': NOT_SAID + '|' + NOT_YET + '|' + NOTHING_FOUND + '|' + PROMISED + '|' + WILL_TELL, 'wants_details': IF_WE_NEED, 'refused': NOT_YET + '|' + STILL_OPEN,
             'no_record': NO_RECORD_OF_US, 'use_form': NEXT_TIME}
# What rules a reading out wherever it is said in the reply. Both close a request, and a wrong close costs far more than a
# reply left for you to read, so either one gives way to a denial or a hedge anywhere in it.
NOT_IF = {'done': DENIED + '|' + HEDGED, 'no_record': HEDGED}
# "Please reply within 15 days. If you do not, we will be unable to complete the request" warns of a refusal that has not
# happened. NOT_YET stops at the comma, so the warning after it is set aside too, to the end of its sentence.
# Only a missing answer from you or to them: "if you do not reside in California, we cannot" is a refusal and stays.
# "Without your reply" warns only where it opens the sentence: "it was closed without a response and cannot be completed"
# says it has already happened, and that is a refusal.
IF_NO_ANSWER = (r'\bif (?:you|we) (?:do not|don\'?t|does not|doesn\'?t|did not|didn\'?t)(?:,| (?:reply|respond|verify|confirm|answer|complete|provide|hear|receive)\w*\b)'
                r'|\bif we (?:receive|hear) no\b|(?:^|(?<=[.!?;:])) *without (?:a|your) (?:reply|response)\b')
IF_NO_ANSWER = '(?:' + IF_NO_ANSWER + r')[^.!?;]{0,200}'
# The local part of a mailbox meant for privacy requests, when a reply lists one per team.
PRIVACY_INBOX = r'(?:privacy|dpo|gdpr|ccpa|dsar|dsr|data[._-]?(?:protection|privacy|requests?)|opt-?out|removals?)[\w.+-]*@'


def set_aside(kind, flat):
    """The reply without the words set aside for a rule. For "refused" it gives exactly what
    re.sub(SET_ASIDE['refused'], ' ', flat) gives, in time that grows with the length of the reply and not with its
    square: that pattern looks ahead to the end of the sentence from every letter, so a long reply with no full stops
    (a table, a footer, a pasted log) held up everything behind it. Here each sentence is asked once where its last
    still-open word is; before that word the pattern always matches where it stands, and after it only a "once ..."
    clause can. A warning about a missing answer (IF_NO_ANSWER) is taken out first; it starts at a fixed phrase and
    stops within its sentence, so it adds no square time."""
    if kind == 'done':  # a sentence about a sale opt-out alone says nothing was deleted (issue 136)
        flat = ''.join(piece for piece in re.split('(' + LIST_SENTENCE + ')', flat)
                       if not (re.search(SALE_ONLY, piece) and not re.search(DELETION_WORDS, piece)))
    if kind != 'refused':
        return re.sub(SET_ASIDE[kind], ' ', flat)
    flat = re.sub(IF_NO_ANSWER, ' ', flat)
    either, not_yet, out = re.compile(SET_ASIDE['refused']), re.compile(NOT_YET), []
    for piece in re.split(r'([.!?;])', flat):
        last, at = max((found.start() for found in re.finditer(STILL_OPEN_WORDS, piece)), default=-1), 0
        while True:
            found = (either if at <= last else not_yet).search(piece, at)
            if not found:
                break
            out += [piece[at:found.start()], ' ']
            at = found.end()
        out.append(piece[at:])
    return ''.join(out)


# The tool rewrites its own rules. A reply it cannot read costs you one line: a few words from it and what they meant.
# From then on it reads that reply by itself. learned.json holds the rules people sent in, so everyone's copy gets smarter.
# Replies that still want something from the person, or say the letter did not arrive: a taught rule never closes one.
HOLDS_OPEN = ('bounced', 'click_link', 'wants_id', 'wants_details', 'moved', 'use_form', 'refused')
# Words found in nearly every reply, receipts and refusals alike. A rule that closes a request needs at least one other word.
EVERYDAY_WORDS = set('''a an the and or but of to in on at for from by with as is are was were be been being has have had do does did will would can could
    shall should may might must this that these those it its we us our ours you your yours i me my they them their he she his her
    not no yes please thank thanks kindly regards dear hello hi team support privacy customer service department
    request requests requested email e-mail mail message letter inquiry enquiry ticket case reference response reply
    data information personal details record records account file your's received receive receipt contact contacted contacting
    about regarding concerning further additional any all some more other time now today soon here there so if when which
    who what process processed processing review reviewed handle handled'''.split())
LEARNED = json.loads((storage.DATA / 'learned.json').read_text(encoding='utf-8')) if (storage.DATA / 'learned.json').exists() else []


def teach(state, kind, phrase):
    phrase = ' '.join(str(phrase).lower().split())
    if kind not in MEANING or kind == 'unclear':
        raise errors.Oops('What it meant must be one of: ' + ', '.join(k for k in MEANING if k != 'unclear') + '.')
    if not 2 <= len(phrase.split()) <= 12:
        raise errors.Oops('Give 2 to 12 words from the reply; that was ' + str(len(phrase.split())) + '. A short piece that carries the meaning is enough.')
    if re.search(r'[\d@/]', phrase):
        raise errors.Oops('Leave out numbers, addresses and links: a rule is meant to be shared, so it carries nothing about anyone.')
    if kind in SETTLED and set(re.findall(r"[\w'’]+", phrase)) <= EVERYDAY_WORDS:
        # "your request" taught as done would close every request whose next reply says "we received your request".
        raise errors.Oops('"' + phrase + '" is in almost every reply, so as a rule that closes a request it would close requests that are still open. '
                          'Give the words that say it is ' + ('deleted' if kind == 'done' else 'not held') + ', such as "in the purge queue".')
    state['learned'] = [rule for rule in state.get('learned', []) if rule[1] != phrase] + [[kind, phrase]]
    return {'rules_you_taught': len(state['learned']), 'share': share(state)}


def share(state):  # what you taught it, with nothing about you in it; post it as an issue and every copy learns it
    return [kind + ': ' + phrase for kind, phrase in state.get('learned', [])]


# What is read of one reply from a mailbox or a paste. A broker's answer is a page or two; a rule that looks ahead through
# a sentence costs more the longer the reply, so one made very long on purpose could hold a run, and every run behind it.
READ_LIMIT = 100000


def classify(text, learned=()):
    flat = re.sub(NOT_ASKED, ' ', re.sub(NOT_NEEDED, ' ', ' '.join(str(text).lower().split())))
    said = {}

    def words_for(kind):  # the reply as a rule for this meaning reads it, or None where something in it rules the meaning out
        if kind not in said:
            said[kind] = None if kind in NOT_IF and re.search(NOT_IF[kind], flat) else set_aside(kind, flat) if kind in SET_ASIDE else flat
        return said[kind]
    def built_in():
        for kind, pattern in REPLY_RULES:
            if words_for(kind) is not None and re.search(pattern, words_for(kind)):
                return 'received' if kind == 'refused' and re.match(AUTOMATIC, flat) else kind  # an automatic reply refuses nothing
        return 'unclear'
    # A rule someone taught is checked first, against the same words as the built-in rule for its meaning: a taught
    # "has been deleted" must not bring back what the safeguards above took out (issue 111). A taught rule that closes
    # the request gives way when the built-in rules find a demand, a refusal or a bounce in the same reply: one taught
    # phrase applies to every broker, and a reply that asks for an ID must never close a request because it also
    # carries the taught words.
    for kind, phrase in list(learned) + LEARNED:
        if kind in MEANING and phrase in (words_for(kind) or ''):
            if kind in SETTLED and built_in() in HOLDS_OPEN:
                return built_in()
            return kind
    return built_in()


# The broker's own number for the request (issue 115): "Ticket #48213", "Case Number: 00123456", "your request ID is
# DSR-10447", "Your request (12345) has been received", "[#REQ-237981]". Quoting it in a follow-up or a complaint shows the request entered their system. A
# number has a digit and at least four characters; ours (req-...) and dates are not theirs. Not "confirmation" or
# "code": those are what a broker sends to verify you, not a number for the request.
# Each run of spaces is taken by one \s* only: "\s*[:#]?\s*\(?#?\s*" let three of them share one run, so "ticket"
# followed by a few thousand spaces took minutes, and a reply made that way held up every run behind it. The text it
# finds is the same: spaces, then a ":" or "#" with spaces after it, then "(" or "#" with spaces after them.
THEIR_LABEL = r'\b(?:ticket|case|request|reference|ref|incident|inquiry|enquiry|submission|dsar|dsr)(?:\s*(?:number|no\.?|num|id))?(?:\s+is)?\s*(?:[:#]\s*)?(?:\(#?\s*|#\s*)?([A-Za-z0-9][\w-]{3,40})'
THEIR_STAMP = r'#([A-Za-z]{2,8}-\d{3,})\b|\b((?:DSAR|DSR|REQ|CASE|TKT|INC)-\d{4,})\b'


def their_ref(text, ours=''):
    """The first number a broker's reply gives its request, in its own spelling; '' if none. `ours` is the reply as the
    rules read it, with every sentence of our own letters taken out: a number only in what we wrote is not theirs."""
    for match in re.finditer(THEIR_LABEL + '|' + THEIR_STAMP, str(text), re.I):
        number = next(part for part in match.groups() if part).rstrip('-_')
        if (re.search(r'\d', number) and len(number) >= 4 and not re.fullmatch(r'req-[0-9a-f]{8}', number, re.I)
                and not re.fullmatch(r'\d{1,4}[-_]\d{1,2}[-_]\d{1,4}', number) and (not ours or number.lower() in ours)):
            return number
    return ''


def find_ref(state, text):
    """Replies quote the subject line, and the subject line carries the reference."""
    for ref in re.findall(r'req-[0-9a-f]{8}', str(text).lower()):
        if ref in state['requests']:
            return ref
    return ''


def maybe_refs(state, text, most=9):
    """Requests a reply with no reference could answer (issue 115). Brokers rewrite subject lines, and the reference goes
    with them; what stays is the broker: its mail domain on a pasted From line or in a signature, or its name in the letter
    it quotes. A mail provider's domain says nothing, and a name counts only as whole words, without its legal form.
    Nothing is recorded from this: the person picks. A name is the weaker sign, since footers and dates carry names too
    ("Follow us on LinkedIn", "Wednesday"), and some brokers are called that."""
    flat = ' '.join(str(text).lower().split())
    def sign(broker):
        """2 when the reply carries the broker's own mail domain, 1 when only its name, 0 when neither."""
        domain = addresses.email_domain(broker.get('email'))
        if domain and domain not in inbound.SHARED_MAIL and re.search(r'(?<![\w-])' + re.escape(domain) + r'(?![\w-])', flat):
            return 2
        words = registry.name_key(broker.get('name', '')).split()
        return int(len(''.join(words)) >= 4 and bool(re.search(r'(?<!\w)' + r'\W+'.join(map(re.escape, words)) + r'(?!\w)', flat)))
    found = [(sign(state['brokers'].get(request['broker']) or {}), request) for request in state['requests'].values()]
    found = [(how, request) for how, request in found if how]
    # The person types the first number in a hurry, so the likeliest comes first: the company's own mail domain, then a
    # name alone; a request still open, then a closed one (a broker can confirm a deletion after an earlier receipt);
    # the latest letter, then older ones, then letters never marked sent (issue 96). A name alone still counts when a
    # domain matched too: a broker can answer from a privacy service's domain, not the one the letter went to.
    found.sort(key=lambda pair: (-pair[0], pair[1]['state'] in inbound.CLOSED, -(pair[1].get('sent_at') or 0)))
    return [request['ref'] for _, request in found[:most]]


def about(state, ref):
    """One line that tells requests apart: the reference, the company, when the letter went, where it stands."""
    request = state['requests'][ref]
    company = (state['brokers'].get(request['broker']) or {}).get('name', request['broker'])
    went = 'sent ' + clock.day(request['sent_at']) if request.get('sent_at') else ''
    theirs = 'their number ' + request['their_ref'] if request.get('their_ref') else ''
    return '  '.join(part for part in (ref, company, went, tracker.STATE_WORDS.get(request['state'], request['state']), theirs) if part)


# Replies quote the letter they answer, and our letters name the very outcomes the rules look for: "the specific reason
# any part of this request is declined", "if you hold no record matching the details", "you have asked for an identity
# document". Read as the broker's words, a quoted reminder closes a request that is still open and a quoted answer counts
# as a second refusal. So every sentence the tool writes on a request is taken out of the reply before it is read.
def our_letters(state, request):
    """Everything this tool writes on a request, in its current words, the way a broker would quote it back."""
    profile, broker, law, ref = person.for_broker(state['profile'], state['brokers'][request['broker']]), state['brokers'][request['broker']], request['law'], request['ref']
    letters = [request['subject'], request['body'], templates.form_text(profile, law, ref), templates.ID_WALL]
    letters += [templates.first_letter(profile, broker, law, ref, everything)[1] for everything in (None, True, False)]
    if request.get('sent_at'):
        letters += [templates.reminder_letter(profile, broker, law, request)[1]] + [templates.answer_letter(profile, broker, law, request, kind)[1] for kind in templates.ANSWERS]
        letters += [templates.final_notice(profile, broker, law, request)[1]] if laws.REGULATOR[law][0] else []
        if request.get('partial_body'):
            letters.append(request['partial_body'])
    return letters


def without_our_words(text, letters):
    """The reply with our sentences taken out, wherever they are quoted and however they are marked (>) or rewrapped.
    A sentence is matched word for word, whatever stands between the words: a helpdesk that re-spaces a quote ("above ,
    say so") or swaps its quote marks still quoted us, and what is left would read as the broker's own words (issue 111)."""
    def flat(words):
        return ' '.join(str(words).lower().replace('’', "'").split())
    reply = flat(re.sub(r'(?m)^[ \t]*(?:>[ \t]?)+', ' ', str(text)))
    for letter in letters:
        for sentence in {flat(part) for line in str(letter).splitlines() for part in re.split(r'(?<=[.!?])\s+', line)}:
            words = re.findall(r'\w+', sentence)
            if len(sentence.split()) >= 3 and words:  # whole sentences only, never a stray word that could be part of theirs
                reply = re.sub(r'(?<!\w)' + r'\W+'.join(map(re.escape, words)) + r'(?!\w)', ' ', reply)
    return reply


SETTLED = {'done': 'it is deleted', 'no_record': 'they hold nothing on you'}  # what closes a request for good


# A confirmation can name one of the addresses a broker was given and say nothing of the rest: "your request for
# a****n@example.com is confirmed". The others may still be held, so they get one follow-up naming only them.
ALL_ADDRESSES = r'\b(?:the |all |each of the |every )?(?:other )?(?:e-?mail )?addresses (?:you (?:named|listed|gave|provided|sent)|in your (?:message|request|letter|email))|\ball (?:of )?(?:your|the) (?:e-?mail )?addresses\b|\beach (?:e-?mail )?address\b'


def names_address(text, address):
    """Whether the reply names this address, written out or masked the way confirmation pages do (a****n@example.com)."""
    local, _, domain = address.lower().partition('@')
    if not local or not domain:
        return False
    flat = str(text).lower()
    if re.search(r'(?<![\w.+-])' + re.escape(address.lower()) + r'(?![\w-]|\.[\w-])', flat):
        return True
    masked = re.escape(local[0]) + r'[*•x.]{2,}' + (re.escape(local[-1]) if len(local) > 1 else '') + '@' + re.escape(domain) + r'(?![\w-]|\.[\w-])'
    return bool(re.search(r'(?<![\w.+-])' + masked, flat))


def left_out(profile, theirs, original):
    """The addresses a confirmation leaves out: those it does not name, when it names some of them and not all.
    A reply naming none of them, or saying it covers every address given, leaves none out."""
    given = person.lookup_emails(profile)
    # Only names still on the profile and already in the sent letter may go back out.
    listed = {line.split(': ', 1)[1].lower() for line in original.splitlines()
              if line.strip().startswith(('Email address: ', 'Other email address: '))}
    given = [a for a in given if a.lower() in listed]
    named = [a for a in given if names_address(theirs, a)]
    if len(given) < 2 or not named or len(named) == len(given) or re.search(ALL_ADDRESSES, str(theirs), re.I):
        return []
    return [a for a in given if a not in named]


def read_reply(state, ref, text):
    """Record a broker's reply and say what to do. Returns the answer to send, if there is one."""
    profile = person.need_profile(state)
    if not str(text).strip():
        raise errors.Oops('That reply is empty. Paste what the broker wrote.')
    given = str(ref or '').strip()
    ref = given or find_ref(state, text)
    if not ref:
        maybe = maybe_refs(state, text)
        raise errors.Oops('I cannot tell which request this reply is about. Give the reference: it is in the subject line and looks like req-1a2b3c4d. '
                          + ('The reply names a company you wrote to, so it may answer: ' + '; '.join(about(state, key) for key in maybe) + '.' if maybe else
                             'Looking the company up by name shows the references of your letters to it.'))
    request = state['requests'].get(ref)
    if not request:
        raise errors.Oops('No request with reference ' + ref + '.')
    text = str(text)[:READ_LIMIT]  # the reference was looked for in all of it; the rules read the first pages
    # Issue 113: a reference given by hand, for a reply that names only another broker's requests, is a mix-up of files
    # that would close the wrong request. One of the same broker's other requests is its own business.
    company = lambda key: (state['brokers'].get(state['requests'][key]['broker']) or {}).get('name', state['requests'][key]['broker'])
    named = [key for key in dict.fromkeys(re.findall(r'req-[0-9a-f]{8}', str(text).lower())) if key in state['requests']]
    if given and named and given not in named and all(state['requests'][key]['broker'] != request['broker'] for key in named):
        raise errors.Oops('This reply names ' + ', '.join(key + ' (' + company(key) + ')' for key in named) + ', not ' + given + ' (' + company(given) + '). '
                          'Nothing was recorded. Check that it is the right reply; if it does answer ' + given + ', take the other reference out of it and paste it again.')
    noted = ''
    if request['state'] == 'draft':
        # Issue 96: the letter went from the send page and nobody told the tool, or it went once and was redrafted to a
        # new address the broker gave (sent_at is set then). A reply naming the request says it reached them, so it is
        # recorded as sent (an earlier sent_at is kept; the deadline counts from today) and read like any other reply.
        tracker.mark_sent(state, [ref])
        noted = ' (It was still down as not sent. Their reply says it reached them, so it is recorded as sent now.)'
    theirs = without_our_words(text, our_letters(state, request))
    broker, kind = state['brokers'][request['broker']], classify(theirs, state.get('learned', ()))
    result = {'ref': ref, 'broker': broker['name'], 'kind': kind, 'meaning': MEANING[kind] + noted, 'answer': None}
    records.log(request, 'Reply: ' + kind + '.')
    if request.get('cycle', 1) > 1 and kind not in ('no_record', 'received', 'bounced', 'unclear'):
        request['repeat_offender'] = True
        broker['repeat_offender'] = True
        records.log(request, 'REPEAT OFFENDER: broker still held or required action after prior deletion.')
    number = their_ref(text, theirs)
    if number and number != request.get('their_ref'):  # the first one stays theirs; a later one is kept in the log
        records.log(request, 'Their reference: ' + number + '.')
        request.setdefault('their_ref', number)
        result['their_ref'] = request['their_ref']
    if kind == 'unclear':
        attention.record_unclear(state, ref, text)
        result['meaning'] += ' Then teach me, so I read the next one myself: teach KIND "a few words from it". KIND is one of: ' + ', '.join(k for k in MEANING if k != 'unclear') + '.'
    elif kind == 'click_link':
        attention.record_click_link(state, ref, text)
    # A mail domain anyone can sign up at says nothing about who holds an address there: for a broker at gmail.com, any
    # gmail.com address in a reply would pass for theirs, and the letter would go to a stranger. Such a new address is
    # left for the person to check.
    broker_domain = addresses.email_domain(broker.get('email'))
    broker_domain = '' if broker_domain in inbound.SHARED_MAIL else broker_domain
    named = [a for a in re.findall(r'(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+', str(text).lower()) if kind == 'moved' and a != broker.get('email', '').lower() and broker_domain and addresses.plain_domain(a) == broker_domain]
    # "Contact the right team: sales@..., billing@..., privacy@..." names many; the privacy one is ours, not the first.
    moved = next((a for a in named if re.match(PRIVACY_INBOX, a)), named[0] if named else '')
    # Their newer word makes what waits to go to them out of date (issues 49 and 50): a new excuse gets its own answer, and
    # "done", "nothing held", a bounce or a new address leaves nothing to send. "Received" supersedes any unsent reminder
    # or final notice, while a link to click or an unclear reply leaves waiting mail untouched.
    out_of_date = bool(moved) or kind in ('done', 'no_record', 'bounced') or kind in templates.ANSWERS
    if out_of_date:  # what they say now replaces it; it is set aside, never counted as sent
        records.clear_mail(state, lambda item: item['ref'] == ref, sent=False)
    elif kind == 'received':
        records.clear_mail(state, lambda item: item['ref'] == ref and item['label'] in ('final-notice', 'reminder'), sent=False)
    if moved:  # only an address on the broker's own domain is believed; anything else could be anyone
        broker['email'] = moved
        mine = person.for_broker(profile, broker)
        if request.get('via') == 'form':
            request.pop('via', None)
            subject, body = tracker.write_letter(mine, broker, request['broker'], request['law'], ref, False, templates.APP_ALL in request['body'])
            request.update(subject=subject, body=body)
        request.update(state='draft', draft=outbound.write_draft(mine, moved, request['subject'], request['body'], ref, 'request'))
        result['meaning'] += ' The letter now goes to ' + moved + '. It is on your send page.'
    elif kind == 'moved':
        attention.record_moved_untrusted(state, ref, text)
    elif kind in templates.ANSWERS and request['state'] in SETTLED:
        # They already said it is deleted, or that they hold nothing. A demand or "use our form" after that is most often
        # their autoreply again; reopening would answer it, then send the final notice and list them for a complaint
        # about a request they closed. It is logged and changes nothing.
        result['meaning'] = ('They already said ' + SETTLED[request['state']] + ', so this changes nothing and nothing is sent. '
                             'It is most likely their automatic reply again. If they really want more from you, answer them yourself.')
        records.log(request, 'Kept as ' + request['state'] + ': a later reply read as ' + kind + ' changes nothing.')
    elif kind == 'use_form' and request['state'] != 'form' and any(re.search(r'\bform submitted\b', line, re.I) for line in request['log']):
        # Their form already went in, so a second "use our form" reply changes nothing. Such a reply is often a new copy
        # of their autoreply, and a move back to the forms page asks for the form twice and restarts the clock.
        result['meaning'] = 'They point to their web form again, but it was already submitted, so nothing changes.'
    elif kind in ('use_form', 'bounced') and ('final_notice' in request.get('answers', []) or request.get('complaint_filed') or request.get('complaint_dismissed')):
        result['meaning'] = 'Final notice or regulator complaint is already on record, so this reply does not reopen the form queue.'
        records.log(request, 'Kept as ' + request['state'] + ': ignored repeated ' + kind + ' after final notice/complaint.')
    elif kind in ('use_form', 'bounced') and (request.get('form_broken') or any('web form is broken' in line.lower() for line in request.get('log', []))):
        if kind == 'bounced':
            request['state'] = 'bounced'
            result['meaning'] = 'Their email bounced and their web form is already marked broken, so this will not be sent back to the forms queue.'
            records.log(request, 'Email bounced and web form is already marked broken; kept out of forms queue.')
        else:
            result['meaning'] = 'They point to their web form again, but it was already marked broken, so nothing changes.'
            records.log(request, 'Kept as ' + request['state'] + ': ignored use_form because web form is already marked broken.')
    elif kind in ('use_form', 'bounced') and addresses.form_url(broker):
        # You are right here, so filling their form beats arguing about it by email: the form they named, not just their home page.
        request.update(state='form', via='form', body=templates.form_text(profile, request['law'], ref))
        link = formcheck.form_link(text, broker, person.for_broker(profile, broker), ref) if kind == 'use_form' else ''  # a link carrying your per-broker address is yours alone too
        if link:
            request['form_url'] = link
        result['form'] = formcheck.request_form(state, request)
        result['meaning'] += ' It is on your forms page now: run "forms".'
        set_aside = formcheck.strangers_forms(text, broker) if kind == 'use_form' else []
        if set_aside:
            result['meaning'] += (' Their reply also links a Google Form (' + ', '.join(set_aside) + '). Anyone can make one and it is not the form their record names, '
                                  'so I left it off your forms page. If you know it is theirs, run "checkform ' + ref + ' ' + set_aside[0] + '" to see what it asks first.')
    elif kind in ('done', 'no_record', 'bounced'):
        # A receipt often repeats just the sender. Only an actual outcome can be partial.
        missing = (left_out(person.for_broker(profile, broker), theirs, request['body'])
                   if kind in SETTLED and request['state'] not in SETTLED and request.get('sent_at')
                   and broker.get('email') and request.get('via') != 'form'
                   and 'partial' not in request['answers'] else [])
        if missing:
            subject, body = templates.partial_letter(profile, broker, request, kind, missing)
            request['answers'].append('partial')
            request.update(state='answered', partial_body=body)
            result['meaning'] += ' They named only some of the addresses. One follow-up asks about the rest.'
            draft = records.queue(state, profile, broker, ref, 'answer-partial', subject, body)
            result['answer'] = {'to': broker['email'], 'subject': subject, 'body': body, 'draft': draft, 'kind': 'partial'}
            records.log(request, 'Asked about the remaining email addresses.')
        else:
            request['state'] = kind
            outbound.maps_cleanup_request(state, request)
    elif kind == 'received':
        request['state'] = 'acknowledged' if request['state'] == 'sent' else request['state']
    elif kind in templates.ANSWERS:
        if kind in request['answers'] or 'final_notice' in request['answers']:
            # They said it twice. One final notice, then the regulator.
            request['state'] = 'refused'
            if 'final_notice' in request['answers']:
                result['meaning'] += ' You already sent the final notice. See "chase" for where to complain.'
            elif laws.REGULATOR[request['law']][0]:
                subject, body = templates.final_notice(profile, broker, request['law'], request)
                request['answers'].append('final_notice')
                request['notice_due'] = clock.now() + laws.NOTICE_DAYS * clock.DAY
                draft = records.queue(state, profile, broker, ref, 'final-notice', subject, body) if broker.get('email') else ''
                result['answer'] = {'to': broker.get('email', ''), 'subject': subject, 'body': body, 'draft': draft, 'kind': 'final_notice'}
                records.log(request, 'Final notice written. They have ' + str(laws.NOTICE_DAYS) + ' days.')
            else:
                result['meaning'] += ' ' + laws.REGULATOR[request['law']][1]
        else:
            subject, body = templates.answer_letter(profile, broker, request['law'], request, kind)
            request['answers'].append(kind)
            request['state'] = 'answered'
            draft = records.queue(state, profile, broker, ref, 'answer-' + kind, subject, body) if broker.get('email') else ''
            result['answer'] = {'to': broker.get('email', ''), 'subject': subject, 'body': body, 'draft': draft, 'kind': kind}
            records.log(request, 'Answer written (' + kind + ').')
    return result

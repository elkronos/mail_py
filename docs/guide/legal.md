# Legal requirements in brief

Many countries regulate unsolicited or commercial email. This page
summarizes common requirements and names the official source for each. It is
guidance, not legal advice. Which rules apply depends on where you and
your recipients are and on what the message is for; ask your legal or data
protection office when unsure. Checked in December 2026.

| | United States: CAN-SPAM | Canada: CASL | EU and UK: GDPR and ePrivacy rules (PECR) |
| --- | --- | --- | --- |
| Applies to | Commercial messages, business recipients included | Commercial electronic messages sent to or from Canada | Processing of personal data (GDPR), and direct marketing by email (ePrivacy), which includes promoting an organization's aims |
| Consent before sending | Not required | Required: express, or implied for a limited time (for a purchase, two years) | Consent, or the "soft opt-in" for your own customers and similar products. Rules for company addresses differ by country |
| Say who you are | Accurate `From` and subject, and a valid postal address | Name, mailing address, and a phone number, email or web address, valid for 60 days | Identity, and a valid address for opting out; privacy information when you collect the data |
| Opt-out | A working way in every message, for at least 30 days after sending, by reply or a single web page, without a fee | A working way in every message, for at least 60 days, without a fee | A simple way in every message. The right to object to direct marketing is absolute (GDPR Article 21) |
| Act on it within | 10 business days | 10 business days | Without undue delay |

Official sources:

- FTC, [CAN-SPAM Act: A Compliance Guide for Business](https://www.ftc.gov/business-guidance/resources/can-spam-act-compliance-guide-business)
- CRTC, [Frequently Asked Questions about Canada's Anti-Spam Legislation](https://crtc.gc.ca/eng/com500/faq500.htm)
- ICO (UK), [Electronic mail marketing](https://ico.org.uk/for-organisations/direct-marketing-and-privacy-and-electronic-communications/guide-to-pecr/electronic-and-telephone-marketing/electronic-mail-marketing/)
- EU, [General Data Protection Regulation](https://eur-lex.europa.eu/eli/reg/2016/679/oj) and [ePrivacy Directive](https://eur-lex.europa.eu/eli/dir/2002/58/oj), Article 13

Mailbox providers have rules of their own, which can be stricter. Gmail wants
unsubscribe requests honored
[within 48 hours](https://support.google.com/mail/answer/81126).

Survey invitations and research messages are often not commercial, but the
GDPR applies to them, and so do the conditions of your ethics approval.

## What to put in a template

- Who is writing and why this person gets the message.
- Your organization's name and postal address.
- A way to stop: an unsubscribe link, or "reply to stop" when someone reads the replies.

```text
You receive this message because you registered for our spring workshop.
Example Institute, 1 Example Street, Example City
Stop these messages: https://example.org/unsubscribe?id={id}
```

Put the people who opted out on a list and pass it with `--exclude` in every
later mailing. Excluded people are left out of `Cc` and `Bcc` too. The
[privacy page](privacy.md) covers how long to keep data.

## Unsubscribe endpoint checklist

`--list-unsubscribe` and `--one-click` add the headers. The web address in
them is yours to run. It should:

- [ ] Accept a `POST` with the body `List-Unsubscribe=One-Click` and unsubscribe the person right away, without a login, cookie, redirect or question (RFC 8058).
- [ ] On `GET`, show a page with a confirm button and change nothing, because security scanners open every link in a message.
- [ ] Identify the person by a random token (`?id={token}`), so that nobody can unsubscribe others by counting, and no address ends up in server logs.
- [ ] Answer 200 for a person who is already unsubscribed.
- [ ] Work for at least 60 days after the last message.
- [ ] Write to the list that your next run excludes.
- [ ] Use HTTPS with a valid certificate, and be tested with a real message before the mailing.

One-click unsubscribe works only when the message has a DKIM signature that
covers both headers. Gmail and Microsoft 365 sign for you; see
[DKIM signatures](sending.md#dkim-signatures) for other servers.

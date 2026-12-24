# Deliverability and good practice

An email that lands in spam is worse than useless: it looks sent in your log,
and it damages your domain's reputation for next time. Most deliverability is
decided outside this tool, but the tool does its part and makes the rest easy.

## What the tool does for you

| Practice | Why | Reference |
| --- | --- | --- |
| `Date` and `Message-ID` on every message. The date is the moment each message is sent, in UTC, and the ID is random and uses the `From` domain | Required or expected by RFC 5322, and missing or hours-old ones are a spam signal | RFC 5322 §3.6 |
| 7-bit bodies, never base64 for ASCII text, lines of at most 76 characters (see [encodings](templates.md#how-messages-are-encoded)) | Strict gateways and validators flag longer lines, and filters penalize needless base64 | RFC 2045 §6.7 |
| Plain-text part with every HTML message (`multipart/alternative`) | Text-only mail clients, watches and notification previews show it, and HTML-only mail scores worse with filters | RFC 2046 §5.1.4 |
| `List-Unsubscribe` with per-recipient values | Lets mail clients show an "Unsubscribe" button | RFC 2369 |
| `List-Unsubscribe-Post: List-Unsubscribe=One-Click` | One-click unsubscribe, required by Gmail and Yahoo for bulk senders since 2024 | RFC 8058 |
| Rate limiting (default 20/min) and a daily `--limit` | Bursts and quota overruns trigger throttling and blocks | provider sending limits |
| One message per recipient, with no exposed recipient list | Privacy, and no "reply all" storms | — |
| Duplicate detection and exclusion lists | Repeated or unwanted mail drives spam complaints | — |

The `List-Unsubscribe` value is one or more ASCII URIs in angle brackets,
separated by commas, such as
`<https://example.org/u?id={id}>, <mailto:unsub@example.org>`. Each URI is an
`https:` or `http:` link with a host name, or a `mailto:` address; one-click
unsubscribe (`--one-click`) needs an `https:` link. Placeholder values are
percent-encoded, so `ann+news@example.org` in `?e={email}` arrives as
`ann%2Bnews%40example.org` and a value cannot add a URI. A placeholder right
after `<` holds a whole URL from your data (`<{unsubscribe_url}>`) and one
right after `<mailto:` an address; both are inserted as they are, and every
row must still give as many URIs as the template has. The value is written
exactly as given and folded only between URIs, so a long tokenized link reaches
mail clients intact. A template without angle brackets fails validation once,
with a hint. A row whose value has another scheme, spaces inside a URI,
non-ASCII characters, an extra URI, or more than 980 characters fails
validation for its row.

## What you must set up (outside this tool)

1. **SPF, DKIM and DMARC** for your sending domain (RFC 7208, RFC 6376,
   RFC 9989). Gmail's sender guidelines require all three for bulk senders
   (about 5,000+ messages a day to Gmail), and SPF or DKIM for everyone. If you
   send through Gmail, Microsoft 365 or a transactional service using *their*
   domain setup, these are usually handled for you. With your own domain, your
   provider's setup guide covers them.
2. **Send from an address you own**, matching the SMTP account. Many servers
   reject or rewrite a mismatched `From`.
3. **Consent and a working unsubscribe.** Only mail people who expect it, and
   honor opt-outs promptly (Gmail's guidelines say within 48 hours). Keep a
   suppression list and pass it with `--exclude`. See the
   [legal summary](legal.md). Research ethics boards often have their own
   rules on contact frequency.
4. **Keep spam complaints low.** Gmail asks senders to stay below a 0.1%
   spam-report rate and never reach 0.3%. Clear subjects, a recognizable sender and expected
   content matter more than any header.
5. **Test first.** Send to yourself and a colleague on a different provider
   with [`--test-to`](../cli.md#test-first) and check the spam folder before the real run. A dry run with
   `--output-dir` shows the exact bytes that will be sent.

## Message size and clipping

Gmail shows about the first 102 KB of a message's HTML and hides the rest
behind a "View entire message" link, so a footer unsubscribe link in a long
newsletter may never be seen. Validation warns, once for the run, when any
HTML part is over 90 KB, and the CLI preview prints each message's HTML size.
Inline styles repeated on every element and pasted word-processor markup are
the usual causes.

## Accessibility checklist for HTML mail

Screen readers read the HTML part in the mail clients most people use, so the
plain-text part does not make up for an inaccessible HTML part. Validation
warns about the first three of these (see
[checks before sending](templates.md#checks-before-sending)).

- Set `<html lang="...">`, so a screen reader uses the right voice.
- Give every image an `alt` (`alt=""` for decorative ones).
- Mark layout tables with `role="presentation"`, so screen readers do not announce their rows and columns.
- Use real headings (`<h1>`, `<h2>`) in order, and real text, not text inside images.
- Write link text that makes sense on its own ("Read the report", not "click here"), and underline links, so color is not the only sign.
- Give text a contrast of at least 4.5:1 against its background (WCAG 2.2, 1.4.3), in dark mode too.
- Use at least 14 px for body text, and left-align it.
- Keep the reading order of the source the same as on screen, with one column where you can.
- Put critical styles inline, because many clients strip `<style>` blocks.
- Write the plain-text version yourself. It is made for you if you leave it out, but a written one reads better.

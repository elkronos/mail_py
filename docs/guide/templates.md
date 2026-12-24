# Templates

## File format

```text
Subject: Your results, {first_name}
From: Study Team <team@example.org>
Reply-To: help@example.org
Cc: {advisor_email}

Dear {first_name},
...
```

- The optional **header block** comes first and ends with a blank line.
  Allowed headers are `Subject`, the address headers `From`, `Sender`,
  `Reply-To`, `Cc` and `Bcc`, the
  [provider and list headers](#provider-and-custom-headers) below, and any
  header whose name starts with `X-` (names are case-insensitive). Any other
  line inside the block is an error. This catches typos such as `Subjcet:`,
  which would otherwise silently become body text, and the error suggests the
  header you probably meant.
- The header block is only recognized if the **first line** is one of those
  headers and, when `subject=` is passed to `load_template`, the block has a
  `Subject:` line. A body starting with `Note: ...`, or a letter starting with
  `Cc: Dean Lee` loaded with `subject=`, stays body text, and validation warns
  about a body whose first line looks like a header.
- Each header is one line. A line starting with a space or tab is an error,
  and a vertical tab or form feed inside a header value is refused.
- `Subject` is required, either in the file or via `load_template(..., subject=...)`.
- Files are read as UTF-8, and byte-order marks at the start are ignored.
  For a file saved in another encoding, pass
  `load_template(..., encoding="cp1252")`.
- Files ending in `.html`, `.htm` or `.xhtml` are HTML bodies, and `.md` or
  `.markdown` files are [Markdown](#markdown). Everything else is plain text.
- `To` always comes from the data (the `email` column, or `--to-field`).
- `From` in the template replaces `sender=` (`--from`), and validation warns
  when the two differ. Whichever is used must be exactly one valid address for
  every row: a `From: {owner}` placeholder whose cell is empty (with no
  `sender=` to fall back on) or that holds two addresses fails validation.
- The `Subject` must not be blank once its placeholders are filled in.
- `Bcc` recipients get the message but the header is removed before sending, as
  the SMTP standard requires. They are listed in the send log's `bcc` field,
  and the preview shows the `Bcc` line.
- `Sender` names the mailbox that sends when `From` is someone else,
  such as a department address you send on behalf of. It must be one valid
  address. The SMTP transport also uses it as the envelope sender, so bounces
  go to it, unless `--envelope-from` (`envelope_from=`) names another
  [bounce address](sending.md#bounce-address-envelope-sender).

## Provider and custom headers

Sending services read their own headers to route mail, group statistics and
handle feedback loops. A template can set them in its header block:

```text
Subject: Spring survey
Feedback-ID: {campaign}:lab:survey
X-SES-CONFIGURATION-SET: spring-2026
X-PM-Message-Stream: broadcast
X-Campaign: {campaign}

Dear {first_name},
...
```

Besides any `X-` header, these are allowed: `Feedback-ID` (Gmail's feedback
loop), `List-Id`, `List-Archive`, `List-Help`, `List-Owner`, `List-Post`,
`List-Subscribe`, `Auto-Submitted`, `Precedence`, `Organization`, `Keywords`
and `Comments`. Values may contain placeholders and follow the same line-break
check as other headers; a header whose value is empty for a row is left out of
that message. ASCII values are written exactly as given, folded only at
spaces, so long tokens reach the provider intact.

To add the same headers to every template, pass
`mail_merge(..., extra_headers={"X-Campaign": "spring"})` or repeat
`--header "X-Campaign: spring"` on the command line. A header may be set in
the templates or there, not both.

The tool writes some headers itself and refuses them in templates:
`To` (from the address column), `Date` (set when each message is sent),
`Message-ID`, `MIME-Version`, every `Content-*` header, `List-Unsubscribe`
and `List-Unsubscribe-Post` (use `list_unsubscribe=` and `--one-click`), and
`Return-Path` (set by the receiving server).

## Placeholders

| You write | You get |
| --- | --- |
| `{first_name}` | the value of the `first_name` column |
| `{first_name|there}` | the value, or `there` when the cell is empty |
| `{email!url}` | the value percent-encoded for a link: `ann+news@x.org` gives `ann%2Bnews%40x.org` |
| `{email!url|none}` | the same, with `none` (also encoded) when the cell is empty |
| `{bio!raw}` | in an HTML body, the value as markup, not escaped (only for columns you wrote yourself; see [safety rules](#safety-rules-applied-at-render-time)) |
| `{{first_name}}` | the literal text `{first_name}` |
| `{{first_name|there}}` | the literal text `{first_name|there}` |
| `p { margin: 0 }`, `a{color:red}` | unchanged (not placeholders) |

Placeholder names follow Python identifier rules (`[A-Za-z_][A-Za-z0-9_]*`)
and are **case-sensitive**. If you write `{First_Name}` and the column is
`first_name`, validation fails with a "did you mean" suggestion rather than
guessing.

Empty values render as empty strings, and validation warns about them. To
say what an empty cell should become, add a fallback after a `|`:
`Dear {first_name|colleague},` gives "Dear colleague," for a row whose
`first_name` is empty or only spaces. The fallback is plain text, written up
to the closing brace (spaces included), and may not contain braces or line
breaks, so placeholders cannot be nested. In HTML bodies it is HTML-escaped
like a value. `{middle_name|}` has an empty fallback: the blank is
intended. A column whose every placeholder has a fallback gets no
empty-value warning; the column must still exist. The same `{name|fallback}`
form is used by GMass and similar tools, so their templates work unchanged.

### Links

A value inserted into a link is inserted as it is, so characters that mean
something in a URL change the link: `+` reads as a space, `&` and `#` end a
query parameter, and a space ends the link in many mail clients. Write
`!url` after the name to percent-encode the value:

```text
Update your preferences: https://example.org/prefs?email={email!url}&list={list!url}
```

Only letters, digits and `_.-~` are left as they are. Use `!url` for values
that go inside a link, never for a whole link stored in a column. Validation
warns when a placeholder inside an `http://` or `https://` link in the body
has a value with such characters and no `!url`.

The `list_unsubscribe` value (`--list-unsubscribe`) needs no `!url`: every
placeholder in it is percent-encoded, except one right after `<`, which holds
the whole URL (`<{unsubscribe_url}>`), and one right after `<mailto:`, which
holds the address (`<mailto:{unsubscribe_address}>`). See
[deliverability](deliverability.md).

Numbers from JSON are converted with `str()`. Format them in your data if you
need a specific style (`"1,250.00"`).

There is deliberately **no logic** (conditionals, loops) in templates. If you
need a different paragraph for some recipients, put the finished text in a
column (`{custom_paragraph}`) or use different templates with `variant_field`.
This keeps templates readable by non-programmers and makes every message
fully predictable in a dry run.

## Coming from other tools

Templates from mailmerge, other Jinja-based tools or GMass mostly need their
placeholders rewritten:

| Elsewhere | Here |
| --- | --- |
| `{{first_name}}` (mailmerge, Jinja) | `{first_name}`; `{{first_name}}` here is the literal text `{first_name}` |
| `{{ first_name | default("there") }}` | `{first_name|there}` |
| `{first_name|there}` (GMass) | works as written |
| `{{ email | urlencode }}` | `{email!url}` (see [Links](#links)) |
| `{% if ... %}`, `{% for ... %}` | no logic here: put the finished text in a column, or use [several templates](experiments.md) |
| A column named `First Name` | rename it `First_Name` (placeholder names have no spaces) |

Validation checks the subject, the bodies and the header values (and
`extra_headers`, `list_unsubscribe` and `envelope_from`) against the column
names:

- Brace text that is not a placeholder but matches a column once spacing,
  case, hyphens and invisible characters are ignored, such as `{ first_name }`,
  `{{ first_name }}`, `{first-name}`, `{First Name}`, `{first_name.title}` or
  `{first_name!r}`, is an error, because it would be sent as written. The error
  says which placeholder to write, or which column to rename.
- `{{first_name}}` for a column `first_name` gets a warning, since it gives the
  literal text `{first_name}`.
- `{% ... %}` and `{# ... #}` get a warning: Jinja code is not run and is sent
  as written.

Braces that match no column, such as CSS (`p { margin: 0 }`, `a{color:red}`)
or JSON, are never flagged. To send brace text that does match a column as
written, pass `allow_literal_braces=True` (`--allow-literal-braces`), which
turns the check off.

## Checks before sending

Validation reports these before anything is sent. Errors stop the run;
warnings are shown and the run goes on.

| Check | Severity |
| --- | --- |
| A body that is empty, or whose HTML shows no text or images (when the template is created) | error |
| A message whose body is empty once its placeholders are filled in (that row) | error |
| Brace text that matches a column but is not a placeholder, such as `{ first_name }` (see [coming from other tools](#coming-from-other-tools)) | error |
| `{{first_name}}` for a column `first_name`, and Jinja `{% ... %}` | warning |
| A placeholder inside a link whose value has `+`, `&`, `#`, `?`, `%`, quotes or spaces, without `!url` (see [Links](#links)) | warning |
| HTML that is mostly images (fewer than 5 words of text) | warning |
| A local image that is missing or outside the template's folder (that row; see [images](#images)) | error |
| `<img>` without `alt`, `<html>` without `lang`, a layout `<table>` without `role="presentation"` | warning |
| An HTML body without a text version whose generated text part is empty (see [text and HTML together](#text-and-html-together)) | warning |
| Text and HTML bodies that use different placeholders (those in the subject excepted) | warning |
| A body whose first line looks like a header, such as `Cc: ...` | warning |
| A placeholder in a tag or attribute name, or `{field!raw}` inside a tag (when the template is created) | error |
| A value that breaks a rule for where it stands in the HTML, such as a `javascript:` link (that row; see [safety rules](#safety-rules-applied-at-render-time)) | error |
| A placeholder in an attribute without quotes, or in a script | warning |
| An HTML part over 90 KB, which Gmail clips (see [deliverability](deliverability.md#message-size-and-clipping)) | warning |

A text body that is blank next to an HTML body is treated as missing, so the
plain-text part is generated from the HTML instead of being sent empty. The
same happens for one row when the text comes out blank once its placeholders
are filled in.
`allow_literal_braces=True` (`--allow-literal-braces`) turns off the brace
checks. In code, `Template.lint(records)` returns the template-level checks as
a list of `Issue` objects without sending anything:

```python
from email_merge_tool import load_recipients, load_template

template = load_template("newsletter.txt", html_path="newsletter.html")
for issue in template.lint(load_recipients("subscribers.csv")):
    print(issue)
```

## Safety rules applied at render time

- **HTML bodies:** placeholders fill text and attribute values, never tag
  or attribute names: `<div {attrs}>` or `<{tag}>` is an error when the
  template is created. Every substituted value is HTML-escaped (`<`, `>`, `&`,
  quotes), and checked for where it stands. A row whose value breaks a rule
  fails validation, naming the placeholder and the value:
    - a value at the start of a link, as in `href="{url}"` (also `action`,
      `cite` and similar), must be an `http:`, `https:`, `mailto:` or `tel:`
      URL; at the start of `src` (also `background` and `poster`), an
      `http:`, `https:` or `cid:` URL. So `javascript:` and `data:` links,
      and relative ones, are refused. Spaces, tabs and control characters
      that browsers ignore are ignored here too, so `javascript:` with a
      space before it or a tab inside it is caught.
      An empty value is allowed, and so is any value after the start of the
      link (`https://example.org/u/{id}`) or with `!url`;
    - a value in an attribute without quotes, as in `<img alt={name}>`, may
      not be empty or hold spaces, `=` or backquotes, which would add
      attributes; quote the attribute (`alt="{name}"`) and any value fits.
      Validation warns about unquoted attributes;
    - a value inside a `style` attribute or a `<style>` element may hold only
      letters, digits, spaces and `# . , % -`, enough for colors, sizes and
      font names;
    - a value in an `on...` attribute or a `<script>` element is escaped, and
      validation warns: mail clients do not run scripts.

    `{field!raw}` inserts the value without escaping, so a column can hold
    markup such as `<b>new</b>`. It is allowed only in text, not inside a tag
    or a `<style>`, and only for data you wrote yourself: a value from a form
    or another person can then add any markup to the message. In text bodies,
    subjects and headers `{field!raw}` is the same as `{field}`. The
    template's own markup is not touched.
- **Headers:** if a substituted value would put a line break into `Subject`,
  `To`, `From`, `Reply-To`, `Cc`, `Bcc`, `List-Unsubscribe` or any other
  header, that recipient fails validation. This blocks header injection (such
  as a "name" containing `\nBcc: someone@else`). The same applies to the
  other control characters (NUL, ESC, DEL, the C1 range U+0080 to U+009F),
  the Unicode line and paragraph separators, and bidirectional overrides and
  isolates (U+202A to U+202E, U+2066 to U+2069), which can disguise a subject
  or a name. The error names the header and the character's code point. TAB
  is allowed, and so are the left-to-right and right-to-left marks that text
  in Arabic or Hebrew needs. A value holding RFC 2047 encoded words
  (`=?utf-8?q?...?=`) is checked again as mail clients will decode it.
- **Address headers:** in `From`, `Sender`, `Reply-To`, `Cc` and `Bcc`, a
  value used as a display name is quoted when it holds a comma, quote, `<`,
  `@` or another character with a meaning in an address, so
  `Cc: {advisor_name} <{advisor_email}>` stays one recipient even when the
  name is `Lee, Ann` or `spam@evil.example,`. Inside `"..."` or `(...)` a
  value is escaped instead, and inside `<...>` it is inserted as it is. Each
  entry must then be exactly one address, or the row fails validation. An
  entry that is a placeholder on its own (`Cc: {advisor_email}`) may hold
  several addresses separated by commas, and an entry that comes out empty is
  left out. In `Reply-To`, `Cc` and `Bcc`, Outlook-style semicolons work as
  separators too (`lee@example.org; dean@example.org`), in the template and in
  the data; the message lists the addresses separated by commas. A value with
  a part that is not an address fails its row, naming that part, and group
  syntax (`Team: a@example.org;`) is refused.
- **Exclusion lists cover `Cc` and `Bcc`:** an address that `--exclude`
  (`exclude=`) lists is left out of a row's `Cc` or `Bcc`, so it gets no copy,
  and a warning names the row. With `--strict-exclude` (`strict_exclude=True`)
  the row fails validation instead.
- **Non-ASCII:** subjects, names and bodies in any language are encoded per
  RFC 2047 and RFC 6532, and verified by a round-trip test. See
  [how messages are encoded](#how-messages-are-encoded).

## How messages are encoded

The tool chooses each encoding itself instead of leaving it to the standard
library, whose choices differ between Python versions.

- **Lines** are at most 76 characters in quoted-printable and base64 bodies
  (RFC 2045) and in folded headers.
- **Text and HTML bodies** are UTF-8. ASCII text is sent as `7bit` when no
  line is longer than 76 characters, and as quoted-printable otherwise. It is
  never base64, which spam filters penalize for text that did not need it.
  Text with other characters is quoted-printable or base64, whichever is
  shorter: quoted-printable for most European languages, base64 for most other
  scripts. Bodies are never `8bit`, so they reach servers without 8BITMIME
  unchanged and keep their DKIM signature through relays.
- **A non-ASCII subject, display name or header value** is written as RFC
  2047 base64 encoded words, folded between words. Python 3.10 to 3.12 drop a
  space when they fold a long subject or name that mixes emoji or accented
  words with plain ones, so recipients would see `openZoë`; the tool's own
  encoding gives the same bytes on every version. When an address itself is
  non-ASCII and the message needs SMTPUTF8, the address headers are written as
  UTF-8 instead.
  ASCII subjects are folded at spaces. A word too long for one line, such as
  a long link, is written as an RFC 2047 encoded word, which mail clients show
  unchanged.
- **List-Unsubscribe** is written exactly as given; see
  [deliverability](deliverability.md).

## Attachments

`attachments=[...]` (`--attach FILE`) adds files to every message, and
`attachment_field="column"` (`--attachment-field COLUMN`) adds each row's own
files. Paths in that column are separated by `;`. Each path may hold
placeholders, filled in after the split, so a cell of `certs/{id}.pdf` works
and so does a value with a `;` in it.

The paths are read from the folder of the recipient file, and must stay in
it: `../`, a link or an absolute path that leads elsewhere fails validation,
because recipient data often comes from other people and could name any file
on your computer. To keep the files somewhere else, name that folder with
`--attachment-root DIR` (`attachment_root=`). Records built in Python have no
such limit, and their relative paths start at the working directory.

- **Type:** from the file extension, using a table built into the tool, so a
  file gets the same type on every machine and Python version (`.pdf`,
  `.docx`, `.xlsx`, `.ics`, images, audio, video, fonts, archives and so on).
  Extensions outside the table are sent as `application/octet-stream`, and so
  are `.eml` files, so a forwarded message arrives byte for byte.
- **Text files** such as `.csv`, `.txt` and `.ics` that are valid UTF-8 are
  labelled `charset="utf-8"`, so accented characters display correctly.
- **File name:** the file's own name, with control characters, quotes,
  backslashes and slashes replaced by `_`. An ASCII name is written as one
  plain `filename="..."` parameter at any length. Other names are written as
  RFC 2231 `filename*=utf-8''...`, with an RFC 2047 `name=` on the
  Content-Type for older clients. A name too long for one line is split into
  RFC 2231 pieces (`filename*0*=`, `filename*1*=`).
- **Duplicate names:** two attachments with the same name (ignoring case) in
  one message produce a warning, since mail clients then rename one of them or
  save one over the other.

## Text and HTML together

```python
from email_merge_tool import load_template
t = load_template("letter.txt", html_path="letter.html")   # headers go in letter.txt
```

On the CLI, use `-t letter.txt --html letter.html`. With several templates, give
`--html` once per `-t`, in the same order.

An HTML-only template gets an automatic plain-text alternative, which is better
than nothing, but a hand-written text version reads better. The generated text
keeps the layout readers need:

- paragraphs, headings and tables are separated by blank lines, and `<br>`,
  `<div>` and table rows start new lines;
- the cells of a table row are joined by ` | `, and empty spacer cells are
  left out;
- list items start with `- `, or with their number in an `<ol>`, and nested
  lists are indented;
- links are written as `text (https://...)`, a `mailto:` link as
  `text (address)` and a `tel:` link as `text (number)`; a link whose text is
  its address is written once, and `javascript:`, relative and `#` links keep
  only their text;
- images are replaced by their `alt` text;
- scripts, styles, the `<head>`, comments (Outlook's `<!--[if mso]>` blocks
  included) and elements hidden with `display:none`, `mso-hide:all` or
  `hidden`, such as a preheader, are left out.

When that text comes out empty, for example for an HTML body that is only an
image without `alt` text, validation warns: add a text version, or check the
HTML for an unclosed `<style>` or `<script>`, which hides everything after it.

## Markdown

A `.md` template is converted to an HTML body, and the plain-text part is
generated from it. It needs the `markdown` extra
(`pip install "email-merge-tool[markdown]"`):

```text
Subject: Workshop on {date}

Dear {first_name|colleague},

The workshop is on **{date}**. [Sign up here](https://example.org/w?id={id!url}).
```

Headings, emphasis, links, lists, tables and raw HTML work as usual in
Markdown. End a line with two spaces to break it there. Placeholders are
filled in after the conversion, so a value such as `*TBC*` is shown as typed
and escaped as in any HTML body.

## Images

An image with a local file name, such as `<img src="logo.png" alt="Lab logo">`
or `![Lab logo](logo.png)`, is sent inside the message (as a `cid:` inline
image), so it shows without the reader loading anything from the web. The file
is read from the folder of the HTML or Markdown template, or a folder below
it; an absolute path or one that leaves that folder is an error, and so is a
missing file, before anything is sent. The name may hold placeholders after
its first character (`src="badges/{id}.png"`).

Each image adds its size, plus a third, to every message, so keep them small.
For large or many images, use `https:` addresses. In code, pass
`image_dir="folder"` to `Template` or `parse_template`; without it a local
`src` gets a warning, since recipients would see no image.

## Templates in code

```python
from email_merge_tool import Template

t = Template(
    subject="Welcome, {first_name}",
    text="Hi {first_name},\n...",
    html="<p>Hi {first_name},</p>...",       # optional
    headers={"Reply-To": "help@example.org"},  # optional
    name="welcome",                            # label used in logs and experiments
)
t.fields            # {'first_name'}
t.render({"email": "a@example.org", "first_name": "Ann"})
```

Pass the arguments by keyword. Positional arguments still work but raise a
`DeprecationWarning`, since `Template("Hi", "<p>...</p>")` puts the HTML in
the text body. A `Template` cannot be changed once created: its `headers` are
a read-only mapping, so a header cannot skip the checks made when the
template was built. Templates are hashable, so they can be dictionary keys or
set members, and `dataclasses.replace(t, name="b")` makes a renamed copy.

## Templates from text or uploads

`parse_template` reads the same format as a template file from a string,
bytes, or an open file, such as a template kept in a database or uploaded
through a web form:

```python
from email_merge_tool import parse_template

text = "Subject: Hello {first_name}\nReply-To: team@example.org\n\nDear {first_name},\n"
t = parse_template(text, name="hello")
news = parse_template(b"Subject: News\n\n<p>Hi {first_name}</p>", format="html", name="news")
pair = parse_template(text, html="<p>Dear {first_name},</p>", name="pair")
```

Bytes and binary files are decoded as UTF-8 (`encoding=` changes that), and
Windows line endings are read as plain line breaks. `name=` labels the
template in error messages, logs and experiments. `load_template` takes file
names only: given text with a line break, it raises an error pointing to
`parse_template`, and so does `mail_merge`.

# Trust model

The tool assumes that some inputs are yours and that others may have been
written by a stranger. This page says which, and what is not covered.

## What it trusts

| Input | Because |
| --- | --- |
| Templates | You wrote them. Markup in them is sent as it is, and images are read from paths in them. Don't use a template from someone you wouldn't let edit your message. |
| The command line, a settings file, and Python arguments | They choose the server, the sender and the files. `password-command` and `oauth2-token-command` run in your shell, so a settings file from a stranger can run any program. |
| Exclusion lists, logs and assignment tables | You or the tool wrote them. They are checked for mistakes, not for tampering: someone who can edit your log decides who counts as already sent. |
| The mail server, once its certificate is verified | It sees every message and can drop or change it. |

## What it does not trust: values in the recipient data

People may have typed their own names into the form your CSV came from, so
values are checked where they are used:

- A line break or control character in a header is an error, so a value can't add a header or a recipient.
- An address must be exactly one valid address. A value can't add a second one.
- Values are escaped in HTML, and links filled from data must be `http:`, `https:`, `mailto:` or `tel:`. The exceptions are the ones you write: `{name!raw}`.
- Attachment paths from a column must stay in the data file's folder, or in `--attachment-root`. A list of rows built in Python has no such limit unless you pass `attachment_root=`.
- Control characters and text-direction overrides are escaped on the screen.
- Cells that a spreadsheet would run as formulas are neutralized in the tables the tool writes.

## Secrets

- The password is never accepted as an argument. It comes from a file, a command, a variable or a prompt.
- It is sent only over TLS, after the server's certificate and name are verified. With `--security none` nothing is sent as a login.
- It is masked in `repr()`, left out of the send log, and hidden in `--smtp-debug`.
- Python can't wipe a string from memory, so a program running as you, or a memory dump, can read it.

## What it can't do

- Guarantee exactly one delivery. SMTP has no way to ask whether a message arrived when the connection drops at the wrong moment. Such messages are marked `uncertain` and not sent again; see [Resume](resume.md).
- Tell a mistyped address from the right one when both exist.
- Protect files once they are written. They are readable by you only on Linux and macOS, and not encrypted.
- Notice that a link in your template leads to the wrong place.

Report a vulnerability privately, as the
[security policy](https://github.com/elkronos/mail_py/security/policy) says.

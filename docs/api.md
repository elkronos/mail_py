# Python API

Everything below can be imported from `email_merge_tool`.

## Workflow

::: email_merge_tool.mail_merge

::: email_merge_tool.MergeReport

::: email_merge_tool.Result

`Status` is the type of `Result.status`: one of the strings listed above.

::: email_merge_tool.send_test

::: email_merge_tool.preflight

::: email_merge_tool.Preflight

## Templates

::: email_merge_tool.Template

::: email_merge_tool.RenderedMessage

::: email_merge_tool.load_template

::: email_merge_tool.parse_template

::: email_merge_tool.fill

::: email_merge_tool.html_to_text

::: email_merge_tool.header_name

::: email_merge_tool.TemplateError

## Data

::: email_merge_tool.load_recipients

::: email_merge_tool.validate_recipients

::: email_merge_tool.is_valid_address

::: email_merge_tool.normalize_address

::: email_merge_tool.load_address_list

::: email_merge_tool.Issue

::: email_merge_tool.DataError

## Experiments

::: email_merge_tool.assign_variants

::: email_merge_tool.write_assignments

::: email_merge_tool.read_assignments

::: email_merge_tool.design_path

::: email_merge_tool.Assignment

## Sending

::: email_merge_tool.SMTPConfig

`PRESETS` maps each service name to its host, port and security, and
`SERVICE_LOGINS` says what user name a sending service expects.

::: email_merge_tool.Secret

::: email_merge_tool.DKIMConfig

::: email_merge_tool.Transport

::: email_merge_tool.SMTPTransport

::: email_merge_tool.DryRunTransport

::: email_merge_tool.build_message

::: email_merge_tool.wire_bytes

::: email_merge_tool.PermanentSendError

::: email_merge_tool.UncertainSendError

::: email_merge_tool.FatalSendError

::: email_merge_tool.AccountRefusedError

::: email_merge_tool.TransportError

::: email_merge_tool.RunStoppedError

::: email_merge_tool.EmailMergeError

## Send log

::: email_merge_tool.read_log

::: email_merge_tool.log_table

::: email_merge_tool.sent_addresses

::: email_merge_tool.bounced_addresses

## Bounces

::: email_merge_tool.read_bounces

::: email_merge_tool.Bounce

## Privacy

::: email_merge_tool.pseudonym

::: email_merge_tool.pseudonymize_file

::: email_merge_tool.erase_person

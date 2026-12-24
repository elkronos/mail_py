"""email_merge_tool: careful, reproducible mail merge for Python.

Quick start::

    from email_merge_tool import mail_merge, SMTPConfig, SMTPTransport

    report = mail_merge("invite.txt", "people.csv", sender="Lab <lab@example.org>")  # dry run
    print(report.messages[0])

The package installs a :class:`logging.NullHandler`; configure logging in your
application if you want its messages.
"""

import logging

__version__ = "0.3.0"

from ._dkim import DKIMConfig  # noqa: E402
from ._secret import Secret  # noqa: E402
from .bounces import Bounce, read_bounces  # noqa: E402
from .data import (  # noqa: E402
    DataError,
    Issue,
    is_valid_address,
    load_address_list,
    load_recipients,
    normalize_address,
    validate_recipients,
)
from .errors import EmailMergeError  # noqa: E402
from .experiment import Assignment, assign_variants, design_path, read_assignments, write_assignments  # noqa: E402
from .merge import MergeReport, Preflight, Result, Status, mail_merge, preflight, send_test  # noqa: E402
from .message import build_message, wire_bytes  # noqa: E402
from .privacy import erase_person, pseudonym, pseudonymize_file  # noqa: E402
from .sendlog import bounced_addresses, log_table, read_log, sent_addresses  # noqa: E402
from .templates import (  # noqa: E402
    RenderedMessage,
    Template,
    TemplateError,
    fill,
    header_name,
    html_to_text,
    load_template,
    parse_template,
)
from .transport import (  # noqa: E402
    PRESETS,
    SERVICE_LOGINS,
    AccountRefusedError,
    DryRunTransport,
    FatalSendError,
    PermanentSendError,
    RunStoppedError,
    SMTPConfig,
    SMTPTransport,
    Transport,
    TransportError,
    UncertainSendError,
)

logging.getLogger(__name__).addHandler(logging.NullHandler())

__all__ = [
    "__version__",
    "mail_merge",
    "MergeReport",
    "Result",
    "Status",
    "send_test",
    "preflight",
    "Preflight",
    "pseudonym",
    "pseudonymize_file",
    "erase_person",
    "Template",
    "RenderedMessage",
    "TemplateError",
    "load_template",
    "parse_template",
    "fill",
    "html_to_text",
    "header_name",
    "load_recipients",
    "validate_recipients",
    "is_valid_address",
    "load_address_list",
    "normalize_address",
    "DataError",
    "Issue",
    "assign_variants",
    "write_assignments",
    "read_assignments",
    "design_path",
    "Assignment",
    "build_message",
    "wire_bytes",
    "read_log",
    "log_table",
    "sent_addresses",
    "bounced_addresses",
    "Bounce",
    "read_bounces",
    "PRESETS",
    "SERVICE_LOGINS",
    "Secret",
    "DKIMConfig",
    "SMTPConfig",
    "SMTPTransport",
    "DryRunTransport",
    "PermanentSendError",
    "UncertainSendError",
    "FatalSendError",
    "AccountRefusedError",
    "TransportError",
    "RunStoppedError",
    "Transport",
    "EmailMergeError",
]

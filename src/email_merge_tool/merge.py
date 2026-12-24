"""The mail-merge workflow: validate everything, then (optionally) send."""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import html
import inspect
import json
import logging
import operator
import os
import re
import secrets
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.errors import MessageError
from email.message import EmailMessage, Message
from email.utils import getaddresses
from pathlib import Path
from typing import Any, Literal, NamedTuple

from ._files import write_private
from ._spreadsheet import write_table
from .data import (
    DataError,
    Issue,
    _address_list_value,
    _address_sources,
    _column_issues,
    _load_address_source,
    _load_records,
    _parse_address_list,
    _parse_mailbox,
    _parse_where,
    _row_issues,
    _valid_address_list,
    _where_keeps,
    is_valid_address,
    normalize_address,
)
from .experiment import HOLDOUT, Assignment, _check_options, _plan_arms, _record_status, _save
from .message import _build_message, _test_copy, _unsubscribe_uris, attachment_name, stamp_date, wire_bytes
from .sendlog import LOG_STATUSES, SendLog, _LogState, _scan
from .templates import (
    ADDRESS_HEADERS,
    Template,
    TemplateError,
    _brace_issues,
    _check_header_value,
    _fill_header,
    _fill_list_unsubscribe,
    _list_unsubscribe_size,
    _without_fallback,
    fill,
    header_name,
    load_template,
    placeholders,
    template_sha256,
)
from .transport import (
    _OTHERS,
    DryRunTransport,
    FatalSendError,
    PermanentSendError,
    RunStoppedError,
    StopSignal,
    Transport,
    TransportError,
    UncertainSendError,
    _asked_to_stop,
    _bounced,
    _describe_refused,
    _enhanced_status,
    _envelope,
    _pause,
    _recipient_problem,
    _text,
)

__all__ = ["mail_merge", "MergeReport", "Result", "Status", "Preflight", "preflight", "send_test"]

logger = logging.getLogger(__name__)

TemplateLike = Template | str | Path

#: Messages larger than this get a warning: many receiving servers refuse them.
LARGE_MESSAGE = 10_000_000

#: HTML parts larger than this (in bytes, before encoding) get a warning: Gmail
#: shows about the first 102 KB of the HTML and hides the rest.
LARGE_HTML = 90_000


#: Rows of a report shown in a notebook.
_HTML_ROWS = 20

#: The outcomes a :class:`Result` can have.
Status = Literal["sent", "dry_run", "failed", "bounced", "uncertain", "skipped"]


@dataclass
class Result:
    """Outcome for one recipient.

    Attributes:
        to: The recipient's address, as in the data.
        status: ``"sent"``, ``"dry_run"``, ``"failed"``, ``"skipped"``,
            ``"bounced"`` (the server refused the mailbox for good: an unknown
            user or a disabled mailbox; resume skips it), or ``"uncertain"``
            (the connection dropped after the message data went out, so the
            server may have accepted it; it is not retried, and resume skips it).
        variant: The name of the template used for this recipient, with one
            template or several.
        message_id: The message's ``Message-ID``.
        detail: Why a message failed, bounced or was skipped, or which other
            recipients were refused.
        smtp_code: The server's reply code behind a failure or bounce, such as 550.
        enhanced_status: The reply's enhanced status code (RFC 3463), such
            as ``"5.1.1"``, when the server gave one.
        id: The recipient's participant id, with ``id_field``.
    """

    to: str
    status: Status
    variant: str | None = None
    message_id: str | None = None
    detail: str = ""
    smtp_code: int | None = None
    enhanced_status: str | None = None
    id: str | None = None


@dataclass
class MergeReport:
    """Summary of a run.

    Attributes:
        results: One :class:`Result` per recipient considered.
        issues: Validation warnings (errors abort the run before sending).
        messages: The built messages in a dry run, for inspection.
        assignments: Experimental assignments, if variants were used.
        filtered: Rows that ``where`` left out of the run; they have no result.
    """

    results: list[Result] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    messages: list[EmailMessage] = field(default_factory=list)
    assignments: list[Assignment] = field(default_factory=list)
    filtered: int = 0

    def rows(self) -> list[dict[str, Any]]:
        """The results as dicts, one per recipient, for a DataFrame or your own export."""
        return [dataclasses.asdict(result) for result in self.results]

    def to_csv(self, path: str | Path) -> None:
        """Write the results as a CSV file that opens in Excel.

        A cell that a spreadsheet would run as a formula gets ``'`` in front.
        A new file is readable by its owner only.
        """
        write_table(path, [f.name for f in dataclasses.fields(Result)], self.rows())

    def to_json(self, path: str | Path | None = None) -> str:
        """The results as a JSON array, also written to ``path`` when one is given."""
        text = json.dumps(self.rows(), ensure_ascii=False, indent=2)
        if path is not None:
            write_private(Path(path), (text + "\n").encode("utf-8"))
        return text

    def _repr_html_(self) -> str:
        """Totals, warnings and the first rows, for a notebook."""
        shown = self.results[:_HTML_ROWS]
        columns = [n for n in ("to", "status", "variant", "detail") if n != "variant" or any(r.variant for r in shown)]
        head = "".join(f"<th>{name}</th>" for name in columns)
        rows = "".join(
            "<tr>" + "".join(f"<td>{html.escape(str(getattr(r, n) or ''))}</td>" for n in columns) + "</tr>"
            for r in shown
        )
        more = f"<p>{len(self.results) - len(shown)} more in .results</p>" if len(self.results) > len(shown) else ""
        notes = "".join(f"<li>{html.escape(str(issue))}</li>" for issue in self.issues)
        return (
            f"<p>{html.escape(self.summary())}</p>"
            + (f"<ul>{notes}</ul>" if notes else "")
            + f"<table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>{more}"
        )

    def count(self, status: str) -> int:
        return sum(r.status == status for r in self.results)

    @property
    def sent(self) -> int:
        return self.count("sent")

    @property
    def failed(self) -> int:
        return self.count("failed")

    @property
    def skipped(self) -> int:
        return self.count("skipped")

    @property
    def uncertain(self) -> int:
        return self.count("uncertain")

    @property
    def bounced(self) -> int:
        return self.count("bounced")

    def balance(self) -> list[tuple[tuple[str, ...], str, int]]:
        """How many recipients each arm has in each stratum, from :attr:`assignments`.

        Returns:
            ``(stratum values, arm, recipients)`` tuples, sorted; arms with
            nobody in a stratum are left out.
        """
        counts: dict[tuple[tuple[str, ...], str], int] = {}
        for a in self.assignments:
            counts[a.stratum, a.variant] = counts.get((a.stratum, a.variant), 0) + 1
        return sorted((stratum, arm, n) for (stratum, arm), n in counts.items())

    def skip_counts(self) -> dict[str, int]:
        """How many recipients were skipped for each reason (the ``detail``), in the order first seen.

        For example ``{"excluded (optouts.txt)": 12, "already in the send log": 3}``.
        """
        counts: dict[str, int] = {}
        for result in self.results:
            if result.status == "skipped":
                counts[result.detail] = counts.get(result.detail, 0) + 1
        return counts

    def summary(self) -> str:
        statuses = ("sent", "dry_run", "failed", "bounced", "uncertain", "skipped")
        parts = [f"{s}: {self.count(s)}" for s in statuses if self.count(s)]
        return ", ".join(parts) or "nothing to do"


@dataclass
class Preflight:
    """What :func:`preflight` found.

    Attributes:
        issues: Every error, then every warning.
        report: The dry run's report with the messages, or None when there
            are errors.
    """

    issues: list[Issue]
    report: MergeReport | None = None

    @property
    def ok(self) -> bool:
        """Whether a real run would start."""
        return self.report is not None

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "warning"]


def preflight(templates: TemplateLike | Sequence[TemplateLike], recipients: Any, **options: Any) -> Preflight:
    """Check a mailing without sending it, and return the problems instead of raising them.

    It is a dry run of :func:`mail_merge` with the same arguments, for a form
    or a scheduled check that shows problems to a person::

        check = preflight("invite.txt", "people.csv", sender=me)
        if not check.ok:
            for issue in check.errors:
                print(issue)

    Like a dry run, it writes ``assignments_path`` when that is given.
    Settings that contradict each other still raise :class:`ValueError`.

    Args:
        templates: As for :func:`mail_merge`.
        recipients: As for :func:`mail_merge`.
        options: Its other arguments, except ``dry_run`` and ``transport``.
    """
    refused = options.keys() & {"dry_run", "transport"}
    if refused:
        raise TypeError(f"preflight() takes no {' or '.join(sorted(refused))}: it never sends")
    try:
        report = mail_merge(templates, recipients, **options)
    except DataError as exc:
        return Preflight([*(exc.issues or [Issue(None, "error", str(exc))]), *exc.warnings])
    except TemplateError as exc:
        return Preflight([Issue(None, "error", str(exc), where="template")])
    return Preflight(list(report.issues), report)


def send_test(report: MergeReport, transport: Transport, recipients: str | Sequence[str]) -> list[Result]:
    """Send the first message of each variant to yourself before the real run.

    The messages are those of a dry run. Each copy goes to the test
    addresses only: ``Cc`` and ``Bcc`` are removed, ``[TEST]`` is put in
    front of the subject, and the ``List-Unsubscribe`` headers are left out,
    since they would unsubscribe the person the message was made for. Links
    in the body are that person's. Nothing is written to a send log::

        preview = mail_merge("invite.txt", "people.csv", sender=me)
        send_test(preview, SMTPTransport(config), "me@example.org")

    Args:
        report: The report of a dry run.
        transport: What sends the messages.
        recipients: The address, or addresses, to send to.

    Returns:
        A :class:`Result` for each message and address.

    Raises:
        DataError: a test address is not valid, or the report has no messages.
        FatalSendError: the server could not be used.
    """
    addresses = [recipients] if isinstance(recipients, str) else list(recipients)
    bad = [a for a in addresses if not is_valid_address(a)]
    if bad or not addresses:
        raise DataError(f"invalid test address: {', '.join(map(repr, bad)) or 'none given'}")
    ready = [r for r in report.results if r.status == "dry_run"]
    first: dict[str | None, EmailMessage] = {}
    for result, message in zip(ready, report.messages, strict=False):
        first.setdefault(result.variant, message)
    if not first:
        raise DataError("no message to test: the report has none, so pass the report of a dry run")
    results: list[Result] = []
    transport.open()
    try:
        for variant, message in first.items():
            for address in addresses:
                copied = _test_copy(message, address)
                result = Result(address, "sent", variant=variant, message_id=str(copied["Message-ID"]))
                try:
                    refused = transport.send(copied)
                    if isinstance(refused, Mapping) and refused:
                        result.status, result.detail = "failed", f"refused: {refused}"
                except UncertainSendError as exc:
                    result.status, result.detail = "uncertain", str(exc)
                except PermanentSendError as exc:
                    result.status, result.detail = "failed", str(exc)
                results.append(result)
    finally:
        transport.close()
    return results


def _as_templates(templates: TemplateLike | Sequence[TemplateLike] | Mapping[str, TemplateLike]) -> dict[str, Template]:
    items: list[tuple[str | None, TemplateLike]]
    if isinstance(templates, Mapping):
        items = [(name, t) for name, t in templates.items()]
    elif isinstance(templates, (Template, str, Path)):
        items = [(None, templates)]
    else:
        items = [(None, t) for t in templates]
    result: dict[str, Template] = {}
    for name, item in items:
        tpl = item if isinstance(item, Template) else load_template(item)
        if name is not None and tpl.name != name:
            tpl = dataclasses.replace(tpl, name=name)
        if tpl.name in result:
            raise TemplateError(
                f"two templates are named {tpl.name!r}; name them with -t NAME=FILE or load_template(..., name=...)"
            )
        result[tpl.name] = tpl
    if not result:
        raise TemplateError("no templates given")
    return result


def mail_merge(
    templates: TemplateLike | Sequence[TemplateLike] | Mapping[str, TemplateLike],
    recipients: object,
    *,
    sender: str | None = None,
    envelope_from: str | None = None,
    transport: Transport | None = None,
    dry_run: bool = True,
    to_field: str = "email",
    seed: int | str | None = None,
    strata: str | Sequence[str] | None = None,
    weights: Sequence[float | str] | None = None,
    variant_field: str | None = None,
    assignments_path: str | Path | None = None,
    variants_from: str | Path | None = None,
    variant_map: Mapping[str, str] | None = None,
    exclude_before_assignment: bool = False,
    cluster_field: str | None = None,
    id_field: str | None = None,
    holdout_weight: float | str | None = None,
    exclude: object = None,
    exclude_field: str | None = None,
    exclude_statuses: Collection[str] | None = None,
    include: object = None,
    strict_exclude: bool = False,
    where: str | Sequence[str] | Callable[[Mapping[str, str]], object] | None = None,
    log_path: str | Path | None = None,
    resume: bool = False,
    retry_bounced: bool = False,
    limit: int | None = None,
    daily_limit: int | None = None,
    min_interval: float = 0.0,
    list_unsubscribe: str | None = None,
    one_click_unsubscribe: bool = False,
    extra_headers: Mapping[str, str] | None = None,
    allow_literal_braces: bool = False,
    allow_duplicates: bool = False,
    attachments: Sequence[str | Path] = (),
    attachment_field: str | None = None,
    attachment_root: str | Path | None = None,
    max_message_size: int | None = 25_000_000,
    output_dir: str | Path | None = None,
    progress: Callable[[Result], None] | None = None,
    max_consecutive_failures: int = 5,
    should_stop: StopSignal | None = None,
) -> MergeReport:
    """Validate recipients against the template(s) and send one message each.

    **Nothing is sent unless** ``dry_run=False`` **and a transport is given.**
    Every recipient is validated before the first message goes out, so a bad
    row 900 cannot leave you having emailed rows 1-899 and not knowing what to
    do next. Rows this run skips (excluded, or recorded in the send log on
    resume) are only checked for duplicate addresses, so a deleted attachment
    of someone sent yesterday does not stop today's run.

    Args:
        templates: A :class:`Template`, a template file path, or several of
            them (list or ``{name: template}``). With more than one template
            each recipient receives exactly one, chosen by random assignment
            (``seed`` required) or by ``variant_field``.
        recipients: CSV/JSON path, its contents as bytes or an open file
            (an upload), list of dicts, or pandas DataFrame (see
            :func:`load_recipients`). An open file is read once: to preview
            and then send, load it with :func:`load_recipients` and pass the
            list to both calls.
        sender: From address (``"Name <addr>"``). Required unless every
            template sets ``From:``.
        envelope_from: Envelope sender (SMTP ``MAIL FROM``, which becomes
            the ``Return-Path``), the address bounces go to, when it should
            differ from ``Sender`` or ``From``. Placeholders are allowed, as
            in ``"bounces+{id}@example.org"``, and each filled-in value must
            be one valid address. Needs a transport whose ``send`` takes
            ``envelope_from``, as :class:`SMTPTransport`'s does.
        transport: e.g. ``SMTPTransport(SMTPConfig.from_service("gmail", user, pw))``,
            or your own; see :class:`Transport`. It is used only with
            ``dry_run=False``, and a warning says so otherwise. A transport
            whose ``delivers`` attribute is false, such as
            :class:`DryRunTransport`, makes the run a dry run either way.
        dry_run: Build and validate all messages without sending (default).
        to_field: Column holding each recipient's address.
        seed: Random seed for assigning variants (an integer or text). Record
            it with your results. It needs at least two templates.
        strata: Column(s) to stratify (block) the random assignment on.
        weights: Relative allocation to each template, in their order, e.g.
            ``[2, 1]`` or ``["1/3", "2/3"]``; only the ratio matters.
        variant_field: Column naming the template for each row, if you did the
            assignment yourself (mutually exclusive with ``seed``).
        assignments_path: The assignment table (CSV), with its design record
            next to it (see :func:`design_path`). If it exists, its arms are
            kept: its seed, arms, weights and strata must match this run's,
            and units not in it are randomized as a new block and added. It is
            written once validation has passed, on dry runs too.
        variants_from: Take each row's arm from this assignment table instead
            of randomizing, as for a reminder to an experiment's arms. The
            table is only read. Every row must be in it.
        variant_map: With ``variants_from``, the template each arm of the table
            gets in this run, e.g. ``{"control": "reminder_a", "personal":
            "reminder_b"}``; ``""`` sends that arm nothing. It must name every
            arm of the table. Without it, each arm must be a template's name.
        exclude_before_assignment: With ``seed``, leave people whose every
            address is in ``exclude`` out of the random assignment and the
            table, as for an eligibility screen. By default they are assigned
            and recorded as ``excluded`` when a send skips them.
        cluster_field: With ``seed``, a column naming each row's cluster (a
            team, a household, a class): every row of a cluster gets the same
            arm, and the arms are balanced by clusters. The table gets a
            ``cluster`` column.
        id_field: A column with a participant id. With ``seed`` it is the unit
            instead of the address (rows with one id get one arm), and the
            table holds ids instead of addresses. In every run the id is in
            each log record and in :attr:`Result.id`.
        holdout_weight: With ``seed``, add a no-contact arm named
            ``"holdout"`` with this weight next to the templates' (``1`` for
            an equal share). Its people are validated, assigned and recorded
            in the table, and are never sent anything: they are skipped with
            "holdout: the no-contact arm" and do not count toward ``limit``.
            With it, ``seed`` works with a single template.
        exclude: Addresses to skip (e.g. people who already responded and
            people who opted out): a ``.txt``/``.csv``/``.json`` file, a
            ``.jsonl`` send log (the addresses it records as ``sent`` or
            ``uncertain``, or ``exclude_statuses``), a DataFrame, or a list
            of them, of addresses or of records. Every list applies, and
            each skipped row names the list that excluded it (``excluded
            (optouts.txt)``). Every entry must be a valid address; see
            :func:`load_address_list`.
        exclude_field: The address column of ``exclude`` and ``include``
            files and DataFrames, when it is not ``to_field``. By default
            that column is used, or one with the same name in other letter
            case, or the only column.
        exclude_statuses: The log statuses a ``.jsonl`` send log in
            ``exclude`` contributes: any of ``"sent"``, ``"uncertain"``,
            ``"failed"`` and ``"bounced"``, e.g. ``{"bounced"}`` to skip the
            addresses that bounced in another mailing. The default is
            ``sent`` and ``uncertain``. A message whose outcome was never
            logged counts as ``uncertain``.
        strict_exclude: Make an excluded address in a row's ``Cc`` or
            ``Bcc`` a validation error for that row. By default it is left
            out of the header, and of the recipients, with a warning naming
            the row.
        include: Send only to these addresses, as for a reminder to the
            people an earlier wave reached: the same kinds of sources as
            ``exclude``. A send log contributes the addresses it records as
            ``sent`` or ``uncertain``. Other rows are skipped as ``not in the
            earlier wave``.
        where: Send only to the rows that match, e.g. ``"consent=express"``,
            or several conditions that must all hold. ``COLUMN=VALUE``
            matches a cell equal to VALUE, ignoring letter case and
            surrounding spaces (a missing cell is empty), and
            ``COLUMN!=VALUE`` the other rows. A function instead gets each
            row as a dict and keeps it when it returns true. Rows left out
            get no result, are counted in :attr:`MergeReport.filtered`, and
            are not validated or randomized, except that every address must
            still be unique. Each condition's column values and how many
            rows each kept or left out are listed as a warning. Use the same
            ``where`` on every run of a mailing, ``resume`` included.
        log_path: JSON Lines send log (audit trail; required for ``resume``).
            If the file already records sent messages, ``resume=True`` is
            required, so running the same command twice cannot email
            everyone twice. Sending without a log adds a warning to the
            report, since a run that stops part-way cannot be resumed.
        resume: Skip recipients the log already records as ``sent`` (or
            ``uncertain``), and addresses it records as ``bounced``.
        retry_bounced: With ``resume``, send again to addresses the log
            records as ``bounced`` (for example after fixing a mail server).
        limit: Attempt at most this many messages this run (e.g. a daily
            quota); failed, bounced and uncertain ones count, so a run never
            tries more than ``limit`` messages.
        daily_limit: Send to at most this many recipients in any 24 hours,
            counted from the send log (``To``, ``Cc`` and ``Bcc`` of every
            ``sent`` and ``uncertain`` message in the last 24 hours, this
            run's included). Rows that do not fit are skipped (``daily limit
            reached``) for a later run. Needs ``log_path``; it counts that
            log only.
        min_interval: Seconds to wait between send attempts, failed ones
            included (rate limiting).
        list_unsubscribe: ``List-Unsubscribe`` header value: one or more
            ``<URI>`` separated by commas, each an ``https:``, ``http:`` or
            ``mailto:`` URI. It may contain placeholders, e.g.
            ``"<https://example.org/unsub?id={id}>"``; their values are
            percent-encoded, except a placeholder right after ``<``, which
            holds the URL itself (``"<{unsubscribe_url}>"``).
        one_click_unsubscribe: Add the RFC 8058 one-click header too.
        extra_headers: More headers for every message, e.g.
            ``{"Feedback-ID": "{campaign}:lab", "X-Campaign": "spring"}``;
            values may contain placeholders. The names a template may set
            are allowed (see :func:`header_name`), except ``Subject`` and
            ``From``. A header may not be set both here and in a template.
        allow_literal_braces: Send brace text such as ``{ name }`` or
            ``{{name}}`` as written. By default, brace text that matches a
            column but is not a placeholder, such as ``{ first_name }`` or
            ``{First Name}``, stops the run, and ``{{first_name}}`` and Jinja
            ``{% ... %}`` get a warning (see :meth:`Template.lint`).
        allow_duplicates: Permit the same address on more than one row.
        attachments: Files attached to every message.
        attachment_field: Column with per-recipient file path(s), separated
            by ``;`` (e.g. a personalised certificate). Paths may contain
            placeholders. They are read from ``attachment_root``, and a path
            that leads out of it is an error.
        attachment_root: Folder of the files ``attachment_field`` names. The
            default is the folder of the recipient file, or the working
            directory for an upload (bytes or an open file). For records
            built in Python the default is no such limit, and relative paths
            start at the working directory.
        max_message_size: The largest message allowed, in bytes, measured as
            sent (attachments grow by about a third when encoded). A larger
            message fails validation for its row, naming its attachments.
            The default, 25 MB, is a common provider limit; ``None`` or ``0``
            turns the check off. Many receiving servers set lower limits, so
            messages over 10 MB get a warning. Once connected, the server's
            own SIZE limit (from EHLO) is checked too, before the first send.
        output_dir: In a dry run, also write each message as a ``.eml`` file
            here (or pass ``transport=DryRunTransport(output_dir)``, not both).
        progress: Called with each :class:`Result` as it is produced.
        max_consecutive_failures: Stop the run with :class:`FatalSendError`
            after this many failed messages in a row (default 5; ``0`` never
            stops). Failures that name a bad address or mailbox (enhanced
            status codes X.1.1, X.1.2, X.1.3, X.1.6, X.1.10, X.2.1 and X.2.2,
            such as 5.1.1 for an unknown user, or a plain ``550 User
            unknown``) do not count, and a sent message starts the count
            again. Many
            failures in a row usually mean a problem with the account or
            the server, which every remaining message would meet too.
        should_stop: A ``threading.Event``, or a function that returns true,
            to stop the run between two messages with
            :class:`RunStoppedError`. The message being sent finishes and is
            logged first, and a wait between messages or retries ends early.
            Set the event from another thread, such as a web request or a
            notebook button.

    Returns:
        A :class:`MergeReport`.

    Raises:
        DataError: validation found errors (see ``exc.issues``), or the send
            log already records sent messages and ``resume`` is false;
            nothing was sent.
        FatalSendError: the connection or login failed, reconnecting
            failed through every retry, the server refused the account
            (:class:`AccountRefusedError`, e.g. a daily quota), or
            ``max_consecutive_failures`` messages failed in a row. The message
            being sent when that happened is logged as ``failed``. The
            exception's ``report`` attribute holds the :class:`MergeReport`
            up to the stop, so the results so far are known with or without
            a log. Re-run with ``resume=True`` to continue.
        TransportError: the transport raised another exception (the
            original is ``__cause__``). It is a :class:`FatalSendError` with
            ``report`` too; the message being sent is logged ``uncertain``.
        RunStoppedError: ``should_stop`` asked the run to stop. It is a
            :class:`FatalSendError` with ``report``; resume continues.
    """
    seed = _coerce_seed(seed)
    statuses = _log_statuses(exclude_statuses, exclude)
    conditions = _where_conditions(where)
    if exclude_field is not None and (not exclude_field.strip() or (exclude is None and include is None)):
        raise ValueError(
            "exclude_field (--exclude-field) names the address column of exclude= or include= lists; "
            + ("it is empty" if not exclude_field.strip() else "pass one of them")
        )
    tpls = _as_templates(templates)
    _check_options(
        len(tpls),
        seed=seed,
        strata=strata,
        weights=weights,
        variant_field=variant_field,
        assignments_path=assignments_path,
        variants_from=variants_from,
        variant_map=variant_map,
        exclude_before_assignment=exclude_before_assignment,
        exclude=exclude,
        cluster_field=cluster_field,
        holdout_weight=holdout_weight,
        template_names=list(tpls),
    )
    loaded = _load_records(recipients)
    records: list[dict[str, str]] = loaded
    if isinstance(attachments, (str, Path)):
        attachments = [attachments]
    root = Path(attachment_root) if attachment_root is not None else loaded.folder
    if root is not None and attachment_root is not None and not root.is_dir():
        raise ValueError(f"attachment_root (--attachment-root) is not a folder: {attachment_root}")
    if resume and log_path is None:
        raise ValueError("resume=True needs log_path")
    if retry_bounced and not resume:
        raise ValueError("retry_bounced=True needs resume=True: only a resumed run skips bounced addresses")
    if not dry_run and transport is None:
        raise ValueError("dry_run=False needs a transport (e.g. SMTPTransport)")
    previewer = transport is not None and not getattr(transport, "delivers", True)
    if previewer and output_dir is not None:
        raise ValueError("pass output_dir= or a DryRunTransport, not both: each says where the dry run writes")
    dry_run = dry_run or previewer
    if envelope_from and not dry_run and transport is not None and not _takes_envelope_from(transport):
        raise ValueError(
            f"envelope_from needs a transport whose send() takes envelope_from, and {type(transport).__name__}'s "
            "does not (SMTPTransport's does)"
        )
    if limit is not None and limit < 0:
        raise ValueError("limit must be >= 0")
    if daily_limit is not None and daily_limit < 0:
        raise ValueError("daily_limit must be >= 0")
    if daily_limit is not None and log_path is None:
        raise ValueError("daily_limit needs log_path: the log is where the last 24 hours are counted")
    if not 0 <= min_interval < float("inf"):
        raise ValueError(f"min_interval must be a number of seconds, 0 or more, not {min_interval!r}")
    if max_consecutive_failures < 0:
        raise ValueError("max_consecutive_failures must be >= 0 (0 turns the check off)")
    if max_message_size is not None and max_message_size < 0:
        raise ValueError("max_message_size must be >= 0 (0 or None turns the check off)")

    extra = _extra_headers(extra_headers or {}, tpls)
    fields: set[str] = set().union(*(t.fields for t in tpls.values()), *(placeholders(v) for v in extra.values()))
    bare: set[str] = set().union(
        *(t._fields_without_fallback for t in tpls.values()), *(_without_fallback(v) for v in extra.values())
    )
    if list_unsubscribe:
        fields |= placeholders(list_unsubscribe)
        bare |= _without_fallback(list_unsubscribe)
    if envelope_from:
        fields |= placeholders(envelope_from)
        bare |= _without_fallback(envelope_from)
    optional = fields - bare  # every use has a fallback, so an empty value is expected
    if strata:
        fields |= {strata} if isinstance(strata, str) else set(strata)
    if variant_field:
        fields.add(variant_field)
    if attachment_field:
        fields.add(attachment_field)
    fields |= {c for c in (id_field, cluster_field) if c}
    optional -= {variant_field, attachment_field, id_field, cluster_field}
    optional -= {*([strata] if isinstance(strata, str) else strata or [])}
    load_issues = [Issue(None, "warning", note) for note in loaded.notes]
    found_field = _address_field(records, to_field)
    if found_field != to_field:
        load_issues.append(Issue(None, "warning", f"addresses read from column {found_field!r}"))
        to_field = found_field
    issues = load_issues + _column_issues(records, fields, to_field)
    keys = {normalize_address(r.get(to_field) or "") for r in records}
    kept = list(range(len(records)))  # the records `where` keeps, by index
    if where is not None and not any(i.severity == "error" for i in issues):
        kept, where_issues = _apply_where(records, where, conditions)
        issues += where_issues
    left_out = {index: _LEFT_OUT for index in range(len(records))}
    for index in kept:
        del left_out[index]
    skip: dict[str, str] = {}  # excluded address -> the label of the first list holding it
    sources: dict[str, set[str]] = {}
    source_issues: list[Issue] = []
    list_field = exclude_field or to_field
    if exclude is not None:
        sources, source_issues = _load_sources(exclude, "exclude", list_field, statuses)
        for label, found in sources.items():
            for key in found:
                skip.setdefault(key, label)
    wave: set[str] | None = None  # with include: the addresses to send to
    waves: dict[str, set[str]] = {}
    if include is not None:
        waves, include_issues = _load_sources(include, "include", list_field)
        wave = set().union(*waves.values())
        if not any(i.severity == "error" for i in include_issues):
            include_issues += _include_issues(waves, keys)
        source_issues += include_issues
    wave_label = ", ".join(waves)
    already: Mapping[str, set[str | None]] = {}  # logged address -> the row keys it was sent for
    orphaned: set[str] = set()  # in `already` only through a 'sending' record without an outcome
    bounced: set[str] = set()  # resume skips these too, unless retry_bounced
    log_issues: list[Issue] = []
    if log_path is not None:
        state, log_issues = _check_send_log(Path(log_path), resume, retry_bounced, keys)
        if resume:
            already, orphaned = state.delivered, state.orphaned
            log_issues += _template_changes(state.last_run, tpls, Path(log_path))
        if resume and not retry_bounced:
            bounced = state.bounced

    # Plan before validating rows: a row this run will not send (excluded, or
    # sent by an earlier run) cannot stop it, as a deleted attachment of a
    # message sent yesterday would.
    row_keys = _row_keys(records)
    rows = [
        _Planned(index + 1, records[index], to, normalize_address(to), None, None, None, 0, row_key=row_keys[index])
        for index in kept
        for to in [str(records[index].get(to_field) or "").strip()]
    ]
    plan_issues: list[Issue] = []
    if not any(i.severity == "error" for i in issues):  # the address and placeholder columns exist
        rows, plan_issues = _plan(
            rows,
            skip=skip,
            include=wave,
            include_label=wave_label,
            already=already,
            orphaned=orphaned,
            bounced=bounced,
            allow_duplicates=allow_duplicates,
        )
        reasons: dict[int, str | None] = {**left_out, **{p.row - 1: p.reason for p in rows}}
        issues += _row_issues(
            records,
            fields,
            to_field=to_field,
            allow_duplicates=allow_duplicates,
            optional_fields=optional,
            skipped=[reasons[index] for index in range(len(records))],
        )
        if allow_duplicates and left_out:
            plan_issues += _left_out_but_sent(rows, records, left_out, to_field)
    issues[:0] = [i for i in source_issues if i.severity == "error"]
    issues += [i for i in source_issues if i.severity != "error"]
    issues[:0] = [i for i in log_issues if i.severity == "error"]
    issues += [i for i in log_issues if i.severity != "error"]
    if sender and not is_valid_address(sender):
        issues.insert(0, Issue(None, "error", f"invalid sender address {sender!r}"))
    if dry_run and transport is not None and not previewer:
        issues.append(
            Issue(
                None,
                "warning",
                f"{type(transport).__name__} is not used: this is a dry run (dry_run=True is the default), "
                "so nothing is sent; pass dry_run=False to send",
                where="transport",
            )
        )
    if not dry_run and log_path is None:
        issues.append(
            Issue(
                None,
                "warning",
                "sending without a log: a run that stops part-way cannot be resumed, and only the "
                "report (exc.report on an error) says who was sent the message; pass log_path= (--log)",
                where="send log",
            )
        )
    if not sender and any("From" not in t.headers for t in tpls.values()):
        issues.insert(
            0, Issue(None, "error", "no sender: pass sender= (--from) or add a 'From:' header to the template")
        )
    for tpl in tpls.values():
        if sender and tpl.headers.get("From", sender) != sender:
            note = f"its From: {tpl.headers['From']!r} replaces the sender given (--from), {sender!r}"
            issues.append(Issue(None, "warning", note, where=f"template {tpl.name!r}"))
        issues.extend(tpl.lint(records, allow_literal_braces=allow_literal_braces))
    if not allow_literal_braces:
        columns = set().union(*(record.keys() for record in records))
        for value in extra.values():
            issues += _brace_issues(value, columns, "extra_headers")
        issues += _brace_issues(list_unsubscribe, columns, "list_unsubscribe")
        issues += _brace_issues(envelope_from, columns, "envelope_from")
    unsubscribe_size = 0
    if list_unsubscribe:
        try:
            unsubscribe_size = _list_unsubscribe_size(list_unsubscribe)
        except TemplateError as exc:
            issues.insert(0, Issue(None, "error", str(exc), where="list_unsubscribe"))
    for path in attachments:
        if not Path(path).is_file():
            issues.append(Issue(None, "error", f"attachment not found: {path}"))
    shared_names = [attachment_name(p) for p in attachments]
    clash = _repeated_name(shared_names, 0)
    if clash:
        issues.append(Issue(None, "warning", _clash_note(clash), where="attachments"))

    issues = [_with_line(i, loaded.lines) for i in issues]

    # Render every message this run sends now, so template problems surface before sending.
    report = MergeReport(issues=[i for i in issues if i.severity == "warning"])
    errors = [i for i in issues if i.severity == "error"]
    if errors:
        raise DataError(_describe(errors), errors, report.issues)
    for issue in report.issues:  # so a caller of the API sees them before anything is sent
        logger.warning("%s", issue)

    chosen = [records[index] for index in kept]  # the rows `where` keeps: only they are randomized
    arms = _plan_arms(
        chosen,
        tpls,
        to_field=to_field,
        seed=seed,
        strata=strata,
        weights=weights,
        variant_field=variant_field,
        assignments_path=assignments_path,
        variants_from=variants_from,
        variant_map=variant_map,
        excluded=skip,
        exclude_before_assignment=exclude_before_assignment,
        id_field=id_field,
        cluster_field=cluster_field,
        holdout_weight=holdout_weight,
    )
    labelled = len(tpls) > 1 or seed is not None or variant_field is not None or variants_from is not None
    if resume and log_path is not None and labelled:  # with one plain template, a renamed file is no new arm
        arms.issues += _arm_changes(chosen, arms.labels, state.latest_delivered, to_field)
    arms.issues = [i if i.row is None else dataclasses.replace(i, row=kept[i.row - 1] + 1) for i in arms.issues]
    arms.issues = [_with_line(i, loaded.lines) for i in arms.issues]
    errors = [i for i in arms.issues if i.severity == "error"]
    if errors:
        others = [i for i in arms.issues if i.severity != "error"]
        raise DataError(_describe(errors), errors, report.issues + others)
    for issue in arms.issues:
        logger.warning("%s", issue)
    report.issues += arms.issues
    report.assignments = arms.assignments
    report.filtered = len(records) - len(kept)
    ids = {kept[index] + 1: pid for index, pid in enumerate(arms.ids)}  # data row -> id_field value

    writes_eml = dry_run and (previewer or output_dir is not None)
    parts: dict[Path, Message] = {}  # attachments by path: encoded once, and shared by the messages
    copied: set[str] = set()  # excluded addresses found in a Cc or Bcc and left out
    large: list[tuple[int, int]] = []  # (row, size) of messages over LARGE_MESSAGE
    large_html: list[tuple[int, int]] = []  # (row, size) of HTML parts over LARGE_HTML
    row_warnings: list[Issue] = []
    for index, (p, variant) in enumerate(zip(rows, arms.arms, strict=True)):
        row, record = p.row, p.record
        if p.reason is not None or variant not in tpls:  # no message for this row in this run: not rendered
            rows[index] = p._replace(variant=variant, reason=_arm_reason(p.reason, arms.reasons[index], variant))
            continue
        try:
            rendered = tpls[variant].render(record, to_field=to_field)
            if extra:
                filled = {name: _fill_header(name, value, record) for name, value in extra.items()}
                for name, value in filled.items():
                    _check_header_value(name, value)
                rendered = dataclasses.replace(rendered, headers={**rendered.headers, **filled})
            listed: dict[str, str] = {}  # Reply-To, Cc and Bcc as comma-separated lists
            for name in ADDRESS_HEADERS:
                value = rendered.headers.get(name, "")
                if value and name in _LIST_HEADERS:
                    fixed, problem = _address_list_value(value)
                    if fixed is None:
                        raise TemplateError(f"invalid address in {name}: {value!r}: {problem}")
                    listed[name] = fixed
                elif value and not _valid_address_list(value):
                    raise TemplateError(f"invalid address in {name}: {value!r}")
            for name in ("Cc", "Bcc"):
                if name in listed and skip:
                    listed[name], dropped = _without_excluded(name, listed[name], skip, strict_exclude)
                    for address, label in dropped:
                        note = f"{name}: left out {address}, which is excluded ({label})"
                        row_warnings.append(Issue(row, "warning", note))
                        copied |= {normalize_address(address)}
            if any(listed[name] != rendered.headers[name] for name in listed):
                headers = {**rendered.headers, **listed}
                rendered = dataclasses.replace(rendered, headers={k: v for k, v in headers.items() if v})
            unsub = _fill_list_unsubscribe(list_unsubscribe, record) if list_unsubscribe else None
            if unsub is not None:
                _check_header_value("List-Unsubscribe", unsub)
                uri_count = len(_unsubscribe_uris(unsub))
                if uri_count != unsubscribe_size:
                    raise TemplateError(
                        f"List-Unsubscribe {unsub!r} has {uri_count} URIs, and list_unsubscribe "
                        f"has {unsubscribe_size}: a value must not add a URI"
                    )
            envelope = _envelope_sender(fill(envelope_from, record)) if envelope_from else None
            files = [Path(p) for p in attachments]
            if attachment_field:
                named = [fill(p.strip(), record) for p in record[attachment_field].split(";") if p.strip()]
                files += [_attachment_path(name, root) if root is not None else Path(name) for name in named]
            missing = [str(p) for p in files if not p.is_file()]
            if missing:
                raise TemplateError(f"attachment not found: {', '.join(missing)}")
            clash = _repeated_name(
                shared_names + [attachment_name(p) for p in files[len(attachments) :]], len(attachments)
            )
            if clash:
                row_warnings.append(Issue(row, "warning", _clash_note(clash)))
            message = _build_message(
                rendered,
                sender=sender or "",
                list_unsubscribe=unsub,
                one_click_unsubscribe=one_click_unsubscribe,
                attachments=files,
                parts=parts,
            )
            if skip:  # what the transport will send to, after the excluded Cc and Bcc were left out
                reached = [a for a in _envelope(message)[1] if normalize_address(a) in skip]
                if reached:
                    label = skip[normalize_address(reached[0])]
                    raise TemplateError(f"the message would reach {reached[0]}, which is excluded ({label})")
            size = _check_writable(message, keep_bcc=writes_eml)
            if max_message_size and size > max_message_size:
                raise TemplateError(_too_large(size, max_message_size, files))
            if size > LARGE_MESSAGE:
                large.append((row, size))
            if rendered.html is not None and len(rendered.html.encode("utf-8")) > LARGE_HTML:
                large_html.append((row, len(rendered.html.encode("utf-8"))))
        except MessageError as exc:
            errors.append(Issue(row, "error", f"the message cannot be written: {exc}"))
            continue
        except (TemplateError, ValueError, OSError) as exc:
            errors.append(Issue(row, "error", str(exc)))
            continue
        rows[index] = p._replace(
            to=rendered.to,
            key=normalize_address(rendered.to),
            variant=variant,
            message=message,
            size=size,
            envelope=envelope,
            cc=_header_addresses(message, "Cc"),
            bcc=_header_addresses(message, "Bcc"),
        )
    if errors:
        errors = [_with_line(i, loaded.lines) for i in errors]
        others = [_with_line(i, loaded.lines) for i in row_warnings]
        raise DataError(_describe(errors), errors, report.issues + others)
    row_warnings = [_with_line(i, loaded.lines) for i in row_warnings]
    if large:
        row, size = max(large, key=lambda item: item[1])
        note = (
            f"{len(large)} message(s) are over {_mb(LARGE_MESSAGE)} (the largest, row {row}, is {_mb(size)}); "
            "many receiving servers refuse messages that size, so consider linking to large files"
        )
        row_warnings.insert(0, Issue(None, "warning", note, where="message size"))
    if large_html:
        row, size = max(large_html, key=lambda item: item[1])
        note = (
            f"{len(large_html)} message(s) have an HTML part over {LARGE_HTML // 1000} KB (the largest, row {row}, "
            f"is {size / 1000:.0f} KB); Gmail shows about the first 102 KB and hides the rest, a footer "
            "unsubscribe link included"
        )
        row_warnings.insert(0, Issue(None, "warning", note, where="message size"))
    if exclude is not None:  # after rendering, so a list that matches only a Cc or Bcc is not "unused"
        row_warnings += _source_warnings(sources, keys | copied, "exclude")
    for issue in row_warnings:
        logger.warning("%s", issue)
    report.issues += row_warnings

    used = _used_today(state) if daily_limit is not None else 0
    planned, _ = _plan(
        rows,
        skip=skip,
        include=wave,
        include_label=wave_label,
        already=already,
        orphaned=orphaned,
        bounced=bounced,
        allow_duplicates=allow_duplicates,
        limit=limit,
        daily_left=None if daily_limit is None else max(daily_limit - used, 0),
    )
    waiting = sum(p.reason == DAILY for p in planned)
    if daily_limit is not None and waiting:
        note = (
            f"{used} of {daily_limit} recipients used in the last 24 hours; {max(daily_limit - used, 0)} left, "
            f"so {waiting} message(s) wait for a later run (counts this log only)"
        )
        plan_issues.append(Issue(None, "warning", note, where="daily limit"))
    for issue in plan_issues:
        logger.warning("%s", issue)
    report.issues += plan_issues
    if resume and log_path is not None:
        again = _repeat_issue(planned, state.accepted_before)
        if again is not None:
            logger.warning("%s", again)
            report.issues.append(again)

    log: SendLog | None = None
    if log_path is not None and not dry_run:
        # Hold the log for the whole run, and read it again under the lock:
        # another run may have sent and logged since validation.
        log = SendLog(log_path)
        try:
            log.lock()  # also repairs a last line a crash cut short
            state = _scan(log_path)
        except BaseException:
            log.close()
            raise
        current = set(state.delivered)
        if current and not resume:
            log.close()
            issue = _reuse_issue(Path(log_path), current)
            raise DataError(_describe([issue]), [issue])
        if resume:
            already, orphaned = state.delivered, state.orphaned
            bounced = set() if retry_bounced else state.bounced
        if resume or daily_limit is not None:
            used = _used_today(state) if daily_limit is not None else 0
            planned, _ = _plan(
                rows,
                skip=skip,
                include=wave,
                include_label=wave_label,
                already=already,
                orphaned=orphaned,
                bounced=bounced,
                allow_duplicates=allow_duplicates,
                limit=limit,
                daily_left=None if daily_limit is None else max(daily_limit - used, 0),
            )
    try:  # after validation and the log checks, so a refused run leaves no table behind
        _save(arms.table)
    except OSError as exc:
        if log is not None:
            log.close()
        issue = Issue(None, "error", f"cannot write {exc.filename or assignments_path}: {exc}", where="assignments")
        raise DataError(_describe([issue]), [issue]) from exc
    except BaseException:
        if log is not None:
            log.close()
        raise

    now = [p for p in planned if p.reason is None]
    later = [p for p in planned if p.reason in (LIMITED, DAILY)]  # left for a later run
    if not dry_run and not now:  # nothing to send: no connection, and nothing written to the log
        if log is not None:
            log.close()
        for p in planned:
            result = Result(p.to, "skipped", _label(p), detail=p.reason or LIMITED, id=ids.get(p.row))
            report.results.append(result)
            if progress is not None:
                progress(result)
        _record_status(arms.table, report.results, log_path)
        return report

    active: Transport = DryRunTransport(output_dir)
    if transport is not None and (previewer or not dry_run):
        active = transport
    run_id: str | None = None
    if log is not None:
        run_id = secrets.token_hex(8)
        header = _run_header(
            run_id,
            tpls,
            recipients,
            records,
            set(skip) if exclude is not None else None,
            sender=sender,
            envelope_from=envelope_from,
            transport=active,
            options={
                "to_field": to_field,
                "seed": seed,
                "strata": strata,
                "weights": weights,
                "variant_field": variant_field,
                "variants_from": None if variants_from is None else str(variants_from),
                "variant_map": None if variant_map is None else dict(variant_map),
                "exclude_before_assignment": exclude_before_assignment,
                "cluster_field": cluster_field,
                "id_field": id_field,
                "holdout_weight": None if holdout_weight is None else str(holdout_weight),
                "limit": limit,
                "daily_limit": daily_limit,
                "resume": resume,
                "retry_bounced": retry_bounced,
                "allow_duplicates": allow_duplicates,
                "exclude_sources": list(sources),
                "exclude_field": exclude_field,
                "exclude_statuses": None if statuses is None else sorted(statuses),
                "include_sources": list(waves) if include is not None else None,
                "strict_exclude": strict_exclude,
                "where": _where_text(where),
            },
            planned=len(now),
        )
        try:
            log.write(**header)
            _close_orphans(log, state)
        except BaseException as exc:
            log.close()
            if isinstance(exc, OSError):
                error = FatalSendError(f"could not write to the send log {log_path} ({exc}); nothing was sent")
                error.report = report
                raise error from exc
            raise
    attempted = 0
    consecutive = 0  # failed messages in a row, not counting bad addresses
    takes_envelope = envelope_from is not None and _takes_envelope_from(active)
    finished = False
    stopped: str | None = None  # what ended the run early, for its run_end record
    listens = should_stop is not None and hasattr(active, "should_stop")
    if listens:
        active.should_stop = should_stop  # type: ignore[attr-defined]
    try:
        _open(active)
        _check_size_limit(active, [(p.row, p.size) for p in now])
        oversized = _size_issue(active, [(p.row, p.size) for p in later])
        if oversized is not None:
            logger.warning("%s", oversized)
            report.issues.append(oversized)
        for planned_row in planned:
            _check_stop(should_stop, report, planned)
            to, envelope = planned_row.to, planned_row.envelope
            variant_label = _label(planned_row)
            stop: FatalSendError | None = None
            row_fields = {
                "run_id": run_id,
                "cc": planned_row.cc,
                "bcc": planned_row.bcc,
                "row_key": planned_row.row_key,
            }
            pid = ids.get(planned_row.row)
            if pid is not None:
                row_fields["id"] = pid
            if planned_row.reason is not None:  # skipped rows are counted in run_end, not logged one by one
                result = Result(to, "skipped", variant_label, detail=planned_row.reason, id=pid)
            else:
                if attempted and min_interval and not dry_run:
                    _pause(min_interval, should_stop)
                    _check_stop(should_stop, report, planned)
                attempted += 1
                message = _message_of(planned_row)
                message_id = str(message["Message-ID"])
                if log is not None:  # on disk before the message goes out, so a crash leaves a trace
                    try:
                        log.write(type="sending", to=to, variant=variant_label, message_id=message_id, **row_fields)
                    except OSError as exc:
                        raise FatalSendError(
                            f"could not write to the send log {log_path} ({exc}); {to} was not sent the message"
                        ) from exc
                counts = False
                call = _SendState()
                try:
                    try:
                        envelope = envelope if takes_envelope else None  # a dry-run previewer may not take it
                        result, counts = _deliver(active, message, to, variant_label, dry_run, envelope, call)
                    except FatalSendError as exc:  # e.g. a quota or a failed reconnect: this one was not sent
                        # An unexpected exception from a transport says nothing about whether it was sent.
                        status: Status = "uncertain" if isinstance(exc, TransportError) else "failed"
                        code, text = _error_reply(exc)
                        result = Result(to, status, variant_label, message_id, str(exc), code, _enhanced_status(text))
                        call.accepted = _accepted_by(active) if status == "failed" else None
                        stop = exc
                    result.id = pid
                    call.result = result
                    if dry_run:
                        report.messages.append(message)
                    if result.status == "sent":
                        consecutive = 0
                    elif counts:
                        consecutive += 1
                        if max_consecutive_failures and consecutive >= max_consecutive_failures:
                            stop = FatalSendError(
                                f"stopped after {consecutive} failed messages in a row; the last: {result.detail}. "
                                "Check the account and the server, then resume to continue (failed messages are "
                                "tried again). max_consecutive_failures (--max-failures) sets the number; 0 turns "
                                "this check off."
                            )
                    report.results.append(result)
                    if log is not None:
                        try:
                            _write(log, result, seed, **row_fields, **_accepted_field(call.accepted))
                        except OSError as exc:
                            call.log_failed = True
                            raise FatalSendError(
                                f"the send log {log_path} could not record that {to} is {result.status} ({exc}); "
                                "its 'sending' record makes resume treat it as uncertain"
                            ) from exc
                except BaseException:
                    if log is not None and not call.log_failed:  # e.g. Ctrl-C: record what may have happened
                        interrupted = Result(to, "uncertain", variant_label, message_id, id=pid)
                        _log_interrupted(log, active, call, interrupted, seed, row_fields)
                    raise
                if progress is not None:
                    progress(result)
                if stop is not None:
                    raise stop
                continue
            report.results.append(result)
            if progress is not None:
                progress(result)
        finished = True
    except FatalSendError as exc:
        exc.report = report
        stopped = str(exc)
        raise
    except BaseException:
        stopped = "interrupted"
        raise
    finally:
        if listens:
            active.should_stop = None  # type: ignore[attr-defined]
        try:
            _close(active, report, finished)
        finally:
            if not dry_run:  # never raises: a failure to update the table is logged
                _record_status(arms.table, report.results, log_path)
            if log is not None:
                _end_run(log, run_id, report, stopped)
                log.close()
    return report


def _check_stop(should_stop: StopSignal | None, report: MergeReport, planned: Sequence[_Planned]) -> None:
    """Raise RunStoppedError when ``should_stop`` asks the run to stop."""
    if _asked_to_stop(should_stop):
        raise RunStoppedError(f"stopped on request after {len(report.results)} of {len(planned)} recipient(s)")


def _error_reply(exc: BaseException) -> tuple[int | None, str]:
    """The ``smtp_code`` and ``smtp_error`` of a send error, if it has them."""
    code = getattr(exc, "smtp_code", None)
    return (code if isinstance(code, int) else None), _text(getattr(exc, "smtp_error", None) or "")


def _write(log: SendLog, result: Result, seed: object, **fields: object) -> None:
    """Log one recipient's outcome; ``fields`` adds ``run_id``, ``cc``, ``bcc`` and ``accepted``."""
    log.write(
        to=result.to,
        status=result.status,
        variant=result.variant,
        message_id=result.message_id,
        detail=result.detail,
        smtp_code=result.smtp_code,
        enhanced_status=result.enhanced_status,
        seed=seed,
        **fields,
    )


def _header_addresses(message: EmailMessage, name: str) -> list[str]:
    """The addresses (``addr_spec``) in a message's header, ``[]`` without one."""
    return [address for _, address in getaddresses([str(v) for v in message.get_all(name, [])]) if address]


def _accepted_by(transport: Transport) -> list[str] | None:
    """The recipients the transport says took a message whose send raised, or None when it does not say."""
    accepted = getattr(transport, "accepted", None)
    return [str(a) for a in accepted] if isinstance(accepted, (list, tuple)) else None


def _accepted_field(accepted: list[str] | None) -> dict[str, list[str]]:
    return {} if accepted is None else {"accepted": accepted}


def _run_header(
    run_id: str,
    tpls: Mapping[str, Template],
    recipients: object,
    records: Sequence[Mapping[str, object]],
    excluded: set[str] | None,
    *,
    sender: str | None,
    envelope_from: str | None,
    transport: Transport,
    options: Mapping[str, object],
    planned: int,
) -> dict[str, object]:
    """The ``run`` record that starts a run in the send log: what decides who gets which message.

    It names no recipient and has no ``status``, so readers of message
    records skip it. Command-line arguments are left out, since they can
    hold secrets.
    """
    from . import __version__

    if isinstance(recipients, (str, Path)):
        source = str(recipients)
        try:
            digest = hashlib.sha256(Path(recipients).read_bytes()).hexdigest()
        except OSError:
            digest = None
    else:
        source = type(recipients).__name__
        digest = None
    if digest is None:
        canonical = json.dumps(list(records), sort_keys=True, ensure_ascii=False, default=str)
        digest = hashlib.sha256(canonical.encode("utf-8", "backslashreplace")).hexdigest()
    exclude = None
    if excluded is not None:
        listed = "\n".join(sorted(excluded)).encode("utf-8", "backslashreplace")
        exclude = {"addresses": len(excluded), "sha256": hashlib.sha256(listed).hexdigest()}
    config = getattr(transport, "config", None)
    return {
        "type": "run",
        "run_id": run_id,
        "version": __version__,
        "pid": os.getpid(),
        "templates": {name: template_sha256(tpl) for name, tpl in tpls.items()},
        "data": {"source": source, "rows": len(records), "sha256": digest},
        "exclude": exclude,
        "sender": sender,
        "envelope_from": envelope_from,
        "transport": {
            "type": type(transport).__name__,
            "host": getattr(config, "host", None),
            "port": getattr(config, "port", None),
        },
        "options": dict(options),
        "planned": planned,
    }


def _end_run(log: SendLog, run_id: str | None, report: MergeReport, stopped: str | None) -> None:
    """Write the ``run_end`` record: counts by status, skips by reason, and what stopped the run."""
    if run_id is None:
        return
    counts: dict[str, int] = {}
    skipped: dict[str, int] = {}
    for result in report.results:
        counts[result.status] = counts.get(result.status, 0) + 1
        if result.status == "skipped":
            skipped[result.detail] = skipped.get(result.detail, 0) + 1
    try:
        log.write(type="run_end", run_id=run_id, counts=counts, skipped=skipped, stopped=stopped)
    except OSError as exc:
        logger.warning("could not write the end of the run to %s: %s", log.path, exc)


def _template_changes(last_run: Mapping[str, object] | None, tpls: Mapping[str, Template], path: Path) -> list[Issue]:
    """Warnings for templates that differ from those the last run with this log sent."""
    used = last_run.get("templates") if last_run is not None else None
    if not isinstance(used, Mapping):
        return []
    return [
        Issue(
            None,
            "warning",
            f"template {name!r} differs from the one the last run with {path} used; people the log records "
            "were sent the earlier version",
            where="send log",
        )
        for name, tpl in tpls.items()
        if used.get(name) != template_sha256(tpl)
    ]


def _open(transport: Transport) -> None:
    try:
        transport.open()
    except FatalSendError:
        raise
    except Exception as exc:
        raise TransportError(f"the transport could not open: {_exception_text(exc)}") from exc


def _close(transport: Transport, report: MergeReport, finished: bool) -> None:
    """Close the transport: a failure is an error after a complete run, and a warning while another error stops it."""
    try:
        transport.close()
    except Exception as exc:
        if not finished:
            logger.warning("closing the transport failed: %s", _exception_text(exc))
            return
        error = TransportError(f"closing the transport failed after the run: {_exception_text(exc)}")
        error.report = report
        raise error from exc


def _exception_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _without_excluded(
    name: str, value: str, skip: Mapping[str, str], strict: bool
) -> tuple[str, list[tuple[str, str]]]:
    """A ``Cc`` or ``Bcc`` value without the addresses ``skip`` excludes, and ``(address, list)`` for each left out.

    The value is ``""`` when nobody is left. With ``strict``, an excluded
    address is a TemplateError instead.
    """
    addresses = _parse_address_list(value) or []
    dropped = [(a.addr_spec, skip[a.addr_spec.lower()]) for a in addresses if a.addr_spec.lower() in skip]
    if not dropped:
        return value, []
    if strict:
        address, label = dropped[0]
        raise TemplateError(
            f"{name} holds {address}, which is excluded ({label}); remove it from the data, or drop "
            "strict_exclude (--strict-exclude)"
        )
    kept = ", ".join(str(a) for a in addresses if a.addr_spec.lower() not in skip)
    if kept:
        _check_header_value(name, kept)
        if _parse_address_list(kept) is None:
            raise TemplateError(f"invalid address in {name} once the excluded addresses are left out: {kept!r}")
    return kept, dropped


def _log_statuses(statuses: Collection[str] | None, exclude: object) -> frozenset[str] | None:
    """``exclude_statuses`` checked: a set of :data:`LOG_STATUSES`, or None for the default."""
    if statuses is None:
        return None
    named = frozenset([statuses] if isinstance(statuses, str) else statuses)
    unknown = sorted(str(s) for s in named if s not in LOG_STATUSES)
    if unknown:
        raise ValueError(
            f"exclude_statuses (--exclude-status): unknown status {unknown[0]!r}; "
            "use sent, uncertain, failed or bounced"
        )
    if not named:
        raise ValueError("exclude_statuses (--exclude-status) names no status; use sent, uncertain, failed or bounced")
    if exclude is None:
        raise ValueError("exclude_statuses (--exclude-status) applies to send logs in exclude= (--exclude); pass one")
    return named


def _load_sources(
    value: object, purpose: str, to_field: str, statuses: Collection[str] | None = None
) -> tuple[dict[str, set[str]], list[Issue]]:
    """Load each source of an ``exclude`` or ``include`` argument: ``{label: addresses}``, and issues.

    The issues are an error for each source that fails, and a warning for
    each file or DataFrame read from a column other than ``to_field``.
    """
    where = f"{purpose} list"
    try:
        listed = _address_sources(value, f"{purpose}= list")
    except DataError as exc:
        return {}, [Issue(None, "error", str(exc), where=where)]
    sources: dict[str, set[str]] = {}
    issues = []
    for label, source in listed:
        try:
            found, notes = _load_address_source(
                label, source, to_field=to_field, statuses=statuses, option="exclude_field= (--exclude-field)"
            )
        except DataError as exc:
            issues.append(Issue(None, "error", str(exc).replace("\n", "\n    "), where=where))
        else:
            sources.setdefault(label, set()).update(found)
            issues += [Issue(None, "warning", note, where=where) for note in notes]
    if not listed:
        sources[f"{purpose}= list"] = set()
    return sources, issues


def _source_warnings(sources: Mapping[str, set[str]], keys: Collection[str], purpose: str) -> list[Issue]:
    """Warnings for each exclusion list that is empty or names nobody in the data."""
    issues = []
    for label, found in sources.items():
        if not found:
            note = f"{label}: it holds no addresses, so nobody is excluded"
        elif found.isdisjoint(keys):
            note = f"{label}: none of its {len(found)} address(es) is in the recipient data"
        else:
            continue
        issues.append(Issue(None, "warning", note, where=f"{purpose} list"))
    return issues


#: Address headers that may list several addresses, separated by commas or semicolons.
_LIST_HEADERS = ("Reply-To", "Cc", "Bcc")

#: The reason a row `where` leaves out has, for the checks that still cover it.
_LEFT_OUT = "left out by where"


def _where_conditions(where: object) -> list[tuple[str, bool, str]]:
    """The parsed conditions of a string ``where`` (none for a function or None); ValueError for a malformed one."""
    if where is None or callable(where):
        return []
    texts = [where] if isinstance(where, str) else list(where)  # type: ignore[call-overload]
    if not all(isinstance(text, str) for text in texts):
        raise ValueError("where (--where) takes COLUMN=VALUE strings or a function of the row")
    return [_parse_where(text) for text in texts]


def _where_text(where: object) -> object:
    """``where`` as the run header records it: the conditions, or the function's name."""
    if where is None or isinstance(where, str):
        return where
    if callable(where):
        return f"function {getattr(where, '__qualname__', type(where).__name__)}"
    return list(where)  # type: ignore[call-overload]


def _apply_where(
    records: Sequence[Mapping[str, str]], where: object, conditions: Sequence[tuple[str, bool, str]]
) -> tuple[list[int], list[Issue]]:
    """The indexes of the records ``where`` keeps, and issues.

    Errors: a condition names a column the data lacks, or no row is kept.
    Warnings: for each condition, its column's values with how many rows it
    keeps and leaves out, so a value spelled another way is seen.
    """
    texts = [where] if isinstance(where, str) else [] if callable(where) else list(where)  # type: ignore[call-overload]
    columns = list(dict.fromkeys(name for record in records for name in record))
    issues = []
    for text, (column, _, _) in zip(texts, conditions, strict=True):
        if column not in columns:
            close = difflib.get_close_matches(column, columns, n=1)
            hint = f"; did you mean {close[0]!r}?" if close else ""
            issues.append(Issue(None, "error", f"{text}: no column {column!r}{hint}", where="where"))
    if issues:
        return [], issues
    if callable(where):
        kept = [index for index, record in enumerate(records) if where(record)]
    else:
        kept = [
            index
            for index, record in enumerate(records)
            if all(_where_keeps(record, *condition) for condition in conditions)
        ]
    for text, condition in zip(texts, conditions, strict=True):
        issues.append(Issue(None, "warning", f"{text}: {_where_values(records, condition)}", where="where"))
    if not kept:
        shown = " and ".join(texts) if texts else "the where function"
        issues.append(Issue(None, "error", f"{shown} matches none of the {len(records)} rows", where="where"))
    return kept, issues


def _where_values(records: Sequence[Mapping[str, str]], condition: tuple[str, bool, str], shown: int = 10) -> str:
    """``kept express (112); left out withdrawn (4), (empty) (3)``: a column's values and the rows a condition gives."""
    counts: dict[bool, dict[str, int]] = {True: {}, False: {}}
    for record in records:
        value = (record.get(condition[0]) or "").strip()
        side = counts[_where_keeps(record, *condition)]
        side[value] = side.get(value, 0) + 1
    parts = []
    for keeps, label in ((True, "kept"), (False, "left out")):
        values = sorted(counts[keeps].items(), key=lambda item: -item[1])
        if not values:
            continue
        listed = ", ".join(f"{value or '(empty)'} ({n})" for value, n in values[:shown])
        more = f" ... and {len(values) - shown} more values" if len(values) > shown else ""
        parts.append(f"{label} {listed}{more}")
    return "; ".join(parts)


def _left_out_but_sent(
    rows: Sequence[_Planned], records: Sequence[Mapping[str, str]], left_out: Collection[int], to_field: str
) -> list[Issue]:
    """A warning naming each address ``where`` leaves out on one row and another row sends (``allow_duplicates``)."""
    sent = {p.key: p.row for p in rows if p.reason is None}
    notes = []
    for index in sorted(left_out):
        key = normalize_address(records[index].get(to_field) or "")
        if key in sent:
            notes.append(f"{key} is left out by where on row {index + 1} but sent on row {sent[key]}")
    if not notes:
        return []
    more = f"; ... and {len(notes) - 10} more" if len(notes) > 10 else ""
    return [Issue(None, "warning", "; ".join(notes[:10]) + more, where="where")]


def _include_issues(waves: Mapping[str, set[str]], keys: Collection[str]) -> list[Issue]:
    """Errors when the ``include`` lists hold nobody, or nobody in the data; warnings for each list that does not."""
    labels = ", ".join(waves)
    wave = set().union(*waves.values())
    if not wave:
        text = f"{labels}: it records nobody as sent, so nobody would get this message"
        return [Issue(None, "error", text, where="include list")]
    if wave.isdisjoint(keys):
        text = (
            f"{labels}: none of its {len(wave)} address(es) is in the recipient data; check that it is the log "
            "of the earlier wave"
        )
        return [Issue(None, "error", text, where="include list")]
    if len(waves) == 1:
        return []
    issues = []
    for label, found in waves.items():
        if not found:
            note = f"{label}: it holds no addresses"
        elif found.isdisjoint(keys):
            note = f"{label}: none of its {len(found)} address(es) is in the recipient data"
        else:
            continue
        issues.append(Issue(None, "warning", note, where="include list"))
    return issues


def _check_send_log(path: Path, resume: bool, retry_bounced: bool, keys: set[str]) -> tuple[_LogState, list[Issue]]:
    """Read the send log before a run, and say what is wrong with using it.

    Returns what the log records, and issues: an error when reusing the log
    could email people twice (or when a resume would skip nobody because the
    log is missing or belongs to other people), when it is a symbolic link,
    or when a damaged line may hide a sent message; warnings for damaged or
    ignored lines, for ``bounced`` records that no longer count, and when a
    resume finds nothing to skip.
    """

    def error(text: str) -> tuple[_LogState, list[Issue]]:
        return _LogState(), [Issue(None, "error", text, where="send log")]

    if path.is_symlink():
        return error(
            f"{path} is a symbolic link; give the path of the log file itself, which is never written through a link"
        )
    try:
        state = _scan(path)
    except DataError as exc:
        return error(str(exc))
    issues = [
        Issue(
            None,
            "warning",
            f"{path} line {number} is damaged; it names {address}, which is counted as uncertain",
            where="send log",
        )
        for number, address in state.damaged
    ]
    if state.ignored:
        issues.append(
            Issue(
                None, "warning", f"{state.ignored} line(s) of {path} are not records and were ignored", where="send log"
            )
        )
    logged = set(state.delivered)
    if not resume:
        return state, [_reuse_issue(path, logged), *issues] if logged else issues
    if state.stale_bounces and not retry_bounced:
        note = (
            f"{state.stale_bounces} bounced record(s) in {path} are no longer counted as bounces (for example "
            "5.1.90, a daily limit) and will be tried again"
        )
        issues.append(Issue(None, "warning", note, where="send log"))
    if not path.exists():
        return state, [
            Issue(
                None,
                "error",
                f"{path} does not exist, so resuming would skip nobody; check the file name "
                "(leave out --resume for the first run of a mailing)",
                where="send log",
            )
        ]
    if not logged:
        issues.insert(0, Issue(None, "warning", f"{path} records no sent messages yet", where="send log"))
    elif not logged & keys:
        issues.insert(
            0,
            Issue(
                None,
                "error",
                f"{path} records {len(logged)} address(es), and none of them is in this recipient data; "
                "check that it is the log of this mailing",
                where="send log",
            ),
        )
    return state, issues


def _reuse_issue(path: Path, logged: set[str]) -> Issue:
    return Issue(
        None,
        "error",
        f"{path} already records {len(logged)} sent or uncertain address(es); resume to skip them "
        "(--resume, or resume=True), or use a new log file for a new mailing",
        where="send log",
    )


def _extra_headers(headers: Mapping[str, str], tpls: Mapping[str, Template]) -> dict[str, str]:
    """Check ``extra_headers`` and return it with the usual header spelling.

    Raises:
        TemplateError: a name a template may not set, ``Subject`` or ``From``,
            the same header twice, or a header a template also sets.
    """
    result: dict[str, str] = {}
    for key, value in headers.items():
        name = header_name(key)
        if name in ("Subject", "From"):
            where = "the template" if name == "Subject" else "the template or sender="
            raise TemplateError(f"set {name} in {where}, not in extra_headers")
        if name.lower() in {n.lower() for n in result}:
            raise TemplateError(f"extra_headers sets {name} twice")
        for tpl in tpls.values():
            if name.lower() in {n.lower() for n in tpl.headers}:
                raise TemplateError(f"{name} is set both in extra_headers and in template {tpl.name!r}")
        result[name] = value
    return result


def _repeated_name(names: Sequence[str], start: int) -> str | None:
    """The first of ``names[start:]`` that appears twice, ignoring case, or None."""
    folded = [n.casefold() for n in names]
    return next((names[i] for i in range(start, len(names)) if folded.count(folded[i]) > 1), None)


def _clash_note(name: str) -> str:
    return f"two attachments are named {name!r}; mail clients rename one of them or save one over the other"


def _check_writable(message: EmailMessage, *, keep_bcc: bool = False) -> int:
    """Serialize ``message`` as delivery will, so a header that cannot be written stops the run before any send.

    With ``keep_bcc`` it is also serialized with its ``Bcc``, as a dry run's
    ``.eml`` file holds it. A real send never writes that header.

    Returns:
        The size of the message as sent (without ``Bcc``), in bytes.

    Raises:
        MessageError: for any failure, with the standard library's reason.
    """
    try:
        if keep_bcc and ("Bcc" in message or "Resent-Bcc" in message):
            wire_bytes(message, keep_bcc=True)
        return len(wire_bytes(message))
    except MessageError:
        raise
    except Exception as exc:  # noqa: BLE001 - UnicodeEncodeError, RecursionError and others on odd input
        raise MessageError(str(exc) or type(exc).__name__) from exc


def _mb(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB" if size >= 100_000 else f"{size:,} bytes"


def _too_large(size: int, limit: int, files: Sequence[Path]) -> str:
    """Why a message is too large for ``limit``, naming its attachments, largest first."""
    sizes = sorted(((p.stat().st_size, p.name) for p in files), reverse=True)
    listed = ", ".join(f"{name} ({_mb(n)})" for n, name in sizes) or "none"
    return (
        f"the message is {_mb(size)} as sent, over the {_mb(limit)} limit (max_message_size, --max-size); "
        f"attachments: {listed}. Encoding makes attachments about a third larger; link to large files instead"
    )


def _check_size_limit(transport: Transport, sizes: Sequence[tuple[int, int]]) -> None:
    """Stop before the first send if a message is larger than the transport's ``size_limit``.

    ``sizes`` holds (row, size) for the messages this run will attempt, not
    those that ``limit`` leaves for a later run.
    """
    limit = getattr(transport, "size_limit", None)
    if not isinstance(limit, int) or limit <= 0:
        return
    over = [(row, size) for row, size in sizes if size > limit]
    if over:
        rows = ", ".join(f"row {row} ({_mb(size)})" for row, size in over[:10])
        more = f" and {len(over) - 10} more" if len(over) > 10 else ""
        raise FatalSendError(
            f"the server accepts messages up to {_mb(limit)} (its SIZE limit), and {len(over)} message(s) are "
            f"larger: {rows}{more}. Nothing was sent; make the attachments smaller or link to the files instead."
        )


def _size_issue(transport: Transport, sizes: Sequence[tuple[int, int]]) -> Issue | None:
    """A warning when messages left for a later run (by ``limit``) are larger than the transport's ``size_limit``."""
    limit = getattr(transport, "size_limit", None)
    if not isinstance(limit, int) or limit <= 0:
        return None
    over = sum(size > limit for _, size in sizes)
    if not over:
        return None
    note = (
        f"{over} message(s) left for a later run are larger than the server accepts ({_mb(limit)}); "
        "that run will stop at them unless they are made smaller"
    )
    return Issue(None, "warning", note, where="message size")


def _takes_envelope_from(transport: object) -> bool:
    """Whether ``transport.send`` accepts an ``envelope_from`` keyword argument."""
    try:
        parameters = inspect.signature(transport.send).parameters.values()  # type: ignore[attr-defined]
    except (AttributeError, TypeError, ValueError):
        return False
    return any(p.name == "envelope_from" or p.kind is p.VAR_KEYWORD for p in parameters)


def _envelope_sender(value: str) -> str:
    """The address in an ``envelope_from`` value, or TemplateError if it is not one valid address."""
    address, problem = _parse_mailbox(value)
    if address is None:
        raise TemplateError(f"invalid envelope sender (envelope_from) {value!r}: {problem}")
    return address.addr_spec


#: The skip detail of a row whose 'sending' record has no outcome in the log.
ORPHANED = "may have been sent when an earlier run stopped (no outcome was logged)"
ALREADY = "already in the send log"
#: The skip detail of a row an ``include`` list leaves out, before the names of the lists.
WAVE = "not in the earlier wave"
BOUNCED = "bounced in an earlier run (retry_bounced or --retry-bounced sends to it again)"
LIMITED = "limit reached"
DAILY = "daily limit reached"


class _Planned(NamedTuple):
    """One data row, its message, and whether this run sends it."""

    row: int  # 1-based data row
    record: Mapping[str, str]
    to: str
    key: str  # normalized To address
    variant: str | None  # the arm: a template name, or None for no message in this run
    reason: str | None  # skip detail, or None to send
    message: EmailMessage | None  # None for a row without a template in this run
    size: int  # bytes as sent
    envelope: str | None = None  # envelope sender, when envelope_from is set
    row_key: str | None = None
    cc: list[str] = []
    bcc: list[str] = []


def _plan(
    rows: Sequence[_Planned],
    *,
    skip: Mapping[str, str],
    include: Collection[str] | None = None,
    include_label: str = "",
    already: Mapping[str, Collection[str | None]],
    orphaned: Collection[str],
    bounced: Collection[str],
    allow_duplicates: bool = False,
    limit: int | None = None,
    daily_left: int | None = None,
) -> tuple[list[_Planned], list[Issue]]:
    """``rows`` with each one's skip detail filled in (``reason``), None for a row to send, and warnings.

    The first that applies wins: excluded (``skip`` maps each excluded
    address to the label of its list), not in ``include`` when it is given
    (``include_label`` names its lists), a ``reason`` the row already has
    (set by an earlier call, before the row was validated: such a row has no
    message and is never sent), already in the send log, a
    'sending' record without an outcome (:data:`ORPHANED`), bounced, the
    ``limit`` of attempts reached, then ``daily_left`` recipients used up:
    the first row whose recipients do not fit, and every row to send after
    it, wait for a later run.
    ``already`` maps each logged address to the row keys it was sent for.
    Without ``allow_duplicates`` an address in the log skips its row. With
    it, only the rows whose key the log records are skipped, so a resumed
    run sends an address's remaining rows; when a logged row key matches
    no row (the row was edited or removed) or is missing (an older log),
    every row of that address is skipped, with a warning.
    """
    keys_of: dict[str, set[str | None]] = {}
    for p in rows:
        keys_of.setdefault(p.key, set()).add(p.row_key)
    issues: list[Issue] = []
    unmatched: set[str] = set()
    taken = spent = 0  # rows to send so far, and their recipients
    full = False  # a row did not fit in daily_left
    planned = []
    for p in rows:
        reason = None
        logged = already.get(p.key)
        if p.reason is not None and p.variant == HOLDOUT:  # the holdout comes first: never contacted
            reason = p.reason
        elif p.key in skip:
            reason = f"excluded ({skip[p.key]})"
        elif include is not None and p.key not in include:
            reason = f"{WAVE} ({include_label})"
        elif p.reason is not None:  # set when the row was planned, as for an arm not sent in this run
            reason = p.reason
        elif logged:
            whole = not allow_duplicates or None in logged or not set(logged) <= keys_of[p.key]
            if whole and allow_duplicates and p.key not in unmatched:
                unmatched.add(p.key)
                if None in logged:
                    note = f"the log records a message to {p.to} without naming its row (an earlier version)"
                else:
                    note = (
                        f"the log records a message to {p.to} for a row that is not in the data any more "
                        "(edited or removed)"
                    )
                issues.append(
                    Issue(None, "warning", note + ", so all its rows are skipped; check them", where="send log")
                )
            if whole or p.row_key in logged:
                reason = ORPHANED if p.key in orphaned else ALREADY
        if reason is None and p.key in bounced:
            reason = BOUNCED
        if reason is None and limit is not None and taken >= limit:
            reason = LIMITED
        elif reason is None and daily_left is not None:
            cost = len({p.key} | {normalize_address(a) for a in [*p.cc, *p.bcc]})
            if full or cost > daily_left - spent:
                full, reason = True, DAILY
            else:
                spent += cost
        taken += reason is None
        planned.append(p._replace(reason=reason))
    return planned, issues


def _used_today(state: _LogState) -> int:
    """Recipients of the messages the log records as sent or uncertain in the last 24 hours."""
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    return sum(count for when, count in state.recent if when >= since)


def _row_keys(records: Sequence[Mapping[str, object]]) -> list[str]:
    """A key for each row from its contents: 16 hex digits of a SHA-256, and ``-N`` for the N-th identical row.

    Sorting rows or adding others keeps every row's key; editing a row changes it.
    """
    seen: dict[str, int] = {}
    keys = []
    for record in records:
        digest = hashlib.sha256(json.dumps(record, sort_keys=True, ensure_ascii=True, default=str).encode()).hexdigest()
        key = digest[:16]
        seen[key] = seen.get(key, 0) + 1
        keys.append(key if seen[key] == 1 else f"{key}-{seen[key]}")
    return keys


def _message_of(p: _Planned) -> EmailMessage:
    if p.message is None:  # pragma: no cover - every planned row has its message built
        raise AssertionError(f"row {p.row} has no message")
    return p.message


def _label(p: _Planned) -> str | None:
    """The variant shown in results and the log: the name of the row's template, or None for a row without one."""
    return p.variant


def _arm_reason(planned: str | None, arm: str | None, variant: str | None) -> str | None:
    """The skip detail of a row for which planning and the experiment may both give one.

    The holdout comes first, then the exclusion lists, then an arm this run
    does not send (variant_map), then what the log says (sent, bounced).
    """
    if arm is None:
        return planned
    if planned is None or variant == HOLDOUT or planned in (ALREADY, ORPHANED, BOUNCED):
        return arm
    return planned


def _arm_changes(
    records: Sequence[Mapping[str, str]],
    labels: Sequence[str | None],
    logged: Mapping[str, Mapping[str, Any]],
    to_field: str,
) -> list[Issue]:
    """Errors for rows whose arm in this run differs from the variant the send log records for their address."""
    issues = []
    for row, (record, label) in enumerate(zip(records, labels, strict=True), start=1):
        address = normalize_address(record.get(to_field) or "")
        before = logged.get(address, {}).get("variant")
        if label is None or before is None or before == label:
            continue
        issues.append(
            Issue(
                row,
                "error",
                f"the send log records variant {before!r} for {address}, and this run assigns {label!r}: the "
                "assignment changed since that send (rows added or removed, another seed or template order); "
                "pass the original table as assignments_path (--assignments)",
            )
        )
    return issues


def _repeat_issue(planned: Sequence[_Planned], accepted_before: Mapping[str, list[str]]) -> Issue | None:
    """A warning naming the Cc and Bcc recipients that a retried row sends the message to a second time."""
    notes = []
    for p in planned:
        took = {normalize_address(a) for a in accepted_before.get(p.key, [])} if p.reason is None else set()
        for kind, addresses in (("Cc", p.cc), ("Bcc", p.bcc)):
            notes += [
                f"{address} ({kind} of row {p.row}) already received this message and will get it again"
                for address in addresses
                if normalize_address(address) in took
            ]
    if not notes:
        return None
    more = f"; ... and {len(notes) - 10} more" if len(notes) > 10 else ""
    return Issue(None, "warning", "; ".join(notes[:10]) + more, where="send log")


#: Fields an orphan's ``uncertain`` record copies from its ``sending`` record.
_SENDING_FIELDS = ("to", "variant", "message_id", "run_id", "cc", "bcc", "row_key")


@dataclass
class _SendState:
    """How far one row's send got, for a row whose send was interrupted."""

    called: bool = False  # transport.send was called
    returned: bool = False  # transport.send returned
    result: Result | None = None  # _deliver produced the row's Result
    accepted: list[str] | None = None  # the recipients who took the message; None when unknown
    log_failed: bool = False  # writing the outcome failed; the 'sending' record stands


def _interrupted(transport: Transport, state: _SendState) -> tuple[Status, str]:
    """The status and detail to log for a row whose 'sending' record is written when an interrupt stops the run.

    A row is logged ``failed`` only when nothing went out to its ``To``
    address: ``transport.send`` was never called, or the transport says no
    attempt transmitted the message (``transmitted`` is False). Every other
    case is ``uncertain``.
    """
    before = "interrupted before the message was sent"
    maybe = "interrupted while the message was being sent; it may have arrived"
    if not state.called:
        return "failed", before
    if state.returned:  # send returned; the interrupt came before the outcome was known
        return "uncertain", maybe
    if getattr(transport, "unconfirmed", False):
        return "uncertain", "interrupted after the message was sent; it may have arrived"
    if getattr(transport, "transmitted", None) is False:
        return "failed", before + (_OTHERS if getattr(transport, "accepted", None) else "")
    return "uncertain", maybe


def _log_interrupted(
    log: SendLog, transport: Transport, state: _SendState, row: Result, seed: object, fields: Mapping[str, object]
) -> None:
    """Write the outcome of an interrupted row; a failure to write is logged, not raised."""
    accepted = state.accepted
    if state.result is not None:  # the interrupt came between the send and its log record
        result = state.result
    else:
        status, detail = _interrupted(transport, state)
        result = dataclasses.replace(row, status=status, detail=detail)
        accepted = None if status != "failed" else _accepted_by(transport) if state.called else []
    try:
        _write(log, result, seed, **fields, **_accepted_field(accepted))
    except OSError as exc:
        logger.warning("could not log that %s is %s: %s", result.to, result.status, exc)


def _close_orphans(log: SendLog, state: _LogState) -> None:
    """Write an ``uncertain`` record for each 'sending' record without an outcome, so every reader sees it."""
    for sending in state.orphans.values():
        fields = {name: sending[name] for name in _SENDING_FIELDS if name in sending}
        log.write(**fields, status="uncertain", detail=ORPHANED, smtp_code=None, enhanced_status=None)


def _coerce_seed(seed: object) -> int | str | None:
    """``seed`` as an int, a string or None: an integer type (numpy's, say) becomes an int, anything else its text."""
    if seed is None or isinstance(seed, (int, str)):
        return seed
    try:
        return operator.index(seed)  # type: ignore[arg-type]
    except TypeError:
        return str(seed)


def _deliver(
    transport: Transport,
    message: EmailMessage,
    to: str,
    variant: str | None,
    dry_run: bool,
    envelope_from: str | None = None,
    state: _SendState | None = None,
) -> tuple[Result, bool]:
    """Send one message. Also says whether a failure counts toward ``max_consecutive_failures``.

    ``state`` records whether ``transport.send`` was called and whether it returned.
    """
    message_id = str(message["Message-ID"])
    stamp_date(message)  # the send time, not the build time, which can be hours earlier
    state = state if state is not None else _SendState()
    try:
        state.called = True
        if envelope_from is not None:  # only for a transport that takes it
            returned = transport.send(message, envelope_from=envelope_from)  # type: ignore[call-arg]
        else:
            returned = transport.send(message)
        state.returned = True
    except UncertainSendError as exc:
        logger.warning("delivery to %s is uncertain: %s", to, exc)
        code, text = _error_reply(exc)
        return Result(to, "uncertain", variant, message_id, str(exc), code, _enhanced_status(text)), False
    except PermanentSendError as exc:
        state.accepted = _accepted_by(transport)
        code, text = _error_reply(exc)
        status: Status = "bounced" if _bounced(code, text) else "failed"
        logger.warning("%s: %s: %s", status, to, exc)
        result = Result(to, status, variant, message_id, str(exc), code, _enhanced_status(text))
        return result, _counts(code, text)
    except FatalSendError:
        raise
    except Exception as exc:  # outside the transport contract: stop, and keep the report
        raise TransportError(
            f"the transport raised {_exception_text(exc)}; the message may or may not have been sent"
        ) from exc
    try:
        envelope = _envelope(message)[1]
    except ValueError:  # several Resent- blocks; build_message never writes them
        envelope = []
    refused = _refusals(returned, {normalize_address(address) for address in envelope})
    missed = {normalize_address(address) for address in refused}
    state.accepted = [address for address in envelope if normalize_address(address) not in missed]
    key = normalize_address(to)
    mine = {address: reply for address, reply in refused.items() if normalize_address(address) == key}
    if mine:  # a Cc or Bcc took it, but the person this row is for did not
        detail = f"recipient refused: {_describe_refused(mine)}; the other recipients were sent the message"
        code, text = next(iter(mine.values()))
        status = "bounced" if _bounced(code, text) else "failed"
        logger.warning("%s: %s: %s", status, to, detail)
        return Result(to, status, variant, message_id, detail, code, _enhanced_status(text)), _counts(code, text)
    detail = f"some recipients refused: {_describe_refused(refused)}" if refused else ""
    return Result(to, "dry_run" if dry_run else "sent", variant, message_id, detail), False


def _counts(code: int | None, text: str) -> bool:
    """Whether a failure counts toward ``max_consecutive_failures``: not when it names the recipient's mailbox."""
    return not (_recipient_problem(code, text) or _bounced(code, text))


def _refusals(returned: object, recipients: Collection[str] = ()) -> dict[str, tuple[int | None, str]]:
    """The refused recipients in what ``send`` returned.

    An ``{address: (code, reply)}`` entry is a refusal. So is any entry keyed
    by one of the message's ``recipients`` (normalized), whatever its value:
    a ``[code, reply]`` list, a ``"550 5.1.1 ..."`` string, or anything else,
    whose ``repr`` is kept as the reply with no code. Other values, such as a
    provider's response, and other entries say nothing about refusals. A
    reply with a 2xx code is an acceptance.
    """
    if not isinstance(returned, Mapping):
        return {}
    found: dict[str, tuple[int | None, str]] = {}
    for address, reply in returned.items():
        if not isinstance(address, str):
            continue
        if isinstance(reply, tuple) and len(reply) == 2 and isinstance(reply[0], int):
            if isinstance(reply[1], (bytes, str)):
                found[address] = (reply[0], _text(reply[1]))
                continue
        if normalize_address(address) in recipients:
            found[address] = _refusal_reply(reply)
    return {address: reply for address, reply in found.items() if reply[0] is None or not 200 <= reply[0] < 300}


def _refusal_reply(reply: object) -> tuple[int | None, str]:
    """The code and text of a refusal a transport returned in a shape other than ``(code, reply)``."""
    if isinstance(reply, (list, tuple)) and len(reply) == 2:
        code, text = reply
        if isinstance(code, int) and not isinstance(code, bool):
            return code, _reply_text(text)
        if isinstance(code, str) and re.fullmatch(r"\s*[2-5]\d\d\s*", code):
            return int(code), _reply_text(text)
    if isinstance(reply, (bytes, str)):
        text = _text(reply).strip()
        match = re.match(r"([2-5]\d\d)(?:[ -]+|$)", text)
        if match is not None:
            return int(match.group(1)), text[match.end() :]
        return None, text
    return None, repr(reply)[:200]


def _reply_text(value: object) -> str:
    return _text(value) if isinstance(value, (bytes, str)) else repr(value)[:200]


def _with_line(issue: Issue, lines: Sequence[int]) -> Issue:
    """``issue`` with the line of the data file its row starts on, when the lines are known."""
    if issue.row is None or issue.line is not None or not 0 < issue.row <= len(lines):
        return issue
    return dataclasses.replace(issue, line=lines[issue.row - 1])


def _address_field(records: Sequence[Mapping[str, str]], to_field: str) -> str:
    """``to_field``, or the one column named like it in another letter case."""
    if not records or to_field in records[0]:
        return to_field
    same = [name for name in records[0] if name.casefold() == to_field.strip().casefold()]
    return same[0] if len(same) == 1 else to_field


def _attachment_path(name: str, root: Path) -> Path:
    """The file a recipient's attachment cell names, which must be inside ``root``.

    The data often comes from other people, so a path that leaves the folder
    (``../``, an absolute path or a link) could send out any file here.
    """
    try:
        target = (root / name).resolve()
        inside = target.is_relative_to(root.resolve())
    except (OSError, ValueError, RuntimeError):  # a NUL byte, or a loop of links
        raise TemplateError(f"attachment path {name!r} cannot be used") from None
    if not inside:
        raise TemplateError(
            f"attachment {name!r} is outside {root}; paths from the data stay in that folder, or in the one named "
            "with --attachment-root (attachment_root=)"
        )
    return root / name


def _describe(errors: Sequence[Issue], shown: int = 20) -> str:
    lines = [str(i) for i in errors[:shown]]
    if len(errors) > shown:
        lines.append(f"... and {len(errors) - shown} more")
    return f"{len(errors)} problem(s) found; nothing was sent:\n  " + "\n  ".join(lines)

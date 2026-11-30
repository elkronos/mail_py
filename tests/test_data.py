import io
import json
from email.message import EmailMessage
from email.utils import getaddresses

import pytest

from email_merge_tool import DataError, is_valid_address, load_recipients, validate_recipients
from email_merge_tool.data import _parse_mailbox, _valid_address_list, load_address_list, normalize_address


def test_csv_with_excel_bom_and_padding(tmp_path):
    p = tmp_path / "people.CSV"  # upper-case extension must work
    p.write_bytes("﻿ email ,name\nann@example.org,Ann\n,\n".encode())
    assert load_recipients(p) == [{"email": "ann@example.org", "name": "Ann"}]


def test_csv_extra_field_is_an_error(tmp_path):
    p = tmp_path / "p.csv"
    p.write_text("email,name\nann@example.org,Smith, Ann\n", encoding="utf-8")
    with pytest.raises(DataError, match=r"row 1 \(line 2\) has more fields"):
        load_recipients(p)


def test_csv_duplicate_columns(tmp_path):
    p = tmp_path / "p.csv"
    p.write_text("email,name,name\n", encoding="utf-8")
    with pytest.raises(DataError, match="duplicate column"):
        load_recipients(p)


def test_json_values_are_strings(tmp_path):
    p = tmp_path / "p.json"
    p.write_text(json.dumps([{"email": "a@example.org", "n": 3, "x": None}]), encoding="utf-8")
    assert load_recipients(p) == [{"email": "a@example.org", "n": "3", "x": ""}]
    p.write_text(json.dumps({"email": "a"}), encoding="utf-8")
    with pytest.raises(DataError, match="array"):
        load_recipients(p)


def test_other_sources():
    assert load_recipients([{"email": "a@example.org", "n": 1}]) == [{"email": "a@example.org", "n": "1"}]
    with pytest.raises(DataError):
        load_recipients("people.xlsx")
    with pytest.raises(DataError):
        load_recipients(42)


def test_recipients_from_bytes_and_open_files(tmp_path):
    text = 'email,name\r\nann@example.org,"Lee, Ann"\r\nbo@example.org,"Bo\r\nSecond line"\r\n'
    path = tmp_path / "people.csv"
    path.write_bytes(text.encode("utf-8"))
    expected = load_recipients(path)
    assert expected[0] == {"email": "ann@example.org", "name": "Lee, Ann"}
    data = text.encode("utf-8")
    assert load_recipients(data) == expected
    assert load_recipients(bytearray(data)) == expected
    assert load_recipients(io.BytesIO(b"\xef\xbb\xbf" + data)) == expected
    assert load_recipients(io.StringIO("\ufeff" + text)) == expected
    with path.open("rb") as handle:
        assert load_recipients(handle) == expected
    with path.open(encoding="utf-8", newline="") as handle:
        assert load_recipients(handle) == expected
    latin = io.BytesIO("email,name\nann@example.org,Zoë\n".encode("cp1252"))
    with pytest.raises(DataError, match="uploaded data is not valid utf-8-sig; re-save as UTF-8 or pass encoding="):
        load_recipients(latin)
    latin.seek(0)
    assert load_recipients(latin, encoding="cp1252") == [{"email": "ann@example.org", "name": "Zoë"}]
    with pytest.raises(DataError, match="read only once"):
        load_recipients(latin)


def test_format_overrides_or_sniffs(tmp_path):
    rows = [{"email": "a@example.org", "n": "1"}]
    assert load_recipients(b' \n[{"email": "a@example.org", "n": 1}]') == rows
    assert load_recipients(io.BytesIO(b"email,n\na@example.org,1\n")) == rows
    report = tmp_path / "report.txt"
    report.write_text("email,n\na@example.org,1\n", encoding="utf-8")
    with pytest.raises(DataError, match="unsupported file type '.txt'.*format='csv'"):
        load_recipients(report)
    assert load_recipients(report, format="csv") == rows
    with report.open("rb") as handle:  # a name without .csv or .json: sniffed
        assert load_recipients(handle) == rows
    named = tmp_path / "rows.json"
    named.write_text('[{"email": "a@example.org", "n": 1}]', encoding="utf-8")
    with named.open("rb") as handle:  # the name says JSON
        assert load_recipients(handle) == rows
    with pytest.raises(DataError, match="invalid JSON"):
        load_recipients(b"email,n\n", format="json")
    with pytest.raises(DataError, match="format must be 'csv' or 'json'"):
        load_recipients(b"email\n", format="xlsx")


def test_upload_gets_the_strict_csv_checks(tmp_path):
    text = 'email,note\nann@example.org,"unclosed\nbo@example.org,hello\n'
    path = tmp_path / "people.csv"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(DataError) as from_file:
        load_recipients(path)
    with pytest.raises(DataError) as from_upload:
        load_recipients(io.BytesIO(text.encode("utf-8")))
    assert str(from_upload.value) == str(from_file.value).replace(str(path), "uploaded data")
    assert str(from_upload.value).startswith("uploaded data: ")
    with pytest.raises(DataError, match="uploaded data: duplicate column"):
        load_recipients(b"email,name,name\n")
    with pytest.raises(DataError, match=r"uploaded data: row 1 \(line 2\) has more fields"):
        load_recipients(b"email,name\nann@example.org,Smith, Ann\n")


def test_csv_text_passed_as_a_path_gets_a_hint():
    with pytest.raises(DataError, match=r"look like CSV text, not a file name; pass io.StringIO\(text\)"):
        load_recipients("email,name\nann@example.org,Ann\n")


def test_dataframe_duck_typing():
    class FakeFrame:
        columns = ["email"]

        def to_dict(self, orient):
            assert orient == "records"
            return [{"email": "a@example.org", "age": float("nan")}]

    assert load_recipients(FakeFrame()) == [{"email": "a@example.org", "age": ""}]


@pytest.mark.parametrize(
    "addr,ok",
    [
        ("ann@example.org", True),
        ("Ann Smith <ann@example.org>", True),
        ("ann.o'neil+tag@sub.example.co.uk", True),
        ("ann@example", False),
        ("ann example.org", False),
        ("ann@@example.org", False),
        ("ann@example,org", False),
        ("ann@example.org, bo@example.org", False),  # two people in one cell
        ("ann@example.org; bo@example.org", False),
        ("", False),
        ("Dr. Ann Smith <ann@example.org>", True),  # unquoted period in the name
        ('"Lee, Ann" <ann@example.org>', True),
        ("ann@example.org (Ann)", True),
        ("Zoë Li <zoe@example.org>", True),
        ("ann@example.org extra", False),  # delivered to ann@example.org, so it must not validate
        ("ann:lee@example.org", False),  # group syntax: delivered to lee@example.org
        ("mailto:ann@example.org", False),
        ("Lee, Ann <ann@example.org>", False),  # unquoted comma: two entries
        ("ann@example.org;", False),
        ("josé@example.org", False),  # needs SMTPUTF8
        (". <ann@example.org>", False),  # crashes the stdlib parser on 3.10-3.12
        ("ann@example.org " + "(" * 600 + ")" * 600, False),  # nested comments recurse in the parser
    ],
)
def test_is_valid_address(addr, ok):
    assert is_valid_address(addr) is ok


def test_normalize():
    assert normalize_address(" Ann <Ann@Example.ORG> ") == "ann@example.org"


@pytest.mark.parametrize(
    "value",
    [
        "ann@example.org",
        "Ann <Ann@Example.ORG>",
        "Dr. Ann Smith <ann@example.org>",
        '"Lee, Ann" <ann@example.org>',
        "ann@example.org (Ann)",
        "<ann@example.org>",
        "ann.o'neil+tag@sub.example.co.uk",
    ],
)
def test_key_of_a_valid_address_is_the_delivered_mailbox(value):
    # smtplib derives the envelope recipient from the To header like this, so
    # exclusion, de-duplication and resume keys must match it exactly.
    message = EmailMessage()
    message["To"] = value
    delivered = [addr for _, addr in getaddresses([str(message["To"])])]
    assert is_valid_address(value)
    assert [normalize_address(value)] == [a.lower() for a in delivered]


def test_csv_unbalanced_quote_is_an_error(tmp_path):
    p = tmp_path / "p.csv"
    p.write_text('email,name\nann@example.org,"Ann\nbo@example.org,Bo\ncy@example.org,Cy\n', encoding="utf-8")
    with pytest.raises(DataError, match="starting on line 2.*unbalanced double quote"):
        load_recipients(p)


def test_csv_quote_pair_that_swallows_rows_is_an_error(tmp_path):
    p = tmp_path / "p.csv"
    p.write_text(
        'email,name\nann@example.org,"Ann\nbo@example.org,Bo\ncy@example.org,Cy"\ndi@example.org,Di\n', encoding="utf-8"
    )
    with pytest.raises(DataError, match="row 1 .*column 'name' holds several lines"):
        load_recipients(p)


def test_csv_multiline_cells_and_inner_quotes_still_load(tmp_path):
    p = tmp_path / "p.csv"
    # Bytes, so Windows does not turn the newline inside the cell into \r\n.
    p.write_bytes(b'email,notes\nann@example.org,"line one\nline two"\nbo@example.org,O"Brien\n')
    assert load_recipients(p) == [
        {"email": "ann@example.org", "notes": "line one\nline two"},
        {"email": "bo@example.org", "notes": 'O"Brien'},
    ]


def test_validation_reports_everything(people):
    rows = [*people, {"email": "ANN@example.org", "first_name": "", "dept": "x", "id": "5"}, {"email": "bad"}]
    issues = validate_recipients(rows, {"first_name"})
    messages = [str(i) for i in issues]
    assert any("duplicate" in m and "row 5" in m for m in messages)
    assert any("warning: row 5" in m and "empty value" in m for m in messages)
    assert any("invalid email address 'bad' (no @ sign)" in m for m in messages)


def test_validation_suggests_column_names(people):
    issues = validate_recipients(people, {"firstname"})
    assert "did you mean 'first_name'" in issues[0].message
    issues = validate_recipients(people, set(), to_field="Email")
    assert "did you mean 'email'" in issues[0].message
    assert validate_recipients([], set())[0].message == "no recipients to send to"


def test_address_list(tmp_path):
    t = tmp_path / "done.txt"
    t.write_text("# responded\nAnn@Example.org\n\n", encoding="utf-8")
    assert load_address_list(t) == {"ann@example.org"}
    c = tmp_path / "done.csv"
    c.write_text("email\nbo@example.org\n", encoding="utf-8")
    assert load_address_list(c) == {"bo@example.org"}
    assert load_address_list(["Cy@example.org"]) == {"cy@example.org"}


def test_address_list_rejects_entries_that_would_exclude_nobody(tmp_path):
    t = tmp_path / "optout.txt"
    t.write_text("# opt-outs\nann@example.org\nbo@example.org, responded\ncy@example.org\tsurvey\n", encoding="utf-8")
    with pytest.raises(DataError, match="2 address list entries") as info:
        load_address_list(t)
    assert "line 3: 'bo@example.org, responded'" in str(info.value)
    assert "line 4" in str(info.value)


def test_address_list_accepts_common_formats(tmp_path):
    t = tmp_path / "optout.txt"
    t.write_text(
        "﻿# opt-outs\n  Ann <Ann@Example.org>\ncy@example.org;\n​di@example.org  # asked in May\nEd@example.org,\n",
        encoding="utf-8",
    )
    assert load_address_list(t) == {"ann@example.org", "cy@example.org", "di@example.org", "ed@example.org"}


def test_address_list_sources(tmp_path):
    a = tmp_path / "a.txt"
    a.write_text("ann@example.org\n", encoding="utf-8")
    b = tmp_path / "b.csv"
    b.write_text("email\nbo@example.org\n", encoding="utf-8")
    assert load_address_list([str(a), b]) == {"ann@example.org", "bo@example.org"}  # several files
    assert load_address_list([{"email": "Cy@example.org", "x": 1}]) == {"cy@example.org"}  # records

    class FakeFrame:
        columns = ["email"]

        def to_dict(self, orient):
            return [{"email": "di@example.org"}]

    assert load_address_list(FakeFrame()) == {"di@example.org"}
    with pytest.raises(DataError, match="no 'email' key"):
        load_address_list([{"mail": "ann@example.org"}])
    with pytest.raises(DataError, match="address list not found"):
        load_address_list(["missing.txt"])
    c = tmp_path / "c.csv"
    c.write_text("Email Address,name\nann@example.org,Ann\n", encoding="utf-8")
    with pytest.raises(DataError, match="no 'email' column"):
        load_address_list(c)


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_swallowed_rows_are_caught_with_any_line_ending(tmp_path, newline):
    text = 'email,name\nann@example.org,"Ann\nbo@example.org,Bo\ncy@example.org,Cy"\ndi@example.org,Di\n'
    p = tmp_path / "p.csv"
    p.write_bytes(text.replace("\n", newline).encode())
    with pytest.raises(DataError, match="holds several lines"):
        load_recipients(p)


def test_swallow_that_closes_on_the_next_line_is_caught(tmp_path):
    # The stray quote is in a column before the address, so only the first
    # line of the cell holds the swallowed address.
    p = tmp_path / "p.csv"
    p.write_text(
        'name,email\n"Ann Lee,ann@example.org\nBo Smith",bo@example.org\nCy,cy@example.org\n', encoding="utf-8"
    )
    with pytest.raises(DataError, match="row 1 .*column 'name' holds several lines"):
        load_recipients(p)


def test_stray_quote_in_the_header_is_an_error(tmp_path):
    p = tmp_path / "p.csv"
    p.write_text(
        'email,first_name,"notes\nann@example.org,Ann,VIP\nbo@example.org,Bo,x"\ncy@example.org,Cy,\n', encoding="utf-8"
    )
    with pytest.raises(DataError, match="column name spans several lines"):
        load_recipients(p)


def test_prose_with_addresses_in_a_multiline_cell_still_loads(tmp_path):
    p = tmp_path / "p.csv"
    p.write_text(
        'email,notes\nann@example.org,"Met at the conference.\nCc: bo@example.org, cy@example.org"\n'
        'di@example.org,"Di Lee\nAcme Corp\ndi@acme.example, +1 555 0100"\n',
        encoding="utf-8",
    )
    assert [r["email"] for r in load_recipients(p)] == ["ann@example.org", "di@example.org"]


def test_long_text_in_a_multiline_cell_loads_quickly(tmp_path):
    import time

    p = tmp_path / "p.csv"
    p.write_text('email,notes\nann@example.org,"see below\n' + "a" * 120_000 + '"\n', encoding="utf-8")
    started = time.perf_counter()
    load_recipients(p)
    assert time.perf_counter() - started < 1.0


def test_error_lines_skip_blank_lines(tmp_path):
    p = tmp_path / "p.csv"
    p.write_text('email,name\n\n\nann@example.org,"Ann\nbo@example.org,Bo\n', encoding="utf-8")
    with pytest.raises(DataError, match="starting on line 4"):
        load_recipients(p)


@pytest.mark.parametrize(
    "value",
    ["'ann@example.org'", "'ann@example.org", "ann@example.org|2024-05-01", "ann@example.org#note", "ann@example.org​"],
)
def test_annotated_or_invisible_addresses_are_invalid(value):
    assert not is_valid_address(value)


def test_exclusion_entries_from_every_source_are_cleaned_the_same_way(tmp_path):
    c = tmp_path / "x.csv"
    c.write_text("email\nann@example.org​\n", encoding="utf-8")
    assert load_address_list(c) == {"ann@example.org"}
    assert load_address_list(["bo@example.org​", None, float("nan"), b"cy@example.org"]) == {
        "bo@example.org",
        "cy@example.org",
    }
    with pytest.raises(DataError, match=r"'ann@example.org\|2024' is not a single valid address"):
        load_address_list(["ann@example.org|2024"])


def test_file_named_like_an_address_is_read_as_a_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "optout@2024.csv").write_text("email\nann@example.org\n", encoding="utf-8")
    assert load_address_list(["optout@2024.csv"]) == {"ann@example.org"}


def test_json_exclusion_records_must_all_have_the_address_key(tmp_path):
    j = tmp_path / "x.json"
    j.write_text(json.dumps([{"email": "ann@example.org"}, {"Email": "bo@example.org"}]), encoding="utf-8")
    with pytest.raises(DataError, match="row 2: no 'email' key; did you mean 'Email'"):
        load_address_list(j)


def test_text_exclusion_file_encodings(tmp_path):
    u16 = tmp_path / "u16.txt"
    u16.write_bytes("ann@example.org\r\nbo@example.org\r\n".encode("utf-16"))
    assert load_address_list(u16) == {"ann@example.org", "bo@example.org"}
    cp = tmp_path / "cp.txt"
    cp.write_bytes("Zoë <zoe@example.org>\n".encode("cp1252"))
    with pytest.raises(DataError, match="is not valid UTF-8"):
        load_address_list(cp)


def test_space_after_a_closing_quote_gets_an_accurate_hint(tmp_path):
    p = tmp_path / "p.csv"
    p.write_text('name,email\n"Ann" ,ann@example.org\n', encoding="utf-8")
    with pytest.raises(DataError, match="text follows a closing double quote"):
        load_recipients(p)


def test_deeply_nested_comment_is_invalid_not_a_crash():
    # Short enough for the length cap, but the email generator cannot write it.
    assert not is_valid_address("cy@example.org " + "(" * 250 + ")" * 250)


@pytest.mark.parametrize("char", ["\x85", "\u2028", "\x1b", "\x00"])
def test_addresses_with_control_characters_are_invalid(char):
    value = f"Ann{char}Lee <ann@example.org>"
    assert _parse_mailbox(value) == (None, f"contains a control character (U+{ord(char):04X})")
    assert not _valid_address_list(f"lee@example.org, {value}")
    assert _valid_address_list("Ann\tLee <ann@example.org>")


def test_empty_values_of_optional_fields_are_not_reported():
    rows = [{"email": "ann@example.org", "first_name": "", "dept": ""}]
    issues = validate_recipients(rows, {"first_name", "dept"}, optional_fields={"first_name"})
    assert [i.message for i in issues] == ["empty value for {dept}"]


def test_data_file_names_are_never_addresses(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(DataError, match="address list not found: optout@2024.csv"):
        load_address_list(["optout@2024.csv"])  # looks like an address, but names a data file
    (tmp_path / "optouts").write_text("ann@example.org\n", encoding="utf-8")
    with pytest.raises(DataError, match="optouts: unsupported address list type ''"):
        load_address_list(["optouts"])  # an existing file, even without a suffix
    assert load_address_list(["bo@example.org", ["cy@example.org"]]) == {"bo@example.org", "cy@example.org"}


def _send_log(path):
    from email_merge_tool.sendlog import SendLog

    with SendLog(path) as log:
        log.write(type="run", run_id="r1")
        log.write(to="ann@example.org", status="sent")
        log.write(to="Bo <bo@example.org>", status="uncertain")
        log.write(to="cy@example.org", status="failed", smtp_code=554, enhanced_status="5.7.1")
        log.write(to="di@example.org", status="bounced", smtp_code=550, enhanced_status="5.1.1")
        log.write(to="ed@example.org", status="bounced", smtp_code=550, enhanced_status="5.1.90")  # a daily limit
        log.write(to="fay@example.org", status="skipped", detail="limit reached")
        log.write(type="sending", to="gus@example.org", message_id="<1@example.org>")  # no outcome followed
    return path


def test_send_log_as_an_address_list(tmp_path):
    log = _send_log(tmp_path / "invite.jsonl")
    assert load_address_list(log) == {"ann@example.org", "bo@example.org", "gus@example.org"}
    assert load_address_list(log, statuses={"bounced"}) == {"di@example.org"}
    assert load_address_list(log, statuses={"failed", "bounced"}) == {
        "cy@example.org",
        "di@example.org",
        "ed@example.org",
    }
    assert load_address_list(log, statuses={"sent"}) == {"ann@example.org"}  # gus is uncertain, not sent
    assert load_address_list([str(log), "zed@example.org"], statuses={"uncertain"}) == {
        "bo@example.org",
        "gus@example.org",
        "zed@example.org",
    }


def test_jsonl_that_is_not_a_send_log_is_an_error(tmp_path):
    other = tmp_path / "people.jsonl"
    other.write_text(
        '{"email": "ann@example.org"}\n{"email": "bo@example.org", "status": "active"}\n', encoding="utf-8"
    )
    with pytest.raises(DataError, match="people.jsonl: not an email-merge send log"):
        load_address_list(other)
    empty = tmp_path / "new.jsonl"
    empty.write_text("", encoding="utf-8")
    assert load_address_list(empty) == set()


def test_address_column_by_case_or_single_column(tmp_path):
    cased = tmp_path / "cased.csv"
    cased.write_text("Name, Email \nAnn,ann@example.org\n", encoding="utf-8")
    assert load_address_list(cased) == {"ann@example.org"}
    single = tmp_path / "single.csv"
    single.write_text("Email Address\nbo@example.org\n", encoding="utf-8")
    assert load_address_list(single) == {"bo@example.org"}
    two = tmp_path / "two.csv"
    two.write_text("Address,name\ncy@example.org,Cy\n", encoding="utf-8")
    with pytest.raises(DataError) as caught:
        load_address_list(two)
    assert str(caught.value) == (
        f"{two}: no 'email' column; name the address column with to_field=. Columns: Address, name"
    )
    assert load_address_list(two, to_field="Address") == {"cy@example.org"}
    mailish = tmp_path / "mailish.json"
    mailish.write_text(json.dumps([{"e-mail": "di@example.org", "name": "Di"}]), encoding="utf-8")
    with pytest.raises(DataError, match=r"no 'email' column \(did you mean 'e-mail'\?\)"):
        load_address_list(mailish)


def test_semicolon_lists():
    from email_merge_tool.data import _address_list_value

    assert _address_list_value("ann@example.org; Bo <bo@example.org>") == ("ann@example.org, Bo <bo@example.org>", "")
    assert _address_list_value('"Lee; Ann" <lee@example.org>') == ('"Lee; Ann" <lee@example.org>', "")
    assert _address_list_value("ann@example.org, bo@example.org") == ("ann@example.org, bo@example.org", "")
    assert _address_list_value("ann@example.org;") == ("ann@example.org", "")
    assert _address_list_value("ann@example.org,,bo@example.org") == ("ann@example.org, bo@example.org", "")
    assert _address_list_value("Team: ann@example.org, bo@example.org;") == (
        None,
        "group syntax ('Team: a@example.org;') is not supported; list the addresses separated by commas",
    )
    assert _address_list_value("ann@example.org; bo at example.org") == (
        None,
        "'bo at example.org' is not a valid address (no @ sign); separate addresses with commas",
    )

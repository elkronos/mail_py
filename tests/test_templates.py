import copy
import dataclasses
import pickle
import re
from email import policy

import pytest

from email_merge_tool import Template, TemplateError, html_to_text, load_template
from email_merge_tool.templates import fill, placeholders


def test_fill_and_escapes():
    assert fill("Hi {name}!", {"name": "Ann"}) == "Hi Ann!"
    assert fill("literal {{name}}", {}) == "literal {name}"
    assert placeholders("{a} {{b}} {c} { d } {1x}") == {"a", "c"}


def test_css_braces_are_untouched():
    css = "<style>p { margin: 0 } a{color:red}</style><p>{name}</p>"
    assert fill(css, {"name": "Ann"}, escape_html=True) == "<style>p { margin: 0 } a{color:red}</style><p>Ann</p>"


def test_values_with_regex_metacharacters_and_numbers():
    # The old implementation used re.sub and broke on backslashes and non-strings.
    assert fill("{a} {b} {c}", {"a": r"C:\new\1", "b": 42, "c": None}) == r"C:\new\1 42 "


def test_missing_placeholder_raises():
    with pytest.raises(TemplateError, match="first"):
        fill("Dear {first}", {})


def test_html_values_are_escaped_but_text_is_not():
    t = Template(subject="Hi {n}", text="Hi {n}", html="<p>Hi {n}</p>")
    r = t.render({"email": "x@example.org", "n": "<b>&"})
    assert r.html == "<p>Hi &lt;b&gt;&amp;</p>"
    assert r.text == "Hi <b>&"
    assert r.subject == "Hi <b>&"


def test_header_injection_is_blocked():
    t = Template(subject="Hi {n}", text="x")
    with pytest.raises(TemplateError, match="line break"):
        t.render({"email": "x@example.org", "n": "a\nBcc: victim@example.org"})


def test_template_requires_body_and_subject():
    with pytest.raises(TemplateError):
        Template(subject="s")
    with pytest.raises(TemplateError):
        Template(subject="  ", text="x")
    with pytest.raises(TemplateError, match="unsupported header"):
        Template(subject="s", text="x", headers={"Foo": "1"})


def test_html_only_template_gets_text_alternative():
    t = Template(subject="s", html="<h1>Hi {n}</h1><p>Visit <a href='https://ex.org'>us</a></p><style>x{}</style>")
    r = t.render({"email": "a@example.org", "n": "Ann"})
    assert "Hi Ann" in r.text and "us (https://ex.org)" in r.text and "x{}" not in r.text


def test_load_template_with_header_block(tmp_path):
    p = tmp_path / "invite.txt"
    p.write_text("Subject: Hello {first_name}\nreply-to: team@example.org\n\nDear {first_name},\n", encoding="utf-8")
    t = load_template(p)
    assert t.name == "invite"
    assert t.subject == "Hello {first_name}"
    assert t.headers == {"Reply-To": "team@example.org"}
    assert t.text == "Dear {first_name},\n"
    assert t.fields == {"first_name"}


def test_body_starting_with_colon_is_not_a_header(tmp_path):
    p = tmp_path / "t.txt"
    p.write_text("Note: this is body text\n", encoding="utf-8")
    t = load_template(p, subject="S")
    assert t.text == "Note: this is body text\n"


def test_header_typo_is_reported(tmp_path):
    p = tmp_path / "t.txt"
    p.write_text("Subject: x\nReplyTo: a@b.org\n\nbody", encoding="utf-8")
    with pytest.raises(TemplateError, match="line 2"):
        load_template(p)


def test_missing_subject_and_file(tmp_path):
    p = tmp_path / "t.txt"
    p.write_text("body only", encoding="utf-8")
    with pytest.raises(TemplateError, match="no subject"):
        load_template(p)
    with pytest.raises(TemplateError, match="not found"):
        load_template(tmp_path / "nope.txt")


def test_text_plus_html_pair(tmp_path):
    (tmp_path / "t.txt").write_text("Subject: S\n\ntext {n}", encoding="utf-8")
    (tmp_path / "t.html").write_text("<p>html {n}</p>", encoding="utf-8")
    t = load_template(tmp_path / "t.txt", html_path=tmp_path / "t.html")
    assert t.text == "text {n}" and t.html == "<p>html {n}</p>"
    h = load_template(tmp_path / "t.html", subject="S")
    assert h.html and h.text is None


def test_html_to_text_lists():
    assert html_to_text("<ul><li>a</li><li>b</li></ul>").strip() == "- a\n\n- b"


def test_template_is_hashable_and_its_headers_are_read_only():
    t = Template(subject="Hi {n}", text="x", headers={"reply-to": "help@example.org"})
    same = Template(subject="Hi {n}", text="x", headers={"Reply-To": "help@example.org"})
    assert t == same and hash(t) == hash(same) and len({t, same}) == 1
    with pytest.raises(TypeError):
        t.headers["Bcc"] = "spy@example.org"  # type: ignore[index]
    assert dict(t.headers) == {"Reply-To": "help@example.org"}


def test_template_survives_pickle_copy_and_replace():
    t = Template(subject="Hi", text="x", headers={"X-Tag": "a"}, name="one")
    assert pickle.loads(pickle.dumps(t)) == t
    assert copy.deepcopy(t) == t
    renamed = dataclasses.replace(t, name="two")
    assert renamed.name == "two" and renamed.headers == {"X-Tag": "a"}


def test_positional_template_arguments_are_deprecated():
    with pytest.warns(DeprecationWarning, match="by position is deprecated"):
        t = Template("Hi", "body", None, {"Reply-To": "help@example.org"}, "legacy")
    assert (t.subject, t.text, t.name, dict(t.headers)) == ("Hi", "body", "legacy", {"Reply-To": "help@example.org"})
    with pytest.warns(DeprecationWarning), pytest.raises(TypeError, match="multiple values for argument 'text'"):
        Template("Hi", "body", text="other")
    with pytest.raises(TypeError, match="subject="):
        Template(text="body")


@pytest.mark.parametrize(
    ("value", "described"),
    [
        ("Ann\x00Bcc: evil@example.org", "the control character U+0000"),
        ("Ann\x1b[2J", "the control character U+001B"),
        ("Ann\x7f", "the control character U+007F"),
        ("Ann\x9b2J", "the control character U+009B"),
        ("Ann\x85Bcc: evil@example.org", "the control character U+0085"),
        ("Ann\x0bReply-To: evil@example.org", "the control character U+000B"),
        ("Ann\u2028Bcc: evil@example.org", "the line or paragraph separator U+2028"),
        ("Ann\u202egpj.exe", "the bidirectional control character U+202E"),
        ("Ann\u2066x\u2069", "the bidirectional control character U+2066"),
        ("=?utf-8?q?Ann=0D=0ABcc:_boss@example.org?=", "a line break (possible header injection) once its encoded"),
        ("=?utf-8?q?Ann=1B[2J?=", "the control character U+001B once its encoded words are decoded"),
    ],
)
def test_control_and_bidi_characters_are_refused_in_headers(value, described):
    t = Template(subject="Hi {n}", text="x", headers={"X-Name": "{n}"})
    with pytest.raises(TemplateError, match=f"Subject header would contain {re.escape(described)}"):
        t.render({"email": "a@example.org", "n": value})
    with pytest.raises(TemplateError, match=f"X-Name header would contain {re.escape(described)}"):
        Template(subject="Hi", text="x", headers={"X-Name": "{n}"}).render({"email": "a@example.org", "n": value})


def test_tab_and_marks_used_in_right_to_left_text_are_allowed_in_headers():
    t = Template(subject="Hi {n}", text="x")
    assert (
        t.render({"email": "a@example.org", "n": "Ann\tLee \u200f\u05e9\u05dc\u05d5\u05dd\u200e"}).subject
        == "Hi Ann\tLee \u200f\u05e9\u05dc\u05d5\u05dd\u200e"
    )


def test_template_with_a_control_character_in_a_header_is_refused_when_built():
    with pytest.raises(
        TemplateError, match=r"template 'memo': Subject header would contain the control character U\+000B"
    ):
        Template(subject="Hi\x0bReply-To: evil@example.org", text="x", name="memo")
    with pytest.raises(
        TemplateError, match=r"Reply-To header would contain the bidirectional control character U\+202E"
    ):
        Template(subject="Hi", text="x", headers={"Reply-To": "\u202eteam@example.org"})


def test_fallback_for_empty_values():
    assert fill("Dear {first_name|there},", {"first_name": "Ann"}) == "Dear Ann,"
    for empty in ("", "   ", None):
        assert fill("Dear {first_name|there},", {"first_name": empty}) == "Dear there,"
    assert fill("{a|}", {"a": " "}) == ""
    assert fill("<p>{org|R&D <lab>}</p>", {"org": ""}, escape_html=True) == "<p>R&amp;D &lt;lab&gt;</p>"
    assert fill("{a|b|c} {a|x, y.}", {"a": ""}) == "b|c x, y."
    assert placeholders("{a|x} {{b|y}} {c|} {d|{e}}") == {"a", "c", "e"}
    assert fill("{{first_name|there}} {{x}}", {}) == "{first_name|there} {x}"
    with pytest.raises(TemplateError, match="first_name"):
        fill("Dear {first_name|there}", {})


def test_fallback_in_subject_headers_and_html_only_template():
    t = Template(subject="Hi {n|friend}", html="<p>Hi {n|friend & co}</p>", headers={"X-Name": "{n|none}"})
    r = t.render({"email": "a@example.org", "n": ""})
    assert (r.subject, r.html, r.text.strip(), r.headers["X-Name"]) == (
        "Hi friend",
        "<p>Hi friend &amp; co</p>",
        "Hi friend & co",
        "none",
    )


def test_url_placeholders_are_percent_encoded():
    values = {"email": "ann+news@example.org", "list": "R&D #2", "empty": ""}
    assert fill("?e={email!url}&l={list!url}", values) == "?e=ann%2Bnews%40example.org&l=R%26D%20%232"
    assert fill("?x={empty!url|a b}", values) == "?x=a%20b"
    assert (
        fill('<a href="?l={list!url}">{list}</a>', values, escape_html=True)
        == '<a href="?l=R%26D%20%232">R&amp;D #2</a>'
    )
    assert fill("{{email!url}} {{email!url|x}}", values) == "{email!url} {email!url|x}"
    assert placeholders("{email!url} {list!url|x} {a!URL} {b!r}") == {"email", "list"}


def test_lint_warns_about_link_values_that_need_url_encoding():
    t = Template(
        subject="s",
        text="Unsubscribe: https://example.org/u?e={email}&n={name}\nHi {name}, https://example.org/{ok!url}",
        html='<a href="https://example.org/p?id={id}">x</a> <a href="{link}">y</a>',
        name="news",
    )
    rows = [
        {"email": "ann@example.org", "name": "Ann", "id": "1", "ok": "a b", "link": "https://x.org/?a=1&b=2"},
        {"email": "bo+news@example.org", "name": "Bo Chen", "id": "2#3", "ok": "", "link": ""},
        {"email": "cy@example.org", "name": "Cy", "id": "3", "ok": "", "link": ""},
    ]
    assert [str(i) for i in t.lint(rows) if "inside a link" in i.message] == [
        "warning: template 'news': {email} is inside a link, and 1 row(s) have a value with characters that change "
        "the link, such as row 2: 'bo+news@example.org'; write {email!url} to percent-encode the value",
        "warning: template 'news': {id} is inside a link, and 1 row(s) have a value with characters that change "
        "the link, such as row 2: '2#3'; write {id!url} to percent-encode the value",
        "warning: template 'news': {name} is inside a link, and 1 row(s) have a value with characters that change "
        "the link, such as row 2: 'Bo Chen'; write {name!url} to percent-encode the value",
    ]
    assert not [i for i in t.lint() + t.lint([rows[0], rows[2]]) if "inside a link" in i.message]


def test_display_name_values_are_quoted_in_address_headers():
    def header(header_name, template, **values):
        tpl = Template(subject="s", text="t", headers={header_name: template})
        value = tpl.render({"email": "s@example.org", **values}).headers[header_name]
        parsed = policy.default.header_factory(header_name, value)
        return value, [(a.display_name, a.addr_spec) for a in parsed.addresses]

    spam = "spam1@evil.org, spam2@evil.org,"
    assert header("Cc", "{advisor_name} <{advisor_email}>", advisor_name=spam, advisor_email="adv@example.org") == (
        '"spam1@evil.org, spam2@evil.org," <adv@example.org>',
        [(spam, "adv@example.org")],
    )
    assert header("From", "{name} <lab@example.org>", name="Lee, Ann")[1] == [("Lee, Ann", "lab@example.org")]
    boss = 'Ann "The Boss" Lee'
    assert header("Reply-To", "{name} <r@example.org>", name=boss)[1] == [(boss, "r@example.org")]
    assert header("Reply-To", '"{name}" <r@example.org>', name=boss)[1] == [(boss, "r@example.org")]
    assert header("Cc", "Lab ({note}) <lab@example.org>, {extra}", note="a) b, (c", extra="")[1] == [
        ("Lab", "lab@example.org")
    ]
    many = "Prof. Lee <lee@example.org>, dean@example.org"  # a lone placeholder may hold a list
    assert header("Cc", "{advisor}", advisor=many)[1] == [("Prof. Lee", "lee@example.org"), ("", "dean@example.org")]
    with pytest.raises(TemplateError, match=r"invalid address in Cc: 'Adv <\{a\}>' gives .*, which is not one address"):
        header("Cc", "Adv <{a}>", a="x@example.org>, <evil@evil.org")
    with pytest.raises(TemplateError, match="invalid address in Cc: '{user}@example.org' gives"):
        header("Cc", "{user}@example.org", user="a@evil.org, b")


def test_header_block_needs_a_subject_line_when_subject_is_given(tmp_path):
    letter = "Cc: Dean Lee <dean@example.org>\n\nDear {first_name},\nhi\n"
    path = tmp_path / "letter.txt"
    path.write_text(letter, encoding="utf-8")
    t = load_template(path, subject="Update")
    assert dict(t.headers) == {} and t.text == letter
    assert [str(i) for i in t.lint()] == [
        "warning: template 'letter': the text body starts with 'Cc: Dean Lee <dean@example.org>', which is sent as "
        "text, not as a header; headers go in the header block at the top of the template file, which needs a "
        "Subject: line when load_template is given subject="
    ]
    with pytest.raises(TemplateError, match="no subject"):
        load_template(path)
    path.write_text("Subject: Hi\nCc: dean@example.org\n\nbody\n", encoding="utf-8")
    t = load_template(path, subject="Other")
    assert (t.subject, dict(t.headers), t.text) == ("Hi", {"Cc": "dean@example.org"}, "body\n")
    assert t.lint() == []


def test_vertical_tab_in_header_block_is_refused(tmp_path):
    path = tmp_path / "t.txt"
    path.write_text("Subject: Hi\x0bReply-To: evil@x.org\n\nbody\n", encoding="utf-8")
    with pytest.raises(TemplateError, match="U\\+000B"):
        load_template(path)


def test_double_bom_before_header_block(tmp_path):
    path = tmp_path / "t.txt"
    path.write_text("\ufeff\ufeffSubject: Hi\nX-Campaign: spring\n\nbody\n", encoding="utf-8")
    for subject in (None, "Other"):
        t = load_template(path, subject=subject)
        assert (t.subject, dict(t.headers), t.text) == ("Hi", {"X-Campaign": "spring"}, "body\n")


def test_folded_header_line_has_a_clear_error(tmp_path):
    path = tmp_path / "t.txt"
    path.write_text("Subject: Hi\n  there\n\nbody\n", encoding="utf-8")
    with pytest.raises(TemplateError, match="line 2: headers cannot continue on the next line"):
        load_template(path)


_NEAR = "is not a placeholder and would be sent as written; did you mean {first_name}?"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "Dear {{first_name}},",
            [
                (
                    "warning",
                    "{{first_name}} produces the literal text '{first_name}'; write {first_name} to insert the value",
                )
            ],
        ),
        ("Dear { first_name },", [("error", "{ first_name } " + _NEAR)]),
        ("Dear {first-name},", [("error", "{first-name} " + _NEAR)]),
        ("Dear {First Name},", [("error", "{First Name} " + _NEAR)]),
        ("Dear {first_name.title},", [("error", "{first_name.title} " + _NEAR)]),
        ("Dear {first_name\u200b},", [("error", "{first_name\u200b} " + _NEAR)]),
        ("Dear {first_name!r},", [("error", "{first_name!r} " + _NEAR)]),
        ("Dear {{ first_name }},", [("error", "{{ first_name }} " + _NEAR)]),
        (
            "{% if vip %}Dear VIP{% endif %} {first_name}",
            [("warning", "'{% if vip %}' is Jinja syntax, which this tool does not run; it is sent as written")],
        ),
        ("p { margin: 0 } a{color:red} .x { first_name: 1 } {first_name}", []),
        ('{"first_name": "Ann", "id": 1}', []),
        ("{first_name:>10} function f() { return id; }", []),
        ("Hi {first_name|there}, {{literal}}, {email!url}", []),
    ],
)
def test_lint_reports_placeholder_syntax_from_other_tools(body, expected):
    rows = [{"email": "ann@example.org", "first_name": "Ann", "id": "1"}]
    tpl = Template(subject="s", text=body)
    assert [(i.severity, i.message) for i in tpl.lint(rows)] == expected
    assert all(i.where == "template 'default'" for i in tpl.lint(rows))
    assert tpl.lint() == [] and tpl.lint(rows, allow_literal_braces=True) == []


def test_lint_suggests_renaming_a_column_that_is_not_a_name():
    rows = [{"email": "ann@example.org", "First Name": "Ann"}]
    issues = Template(subject="Hi {First Name}", text="t").lint(rows)
    assert [i.message for i in issues] == [
        "{First Name} is not a placeholder and would be sent as written; rename the column 'First Name' to "
        "First_Name to use it"
    ]


def test_blank_bodies_are_refused_or_generated():
    for body in ({"text": ""}, {"text": "  \n"}, {"html": ""}, {"html": "<p> </p>"}, {"text": " ", "html": "<p></p>"}):
        with pytest.raises(TemplateError, match="template 'default' has an empty body"):
            Template(subject="s", **body)
    with pytest.raises(TemplateError, match="the HTML body shows no text or images; leave html out"):
        Template(subject="s", text="Hello", html="<html><body><p>&nbsp;</p></body></html>")
    t = Template(subject="s", text=" \n", html="<p>Hi {first_name}, welcome to the spring program</p>")
    assert t.text is None
    assert t.render({"email": "a@example.org", "first_name": "Ann"}).text.strip() == (
        "Hi Ann, welcome to the spring program"
    )
    assert Template(subject="s", html='<img src="https://example.org/card.png" alt="Card">').text is None


def test_lint_html_accessibility_and_image_only():
    image_only = Template(
        subject="s",
        html='<html><body><table><tr><td><a href="https://example.org/?id=1"><img src="https://example.org/b.png">'
        "</a> Hi there</td></tr></table></body></html>",
    )
    assert [i.message for i in image_only.lint()] == [
        "the HTML body is mostly images (2 word(s) of text); spam filters score image-only mail higher, and readers "
        "who block images see nothing",
        "1 <img> tag(s) have no alt attribute, so screen readers read out the file name; describe each image in alt, "
        'or use alt="" for decorative images',
        "the <html> tag has no lang attribute, so screen readers may use the wrong language; add one, such as <html "
        'lang="en">',
        "1 <table> tag(s) have no role and the HTML has no <th>, so they look like layout tables; add "
        'role="presentation" so screen readers do not announce rows and columns',
    ]
    good = Template(
        subject="s",
        html='<html lang="en"><body><table role="presentation"><tr><td><img src="logo.png" alt=""></td></tr></table>'
        "<p>Hi {first_name}, the spring results are ready to read.</p><table><tr><th>Group</th></tr></table>"
        "</body></html>",
    )
    assert good.lint() == []
    assert Template(subject="s", text="Hi", html="<p>Hi there, a short fragment</p>").lint() == []


def test_lint_placeholder_sets_differ():
    t = Template(
        subject="News for {org}",
        text="Hi {first_name}, see {link}",
        html="<h1>{org}</h1><p>Hi {first_name}, your code is {code} and {pin}</p>",
        name="news",
    )
    assert [str(i) for i in t.lint()] == [
        "warning: template 'news': the text and HTML bodies use different placeholders: only the HTML has {code}, "
        "{pin}; only the text has {link}; readers whose client shows the other version do not see these values"
    ]


def test_lint_header_like_first_line():
    t = Template(subject="s", text="\nX-Campaign: spring\n\nHello", html="\n  Reply-To: x@example.org<p>Hi</p>")
    assert [i.message.split(", which")[0] for i in t.lint()] == [
        "the text body starts with 'X-Campaign: spring'",
        "the HTML body starts with 'Reply-To: x@example.org<p>Hi</p>'",
    ]
    assert Template(subject="s", text="Note: the lab is closed\n").lint() == []

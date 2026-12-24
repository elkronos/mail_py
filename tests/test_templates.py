import copy
import dataclasses
import html
import io
import pickle
import re
import sys
from email import policy

import pytest

from email_merge_tool import Template, TemplateError, html_to_text, load_template, mail_merge, parse_template
from email_merge_tool.templates import _fill_addresses, fill, placeholders, template_sha256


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


def test_html_to_text_lists_are_tight_and_ordered_lists_numbered():
    assert html_to_text("<ul><li>a</li><li>b</li></ul>") == "- a\n- b\n"
    assert html_to_text("<ol><li>one</li><li>two</li></ol>") == "1. one\n2. two\n"
    assert html_to_text('<ol start="3"><li>c</li><li>d</li></ol>') == "3. c\n4. d\n"
    nested = "<p>Intro</p><ul><li>a</li><li>b<ul><li>b1</li></ul></li></ul><p>End</p>"
    assert html_to_text(nested) == "Intro\n\n- a\n- b\n  - b1\n\nEnd\n"


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ("<table><tr><td>A</td><td>B</td></tr></table>", "A | B\n"),
        (
            "<table><tr><th>Name</th><th>Score</th></tr><tr><td>Ann</td><td>9</td></tr></table>",
            "Name | Score\nAnn | 9\n",
        ),
        ("<table><tr><td></td><td>Only</td><td>&nbsp;</td></tr></table>", "Only\n"),
        ("<table><tr><td><table><tr><td>In</td></tr></table></td><td>Out</td></tr></table>", "In\n\nOut\n"),
        ("a<br/>b", "a\nb\n"),
        ("a<br>b</br>", "a\nb\n"),
        ("a<br><br>b", "a\n\nb\n"),
        ("<section>One</section><article>Two</article>", "One\nTwo\n"),
        ("a<hr>b", "a\n\n--------------------\n\nb\n"),
        ("<blockquote>q</blockquote>after", "q\n\nafter\n"),
        ("<pre>line1\n  line2</pre>", "line1\n  line2\n"),
        ("<div>a</div><div>b</div>", "a\nb\n"),
        ("<p>a</p><p>b</p>", "a\n\nb\n"),
        ("Hello <b>Ann</b>,\n  <i>welcome</i>.", "Hello Ann, welcome.\n"),
        ("<p>A &amp; B&nbsp;&eacute; &#8212;</p>", "A & B é —\n"),
    ],
)
def test_html_to_text_tables_breaks_and_blocks(markup, expected):
    assert html_to_text(markup) == expected


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ('<img alt="Logo" src="x.png">Text', "Logo Text\n"),
        ('<img alt="" src="x.png">Text', "Text\n"),
        ('Read <a href="https://x.org/a">the report</a> now.', "Read the report (https://x.org/a) now.\n"),
        ('<a href="mailto:a@x.org?subject=Hi">Contact us</a>', "Contact us (a@x.org)\n"),
        ('<a href="mailto:a@x.org">a@x.org</a>', "a@x.org\n"),
        ('<a href="tel:+15550100">Call</a>', "Call (+15550100)\n"),
        ('<a href="https://x.org">https://x.org</a>', "https://x.org\n"),
        ('<a href="https://x.org"><img src="b.png" alt=""></a>', "https://x.org\n"),
        ('<a href="https://x.org"><img src="b.png" alt="Shop"></a>', "Shop (https://x.org)\n"),
        ('<a href="javascript:alert(1)">x</a>', "x\n"),
        ('<a href="/relative">x</a> <a href="#top">y</a>', "x y\n"),
        ('<div style="display: none !important">hidden pre</div><p>Body</p>', "Body\n"),
        ("<div hidden><div>x</div>still hidden</div>shown", "shown\n"),
        ('<span style="mso-hide:all">Outlook hides this</span>All', "All\n"),
        ("<!--[if mso]><p>Outlook only</p><![endif]--><p>All</p>", "All\n"),
        ("<!--[if !mso]><!--><p>Others</p><!--<![endif]-->", "Others\n"),
        ("<p>a</p><script>var x = '<p>';</script><style>p { color: red }</style><template>t</template>", "a\n"),
    ],
)
def test_html_to_text_links_images_and_hidden_content(markup, expected):
    assert html_to_text(markup) == expected


def test_html_to_text_survives_a_missing_head_end_and_an_unclosed_comment():
    assert html_to_text("<html><head><title>T</title><body>Hello") == "Hello\n"
    assert html_to_text("Hi<!-- x <p>more") == "Hi\n"


NEWSLETTER = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Lab news</title>
  <style>td { padding: 0 } .btn { color: #fff }</style>
</head>
<body>
<div style="display:none;max-height:0">Spring results and the summer schedule</div>
<!--[if mso]><table role="presentation"><tr><td width="600"><![endif]-->
<table role="presentation" width="100%">
  <tr>
    <td><img src="https://example.org/logo.png" alt="Field Lab" width="120"></td>
    <td></td>
    <td><a href="https://example.org/web/42">View in browser</a></td>
  </tr>
</table>
<h1>Spring&nbsp;results</h1>
<p>Dear Ann,<br>thank you for taking part.</p>
<ol>
  <li>Survey closed with <b>412</b> answers.</li>
  <li>Interviews start in June.</li>
</ol>
<p><a href="https://example.org/report?id=7&amp;lang=en" class="btn">Read the report</a></p>
<hr>
<table role="presentation">
  <tr><td>Questions?</td><td><a href="mailto:lab@example.org?subject=Spring">Write to us</a></td></tr>
  <tr><td>Phone</td><td><a href="tel:+15550100">+15550100</a></td></tr>
</table>
<p style="font-size:12px">You get this because you joined the panel.
  <a href="https://example.org/unsubscribe?u=ann">Unsubscribe</a> &middot; <a href="#top">Top</a></p>
<!--[if mso]></td></tr></table><![endif]-->
<script>track()</script>
</body>
</html>
"""

NEWSLETTER_TEXT = """\
Field Lab | View in browser (https://example.org/web/42)

Spring results

Dear Ann,
thank you for taking part.

1. Survey closed with 412 answers.
2. Interviews start in June.

Read the report (https://example.org/report?id=7&lang=en)

--------------------

Questions? | Write to us (lab@example.org)
Phone | +15550100

You get this because you joined the panel. Unsubscribe (https://example.org/unsubscribe?u=ann) · Top
"""


def test_html_to_text_newsletter_corpus():
    assert html_to_text(NEWSLETTER) == NEWSLETTER_TEXT


def test_lint_warns_when_the_generated_text_part_is_empty():
    t = Template(subject="s", html='<img src="https://x.org/a.png">')
    notes = [issue.message for issue in t.lint()]
    assert any("plain-text part made from the HTML body is empty" in note for note in notes)
    assert not any("plain-text part" in i.message for i in Template(subject="s", html="<p>Hi</p>").lint())
    with_text = Template(subject="s", text="Hi", html='<img src="https://x.org/a.png">')
    assert not any("plain-text part" in i.message for i in with_text.lint())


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
        html='<html lang="en"><body><table role="presentation"><tr><td>'
        '<img src="https://x.org/i.png" alt=""></td></tr></table>'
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


def test_parse_template_reads_a_header_block_from_text_bytes_and_files(tmp_path):
    text = "Subject: Hello {first_name}\nReply-To: team@example.org\n\nDear {first_name},\nsee you.\n"
    expected = Template(
        subject="Hello {first_name}", text="Dear {first_name},\nsee you.\n", headers={"Reply-To": "team@example.org"}
    )
    sources = [
        text,
        text.replace("\n", "\r\n"),  # a web form's textarea
        b"\xef\xbb\xbf" + text.encode("utf-8"),
        io.StringIO(text),
        io.BytesIO(text.encode("utf-8")),
    ]
    for source in sources:
        assert parse_template(source) == expected
    path = tmp_path / "invite.txt"
    path.write_text(text, encoding="utf-8")
    with path.open("rb") as handle:
        assert parse_template(handle, name="invite") == load_template(path)
    assert parse_template("Dear {n}", subject="Hi", name="plain").name == "plain"
    with pytest.raises(TemplateError, match="template 'x': no subject"):
        parse_template("Dear {n}", name="x")
    with pytest.raises(TemplateError, match="use load_template"):
        parse_template(path)  # type: ignore[arg-type]


def test_parse_template_pairs_html_and_refuses_headers_in_it():
    t = parse_template("Subject: S\n\ntext {n}", html=b"<p>html {n}</p>", name="pair")
    assert t.text == "text {n}" and t.html == "<p>html {n}</p>"
    h = parse_template("Subject: S\n\n<p>html {n}</p>", format="html")
    assert h.html == "<p>html {n}</p>" and h.text is None
    with pytest.raises(TemplateError, match=r"template 'pair' \(html=\): put the headers in template 'pair'"):
        parse_template("Subject: S\n\ntext", html="Subject: T\n\n<p>x</p>", name="pair")
    with pytest.raises(TemplateError, match="html= pairs an HTML body with a text template"):
        parse_template("Subject: S\n\n<p>x</p>", html="<p>y</p>", format="html")
    with pytest.raises(TemplateError, match="format must be"):
        parse_template("Subject: S\n\nx", format="rtf")  # type: ignore[arg-type]


def test_load_template_encoding(tmp_path):
    path = tmp_path / "brief.txt"
    path.write_bytes("Subject: Grüße\n\nLiebe {name},\n".encode("cp1252"))
    with pytest.raises(TemplateError, match="is not valid utf-8-sig .*pass encoding="):
        load_template(path)
    assert load_template(path, encoding="cp1252").subject == "Grüße"
    with pytest.raises(TemplateError, match="is not valid utf-8 .*pass encoding="):
        parse_template(path.read_bytes(), encoding="utf-8")
    assert parse_template(path.read_bytes(), encoding="cp1252").text == "Liebe {name},\n"


def test_xhtml_is_html(tmp_path):
    path = tmp_path / "news.xhtml"
    path.write_text("Subject: S\n\n<p>Hi {n}</p>", encoding="utf-8")
    t = load_template(path)
    assert t.html == "<p>Hi {n}</p>" and t.text is None


def test_template_text_given_as_a_path_gets_a_hint():
    with pytest.raises(TemplateError, match=r"looks like template text; use parse_template\(text\)"):
        mail_merge("Subject: Hi {n}\n\nHello", [{"email": "a@example.org", "n": "Ann"}], sender="me@example.org")
    with pytest.raises(TemplateError, match="parse_template"):
        load_template("Subject: Hi\r\rHello")


def _html(markup, **values):
    """The HTML part of ``markup`` rendered with ``values``."""
    tpl = Template(subject="s", html=markup + "<p>Some words of text here.</p>")
    return tpl.render({"email": "a@x.org", **values}).html


def test_unquoted_attribute_value_with_a_space_fails_the_row():
    message = (
        "{n} fills the unquoted attribute alt= of <img>, and 'x onerror=alert(1)' contains a space; "
        'quote it in the template: alt="{n}"'
    )
    with pytest.raises(TemplateError, match=re.escape(message)):
        _html('<img alt={n} src="https://x.org/a.png">', n="x onerror=alert(1)")
    for value in ("", "a=b", "a`b", "a\tb"):
        with pytest.raises(TemplateError, match="fills the unquoted attribute alt="):
            _html('<img alt={n} src="https://x.org/a.png">', n=value)
    assert _html("<td width={w}>x</td>", w="100").startswith("<td width=100>")
    assert _html('<img alt={n} src="https://x.org/a.png">', n='Ann"<b>').startswith("<img alt=Ann&quot;&lt;b&gt; ")
    quoted = _html('<img alt="{n}" src="https://x.org/a.png">', n="x onerror=alert(1)")
    assert quoted.startswith('<img alt="x onerror=alert(1)" ')


@pytest.mark.parametrize(
    "value",
    [
        "javascript:alert(1)",
        " JaVa\tscript:alert(1)",
        "\x01javascript:x",
        "data:text/html,x",
        "/relative",
        "//evil.example/x",
        "www.example.org",
    ],
)
def test_link_values_need_a_web_mail_or_phone_scheme(value):
    link = r"\{u\} is the link in href= of <a>, and .* is not an http:, https:, mailto: or tel: URL"
    with pytest.raises(TemplateError, match=link):
        _html('<a href="{u}">x</a>', u=value)
    with pytest.raises(TemplateError, match=r"is the address in src= of <img>, .* not an http:, https: or cid: URL"):
        _html('<img src="{u}" alt="">', u=value)


def test_link_values_that_pass():
    for value in ("https://x.org/?a=1&b=2", "HTTP://x.org", "mailto:a@x.org", "tel:+15550100", ""):
        assert _html('<a href="{u}">x</a>', u=value).startswith(f'<a href="{html.escape(value)}">')
    assert _html('<img src="{u}" alt="">', u="cid:logo@x.org").startswith('<img src="cid:logo@x.org"')
    with pytest.raises(TemplateError, match="src= of <img>"):
        _html('<img src="{u}" alt="">', u="mailto:a@x.org")
    # Later in a link a value is a path or query part, and !url encodes it as one.
    assert _html('<a href="https://x.org/u/{u}">x</a>', u="javascript:1").startswith(
        '<a href="https://x.org/u/javascript:1"'
    )
    assert _html('<a href="{u!url}">x</a>', u="javascript:1").startswith('<a href="javascript%3A1"')
    assert _html("<a href={u}>x</a>", u="https://x.org").startswith("<a href=https://x.org>")
    with pytest.raises(TemplateError, match="is the link in href="):
        _html("<a href={u}>x</a>", u="javascript:alert(1)")


def test_style_values_allow_colors_and_sizes_only():
    filled = _html('<p style="color:{c}; width:{w}">x</p>', c="#ff0000", w="50%")
    assert filled.startswith('<p style="color:#ff0000; width:50%">')
    message = (
        "{c} is inside a style, and 'red;background:url(//evil)' contains ';'; only letters, digits, spaces "
        "and # . , % - are allowed there"
    )
    with pytest.raises(TemplateError, match=re.escape(message)):
        _html('<p style="color:{c}">x</p>', c="red;background:url(//evil)")
    with pytest.raises(TemplateError, match="contains '}'"):
        _html("<style>p { color: {c} }</style><p>x</p>", c="red}</style><script>")
    assert "color: blue" in _html("<style>p { color: {c} }</style><p>x</p>", c="blue")


def test_raw_inserts_trusted_html_in_text_only():
    t = Template(subject="Hi {n!raw}", text="Hi {n!raw}", html="<p>Hi {n!raw}, {n}</p>")
    r = t.render({"email": "a@x.org", "n": "<b>Ann</b>"})
    assert r.html == "<p>Hi <b>Ann</b>, &lt;b&gt;Ann&lt;/b&gt;</p>"
    assert r.text == "Hi <b>Ann</b>" and r.subject == "Hi <b>Ann</b>"
    assert t.fields == {"n"}
    with pytest.raises(TemplateError, match="line break"):
        t.render({"email": "a@x.org", "n": "a\nBcc: x@x.org"})  # header checks still apply
    in_attribute = "template 'default': {n!raw} can only be used in text, not in the alt= attribute"
    with pytest.raises(TemplateError, match=re.escape(in_attribute)):
        Template(subject="s", html='<img alt="{n!raw}" src="https://x.org/a.png"><p>words</p>')
    with pytest.raises(TemplateError, match="not in a <style> element"):
        Template(subject="s", html="<style>{n!raw}</style><p>words</p>")


@pytest.mark.parametrize(
    ("markup", "message"),
    [
        ("<div {attrs}>z</div>", "{attrs} is inside the <div> tag but not in an attribute value"),
        ('<a {name}="x">z</a>', "{name} is inside the <a> tag but not in an attribute value"),
        ("<h{level}>z</h1>", "{level} is inside the <h{level}> tag but not in an attribute value"),
        ("<{tag}>z", "{tag} is right after '<', where a tag name goes"),
    ],
)
def test_placeholder_in_a_tag_or_attribute_name_is_refused(markup, message):
    expected = f"template 'news': {message}; placeholders can fill text and attribute values only"
    with pytest.raises(TemplateError, match=re.escape(expected)):
        Template(subject="s", html=markup + "<p>words</p>", name="news")


def test_lint_warns_about_unquoted_and_script_placeholders():
    t = Template(
        subject="s",
        html=(
            '<img alt={n} src="https://x.org/a.png"><a href="#" onclick="go({id})">x</a>'
            '<script>var a = "{id}";</script><p>Some words here {n}</p>'
        ),
    )
    notes = [issue.message for issue in t.lint()]
    unquoted = (
        '{n} fills the unquoted attribute alt= of <img>, so a value with a space fails its row; quote it: alt="{n}"'
    )
    assert unquoted in notes
    assert "{id} is in the onclick= attribute of <a>; mail clients do not run scripts, and many remove them" in notes
    assert "{id} is in a <script> element; mail clients do not run scripts, and many remove them" in notes
    clean = Template(subject="s", html='<p title="{n}">{n} and more words</p>').lint()
    assert not any("unquoted" in i.message or "script" in i.message for i in clean)


def test_literal_raw_and_url_placeholders():
    assert fill("{{x!raw}} {{x!url|y}} {x!raw}", {"x": "<b>"}, escape_html=True) == "{x!raw} {x!url|y} <b>"
    assert placeholders("{{x!raw}} {y!raw|z} {w!url}") == {"y", "w"}
    assert _html("<p>{{x!raw}}</p>") == "<p>{x!raw}</p><p>Some words of text here.</p>"


@pytest.mark.parametrize(
    "markup",
    [
        "<html lang=en><head><title>T</title><body><p>Hello there</p></body></html>",
        "<head><title>T</title><p>Hello there</p>",
    ],
)
def test_html_without_an_end_tag_for_head_shows_its_text(markup):
    assert Template(subject="Hi", html=markup)
    assert html_to_text(markup).strip() == "Hello there"


def test_a_row_whose_html_is_blank_is_sent_as_text_only():
    tpl = Template(subject="Hi", text="Dear Ann", html="<p>{note}</p>")
    assert tpl.render({"email": "ann@example.org", "note": ""}).html is None
    assert tpl.render({"email": "ann@example.org", "note": "x"}).html == "<p>x</p>"


@pytest.mark.parametrize(
    ("template", "values", "filled"),
    [
        ("{netid}@example.org", {"netid": "ann.lee"}, "ann.lee@example.org"),
        ("{a}.{b}@example.org", {"a": "ann", "b": "lee"}, "ann.lee@example.org"),
        ("{email} (Dean)", {"email": "lee@example.org"}, "lee@example.org (Dean)"),
        ("{name} <{email}>", {"name": "Lee, Ann", "email": "a@example.org"}, '"Lee, Ann" <a@example.org>'),
    ],
)
def test_placeholders_in_a_bare_address(template, values, filled):
    assert _fill_addresses(template, values) == filled


def test_a_bare_address_placeholder_cannot_add_a_recipient():
    with pytest.raises(TemplateError, match="not one address"):
        _fill_addresses("{netid}@example.org", {"netid": "x@evil.example, ann"})


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 40


def _image_template(folder, src="logo.png"):
    (folder / "logo.png").write_bytes(PNG)
    (folder / "news.html").write_text(f'Subject: News\n\n<p>Hi {{name}}</p><img src="{src}" alt="Logo">')
    return load_template(folder / "news.html")


def test_a_local_image_is_sent_inside_the_message(tmp_path):
    report = mail_merge(_image_template(tmp_path), [{"email": "ann@example.org", "name": "Ann"}], sender="t@x.org")
    message = report.messages[0]
    assert message.get_content_type() == "multipart/alternative"
    related = list(message.iter_parts())[1]
    assert related.get_content_type() == "multipart/related"
    page, image = related.iter_parts()
    cid = image["Content-ID"].strip("<>")
    assert f'src="cid:{cid}"' in page.get_content()
    assert image.get_content() == PNG and image.get_content_type() == "image/png"
    assert image.get_content_disposition() == "inline" and image.get_filename() == "logo.png"
    assert message.get_body(("plain",)).get_content().split() == ["Hi", "Ann", "Logo"]


@pytest.mark.parametrize(
    ("src", "problem"),
    [
        ("missing.png", "image not found"),
        ("../logo.png", "outside the template's folder"),
        ("%2e%2e/logo.png", "outside the template's folder"),
        ("/etc/hostname", "outside the template's folder"),
    ],
)
def test_a_local_image_must_be_a_file_in_the_template_folder(tmp_path, src, problem):
    (tmp_path / "logo.png").write_bytes(PNG)
    (tmp_path / "t").mkdir()
    tpl = _image_template(tmp_path / "t", src)
    with pytest.raises(TemplateError, match=problem):
        tpl.render({"email": "ann@example.org", "name": "Ann"})


def test_web_images_are_left_alone_and_a_local_one_without_a_folder_warns(tmp_path):
    tpl = _image_template(tmp_path, "https://example.org/logo.png")
    assert tpl.render({"email": "a@x.org", "name": "Ann"}).images == {}
    tpl = Template(subject="Hi", html='<p>one two three four five</p><img src="logo.png" alt="">')
    assert any("recipients see no image" in str(i) for i in tpl.lint())


def test_an_image_change_changes_the_fingerprint(tmp_path):
    before = template_sha256(_image_template(tmp_path))
    (tmp_path / "logo.png").write_bytes(PNG + b"1")
    assert template_sha256(load_template(tmp_path / "news.html")) != before


def test_markdown_template(tmp_path):
    pytest.importorskip("markdown")
    path = tmp_path / "invite.md"
    path.write_text(
        "Subject: Hi {first_name}\n\n# Hello\n\nDear {first_name|*you*}, [go](https://x.org/?e={email!url})"
    )
    tpl = load_template(path)
    assert tpl.fields == {"first_name", "email"}
    sent = tpl.render({"email": "a+b@x.org", "first_name": "*Ann* <b>"})
    assert "<h1>Hello</h1>" in sent.html and "Dear *Ann* &lt;b&gt;," in sent.html
    assert 'href="https://x.org/?e=a%2Bb%40x.org"' in sent.html
    assert "Dear *Ann* <b>, go (https://x.org/?e=a%2Bb%40x.org)" in sent.text
    with pytest.raises(TemplateError, match="already Markdown"):
        load_template(path, html_path=path)


def test_markdown_without_the_extra_names_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "markdown", None)
    with pytest.raises(TemplateError, match=r"email-merge-tool\[markdown\]"):
        parse_template("Subject: Hi\n\nHello", format="markdown")

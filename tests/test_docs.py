"""Checks that the code shown in README.md, the docs and CONTRIBUTING.md matches the package."""

import ast
import inspect
import re
import textwrap
from pathlib import Path

import pytest

from email_merge_tool.cli import build_parser

ROOT = Path(__file__).resolve().parent.parent
PAGES = sorted({*ROOT.glob("*.md"), *ROOT.glob("docs/**/*.md"), *ROOT.glob("examples/**/*.md")})
FENCE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<fence>```+|~~~+)[ \t]*(?P<lang>[\w+-]*)[^\n]*\n(?P<body>.*?)^(?P=indent)(?P=fence)[ \t]*$",
    re.MULTILINE | re.DOTALL,
)
SHELL = {"", "bash", "sh", "shell", "console", "text", "powershell", "pwsh", "bat", "cmd"}
INCLUDE = re.compile(r'^--8<-- "(?P<path>[^"]+)"$')
OPTION = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")
LONG_OPTIONS = {o for action in build_parser()._actions for o in action.option_strings if o.startswith("--")}


def _blocks(languages):
    """Yield (page, line number of the opening fence, dedented body) for fenced blocks in these languages."""
    for page in PAGES:
        text = page.read_text(encoding="utf-8")
        for match in FENCE.finditer(text):
            if match["lang"].lower() in languages:
                yield page, text.count("\n", 0, match.start()) + 1, textwrap.dedent(match["body"])


def _command_lines():
    """Yield every documented command as a param of (arguments, command line).

    A command is a line in a shell block, with backslash continuations joined and an
    optional `$ ` prompt and `# comment` removed, that starts with `email-merge` or
    `python -m email_merge_tool`. The arguments are the words after that prefix; a
    subcommand such as `email-merge bounces ...` keeps its name as the first argument,
    and `email-merge ... --resume` stands for a command shown in full earlier.
    """
    for page, start, body in _blocks(SHELL):
        lines = body.split("\n")
        index = 0
        while index < len(lines):
            number = start + 1 + index
            line = lines[index]
            while line.endswith("\\") and index + 1 < len(lines):
                index += 1
                line = line[:-1] + " " + lines[index]
            index += 1
            command = re.sub(r"(^|\s)#.*", "", line).strip().removeprefix("$ ")
            words = command.split()
            if words[:1] == ["email-merge"]:
                args = words[1:]
            elif words[:3] == ["python", "-m", "email_merge_tool"]:
                args = words[3:]
            else:
                continue
            yield pytest.param(args, command, id=f"{page.relative_to(ROOT)}:{number}")


PYTHON = [
    pytest.param(body, id=f"{page.relative_to(ROOT)}:{line}")
    for page, line, body in _blocks({"python", "py"})
    if "--8<--" not in body
]
COMMANDS = list(_command_lines())


@pytest.mark.parametrize("code", PYTHON)
def test_python_blocks_compile_and_use_real_names(code):
    tree = ast.parse(code)  # a SyntaxError fails the test
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "email_merge_tool":
            module = __import__(node.module, fromlist=["_"])
            for alias in node.names:
                assert hasattr(module, alias.name), f"{node.module} has no {alias.name}"
                names[alias.asname or alias.name] = getattr(module, alias.name)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in names:
            target = names[func.id]
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in names:
            target = getattr(names[func.value.id], func.attr, None)
            assert target is not None, f"{func.value.id} has no attribute {func.attr}"
        else:
            continue
        params = inspect.signature(target).parameters
        if any(p.kind is p.VAR_KEYWORD for p in params.values()):
            continue
        unknown = [k.arg for k in node.keywords if k.arg is not None and k.arg not in params]
        assert not unknown, f"{ast.unparse(func)}() has no {', '.join(a + '=' for a in unknown)}"


@pytest.mark.parametrize(("args", "command"), COMMANDS)
def test_command_lines_use_existing_options(args, command):
    if args and re.fullmatch(r"[a-z][a-z0-9-]*", args[0]):
        pytest.skip("a subcommand with its own parser")
    for option in OPTION.findall(" ".join(args)):
        assert option in LONG_OPTIONS, f"{option} is not an email-merge option: {command}"


def _option_cells(page):
    """Yield the first cell of each table row in docs/cli.md, except under a `## ...Commands...` heading.

    Subcommands such as `email-merge bounces` are documented in such sections with options
    of their own parsers.
    """
    section = ""
    for line in page.splitlines():
        if line.startswith("## "):
            section = line[3:].lower()
        elif line.startswith("|") and "command" not in section:
            yield line.split("|")[1]


def test_every_option_is_documented_in_cli_page():
    page = (ROOT / "docs" / "cli.md").read_text(encoding="utf-8")
    missing = sorted(LONG_OPTIONS - set(OPTION.findall(page)) - {"--help"})
    assert not missing, f"docs/cli.md does not mention {missing}"
    unknown = sorted({o for cell in _option_cells(page) for o in OPTION.findall(cell)} - LONG_OPTIONS)
    assert not unknown, f"docs/cli.md documents {unknown}, which email-merge does not have"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: str(p.relative_to(ROOT)))
def test_snippet_includes_resolve(page):
    for number, line in enumerate(page.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if re.match(r"--8\s*<\s*--", stripped):  # pymdownx.snippets reads a marker only on its own line
            match = INCLUDE.match(stripped)
            assert match, f"line {number}: malformed snippet marker {stripped!r} (did a formatter rewrite it?)"
            assert (ROOT / match["path"]).is_file(), f"line {number}: {match['path']} does not exist"

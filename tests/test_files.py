"""Files holding personal data are owner-only and are never written through a symbolic link."""

import os
import stat

import pytest

from email_merge_tool import (
    DataError,
    DryRunTransport,
    FatalSendError,
    SMTPConfig,
    SMTPTransport,
    Template,
    assign_variants,
    design_path,
    mail_merge,
    write_assignments,
)

TPL = Template(subject="Hello {first_name}", text="Dear {first_name},\nWelcome.\n")
SENDER = "Study Team <team@example.org>"
posix = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")


@pytest.fixture(autouse=True)
def common_umask():
    previous = os.umask(0o022)  # the usual default: new files 0o644, directories 0o755
    yield
    os.umask(previous)


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def link(path, target):
    try:
        path.symlink_to(target)
    except OSError as exc:  # Windows without the right to create links
        pytest.skip(f"cannot create a symbolic link: {exc}")


def gmail():
    return SMTPTransport(SMTPConfig.from_service("gmail", "team@example.org", "app-pass"))


@posix
def test_the_send_log_and_its_new_folder_are_owner_only(people, fake_smtp, tmp_path):
    log = tmp_path / "logs" / "invite.jsonl"
    assert mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log).sent == 4
    assert (mode(log), mode(log.parent)) == (0o600, 0o700)


@posix
def test_dry_run_files_are_owner_only(people, tmp_path):
    outbox = tmp_path / "outbox"
    mail_merge(TPL, people, sender=SENDER, output_dir=outbox)
    assert mode(outbox) == 0o700
    files = list(outbox.iterdir())
    assert len(files) == 6  # four messages, the page and the list of them
    assert {mode(f) for f in files} == {0o600}


@posix
def test_the_assignment_table_is_owner_only(people, tmp_path):
    a = Template(subject="a", text="a", name="a")
    b = Template(subject="b", text="b", name="b")
    table = tmp_path / "assignments.csv"
    mail_merge([a, b], people, sender=SENDER, seed=1, assignments_path=table)
    assert mode(table) == 0o600 and mode(design_path(table)) == 0o600
    assert table.read_text(encoding="utf-8").splitlines()[0] == "address,variant,seed,block,status"


def test_a_log_that_is_a_symbolic_link_is_refused(people, fake_smtp, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n", encoding="utf-8")
    log = tmp_path / "log.jsonl"
    link(log, victim)
    with pytest.raises(DataError, match="symbolic link"):
        mail_merge(TPL, people, sender=SENDER, dry_run=False, transport=gmail(), log_path=log)
    assert victim.read_text(encoding="utf-8") == "keep me\n"
    assert fake_smtp.instances == []


def test_a_planted_link_in_the_outbox_is_not_followed(people, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n", encoding="utf-8")
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    link(outbox / "00001_ann@example.org.eml", victim)
    with pytest.raises(FatalSendError, match="symbolic link"):
        mail_merge(TPL, people, sender=SENDER, transport=DryRunTransport(outbox))
    assert victim.read_text(encoding="utf-8") == "keep me\n"


def test_an_assignment_table_link_is_replaced_not_followed(people, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n", encoding="utf-8")
    table = tmp_path / "assignments.csv"
    link(table, victim)
    a = Template(subject="a", text="a", name="a")
    b = Template(subject="b", text="b", name="b")
    # An existing table is reused, so a file at the path that is not a table stops the run.
    with pytest.raises(DataError, match="an assignment table needs a 'variant' column"):
        mail_merge([a, b], people, sender=SENDER, seed=1, assignments_path=table)
    assert table.is_symlink() and victim.read_text(encoding="utf-8") == "keep me\n"
    write_assignments(table, assign_variants(people, ["a", "b"], seed=1), seed=1, overwrite=True)
    assert not table.is_symlink() and table.read_text(encoding="utf-8").startswith("address,variant")
    assert victim.read_text(encoding="utf-8") == "keep me\n"

"""A cron report in an ordinary local chat as a report card, for the jobs that opt in (cron_report_cards)."""
import importlib
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if "conduit_push" not in sys.modules:
    _pkg = types.ModuleType("conduit_push")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["conduit_push"] = _pkg

cron_report_cards = importlib.import_module("conduit_push.cron_report_cards")
cron_bot_chat = importlib.import_module("conduit_push.cron_bot_chat")
CronStore = importlib.import_module("conduit_push.cron_store").CronStore

CHAT = "local-chat-1"
JOB = {"id": "a1b2c3d4e5f6", "name": "Morning news", "deliver": f"local:{CHAT}", "execution_id": "run-7",
       "prompt": "Summarise the news for me every morning and keep it short."}
REPORT = "Rain at 9.\n\n- Bring a coat\n- Wind tomorrow"
CARD = cron_bot_chat.HEADER.format(name="Morning news") + "\n\n"  # the first line is the apps' contract


def _module(monkeypatch, name, **names):
    module = types.ModuleType(name)
    module.__dict__.update(names)
    monkeypatch.setitem(sys.modules, name, module)
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, module)
    return module


@pytest.fixture
def hermes(monkeypatch, tmp_path):
    """Hermes' cron delivery and its local-chat note, as far as cron_report_cards uses them: the delivery
    wraps the report as Hermes does, takes its files out, redacts it and writes one note per local chat."""
    for name in ("cron", "gateway", "gateway.platforms"):
        package = types.ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    calls = types.SimpleNamespace(notes=[], refuses=False, wrap=True, home=tmp_path, others=[])

    class BasePlatformAdapter:
        @staticmethod
        def extract_media(content):
            files = [line[len("MEDIA:"):] for line in content.splitlines() if line.startswith("MEDIA:")]
            return files, "\n".join(line for line in content.splitlines() if not line.startswith("MEDIA:")).strip()

    _module(monkeypatch, "gateway.platforms.base", BasePlatformAdapter=BasePlatformAdapter)

    def deliver_to_local_chat(home, chat_id, text, *, diagnostic=False):
        if calls.refuses:
            return f"local chat {chat_id}: delivery not confirmed: storage_unavailable"
        calls.notes.append((str(home), chat_id, text, diagnostic))
        return None

    local = _module(monkeypatch, "gateway.session_cron", deliver_to_local_chat=deliver_to_local_chat)

    def _deliver_result(job, content, adapters=None, loop=None, *, for_failure=False):
        text = f"Cronjob Response: {job['name']}\n(job_id: {job['id']})\n-------------\n\n{content}\n\nTo stop or manage this job..." \
            if calls.wrap else content
        _, text = BasePlatformAdapter.extract_media(text)
        text = delivery._redact_cron_payload(text, "delivery content")
        lane = job.get("failure_deliver") or job["deliver"] if for_failure else job["deliver"]
        errors = []
        for target in (part.strip() for part in str(lane).split(",")):
            if target.startswith("local:"):
                # As Hermes' delivery loop does: by the module's name, when it delivers.
                error = sys.modules["gateway.session_cron"].deliver_to_local_chat(
                    calls.home, target[len("local:"):], text, diagnostic=for_failure)
                errors += [error] if error else []
            else:
                calls.others.append(target)
        return "; ".join(errors) or None

    delivery = _module(monkeypatch, "cron.scheduler_delivery", _deliver_result=_deliver_result,
                       _redact_cron_payload=lambda text, what: text.replace("sk-secret", "[REDACTED]"))
    # The scheduler holds the same function by value, as Hermes' does.
    scheduler = _module(monkeypatch, "cron.scheduler", _deliver_result=_deliver_result)
    calls.delivery, calls.scheduler, calls.local = delivery, scheduler, local
    calls.original = (_deliver_result, deliver_to_local_chat)
    yield calls
    cron_report_cards.uninstall()


def _opt_in(hermes, job=JOB):
    CronStore(hermes.home).set_card(job["id"], True)


def _run(hermes, job=None, report=REPORT, **kwargs):
    return hermes.delivery._deliver_result(dict(job or JOB), report, **kwargs)


def _notes(hermes):
    return [(chat, text, diagnostic) for _, chat, text, diagnostic in hermes.notes]


def _hermes_text(report=REPORT, name="Morning news", job_id="a1b2c3d4e5f6"):
    return f"Cronjob Response: {name}\n(job_id: {job_id})\n-------------\n\n{report}\n\nTo stop or manage this job..."


def test_a_job_that_opted_in_shows_its_local_chat_report_as_a_card(hermes):
    assert cron_report_cards.install()
    _opt_in(hermes)
    assert _run(hermes) is None
    # Hermes' own wrapper goes; the report is the body, whole.
    assert _notes(hermes) == [(CHAT, CARD + REPORT, False)]


def test_a_job_that_did_not_opt_in_is_delivered_as_hermes_delivers_it(hermes):
    assert cron_report_cards.install()
    assert _run(hermes) is None
    assert _notes(hermes) == [(CHAT, _hermes_text(), False)]
    # The same with the choice taken back.
    _opt_in(hermes)
    CronStore(hermes.home).set_card(JOB["id"], False)
    hermes.notes.clear()
    assert _run(hermes) is None
    assert _notes(hermes) == [(CHAT, _hermes_text(), False)]


def test_the_card_is_one_note_with_no_turn_push_or_other_delivery(hermes, monkeypatch):
    sent = []
    client = importlib.import_module("conduit_push.client")
    monkeypatch.setattr(client, "enqueue", lambda event: sent.append(event) or True)
    assert cron_report_cards.install()
    _opt_in(hermes)
    _run(hermes)
    assert len(hermes.notes) == 1 and sent == [] and hermes.others == []


def test_only_the_text_hermes_redacted_is_shown(hermes):
    assert cron_report_cards.install()
    _opt_in(hermes)
    _run(hermes, report="The key is sk-secret.")
    assert _notes(hermes) == [(CHAT, CARD + "The key is [REDACTED].", False)]


def test_files_a_report_delivers_stay_out_of_the_card_as_hermes_leaves_them_out(hermes):
    assert cron_report_cards.install()
    _opt_in(hermes)
    _run(hermes, report="Chart ready.\nMEDIA:/home/me/chart.png")
    assert _notes(hermes) == [(CHAT, CARD + "Chart ready.", False)]
    hermes.notes.clear()
    # A report that is only files has nothing to show as a card: Hermes' note stays.
    _run(hermes, report="MEDIA:/home/me/chart.png")
    (chat, text, _), = _notes(hermes)
    assert chat == CHAT and "Morning news" in text and not text.startswith("[Cron job")


def test_a_report_without_hermes_wrapper_is_the_same_card(hermes):
    hermes.wrap = False
    assert cron_report_cards.install()
    _opt_in(hermes)
    _run(hermes)
    assert _notes(hermes) == [(CHAT, CARD + REPORT, False)]


def test_a_name_with_quote_marks_or_a_secret_reads_as_the_bot_chat_note_reads_it(hermes):
    assert cron_report_cards.install()
    job = dict(JOB, name='The "daily" sk-secret')
    _opt_in(hermes)
    _run(hermes, job)
    assert _notes(hermes) == [(CHAT, "[Cron job \"The 'daily' [REDACTED]\" report: shown in the chat, no reply asked for]\n\n"
                               + REPORT, False)]


def test_a_failure_notice_is_never_a_card(hermes):
    assert cron_report_cards.install()
    _opt_in(hermes)
    assert _run(hermes, report="It failed.", for_failure=True) is None
    (chat, text, diagnostic), = _notes(hermes)
    assert diagnostic is True and "It failed." in text and not text.startswith("[Cron job")
    # Nor does a failure lane of its own change it, nor a diagnostic note outside a delivery.
    hermes.notes.clear()
    assert _run(hermes, dict(JOB, failure_deliver="local:another-chat"), report="It failed.", for_failure=True) is None
    (chat, text, diagnostic), = _notes(hermes)
    assert chat == "another-chat" and not text.startswith("[Cron job")
    hermes.notes.clear()
    sys.modules["gateway.session_cron"].deliver_to_local_chat(hermes.home, CHAT, "A diagnostic", diagnostic=True)
    assert _notes(hermes) == [(CHAT, "A diagnostic", True)]


@pytest.mark.parametrize("report", ["[SILENT]", "[SILENT] No changes", ""])
def test_a_silent_or_empty_report_is_left_as_hermes_has_it(hermes, report):
    hermes.wrap = False
    assert cron_report_cards.install()
    _opt_in(hermes)
    _run(hermes, report=report)
    assert all(not text.startswith("[Cron job") for _, text, _ in _notes(hermes))


@pytest.mark.parametrize("job", [
    {"name": ""},
    {"name": "   "},
    {"name": "cron job"},
    {"name": "a1b2c3d4e5f6"},
    {"name": "Summarise the news for me every morning and keep"},   # Hermes' name from the prompt, cut at 50
    {"name": "Summarise the news for me every morning and keep it short."[:50].strip(), "prompt": "x"},  # cut, prompt since edited
    {"name": "Morning\nnews"},
    {"name": "daily-digest", "prompt": "", "skills": ["daily-digest"]},
    {"name": "backup.sh", "prompt": "", "script": "backup.sh"},
])
def test_a_job_with_no_name_of_its_own_is_left_as_hermes_has_it(hermes, job):
    assert cron_report_cards.install()
    job = dict(JOB, **job)
    _opt_in(hermes)
    _run(hermes, job)
    (chat, text, _), = _notes(hermes)
    assert chat == CHAT and not text.startswith("[Cron job")


@pytest.mark.parametrize("job", [
    {"deliver": "local"},
    {"deliver": f"bot-chat,local:{CHAT}"},
    {"deliver": f"local:{CHAT},bot-chat:other"},
    {"deliver": "discord"},
])
def test_only_a_chat_the_job_names_and_no_bot_chat_lane_gets_a_card(hermes, job):
    assert cron_report_cards.install()
    _opt_in(hermes)
    _run(hermes, dict(JOB, **job))
    assert all(not text.startswith("[Cron job") for _, text, _ in _notes(hermes))


def test_every_local_chat_the_job_names_gets_the_card(hermes):
    assert cron_report_cards.install()
    _opt_in(hermes)
    _run(hermes, dict(JOB, deliver=f"discord, local:{CHAT}, local:second-chat"))
    assert _notes(hermes) == [(CHAT, CARD + REPORT, False), ("second-chat", CARD + REPORT, False)]
    assert hermes.others == ["discord"]


def test_a_note_written_outside_a_delivery_or_already_a_card_is_left_alone(hermes):
    assert cron_report_cards.install()
    _opt_in(hermes)
    note = sys.modules["gateway.session_cron"].deliver_to_local_chat
    note(hermes.home, CHAT, "Something else Hermes wrote", diagnostic=False)
    note(hermes.home, CHAT, CARD + "Already a card", diagnostic=False)
    assert _notes(hermes) == [(CHAT, "Something else Hermes wrote", False), (CHAT, CARD + "Already a card", False)]
    # Nor does a delivery's card leak into a note written after it.
    _run(hermes)
    note(hermes.home, CHAT, "Later", diagnostic=False)
    assert _notes(hermes)[-1] == (CHAT, "Later", False)


def test_a_note_to_a_chat_the_job_does_not_deliver_to_is_left_alone(hermes):
    assert cron_report_cards.install()
    _opt_in(hermes)
    token = cron_report_cards._delivery.set((dict(JOB), REPORT, False))
    try:
        sys.modules["gateway.session_cron"].deliver_to_local_chat(hermes.home, "another-chat", REPORT, diagnostic=False)
    finally:
        cron_report_cards._delivery.reset(token)
    assert _notes(hermes) == [("another-chat", REPORT, False)]


def test_a_text_that_does_not_hold_the_report_is_never_replaced(hermes):
    """Only what Hermes delivered is shown: a text it changed beyond its wrapper keeps Hermes' note."""
    assert cron_report_cards.install()
    _opt_in(hermes)
    sys.modules["cron.scheduler_delivery"]._redact_cron_payload = (
        lambda text, what: "Withheld" if what == "delivery content" else text)
    original = hermes.original[1]
    wrapped = sys.modules["gateway.session_cron"].deliver_to_local_chat
    assert wrapped is not original
    wrapped(hermes.home, CHAT, "Hermes' own words", diagnostic=False)
    # In a delivery whose text is not from this report:
    token = cron_report_cards._delivery.set((dict(JOB), REPORT, False))
    try:
        wrapped(hermes.home, CHAT, "Hermes' own words", diagnostic=False)
    finally:
        cron_report_cards._delivery.reset(token)
    assert [text for _, text, _ in _notes(hermes)] == ["Hermes' own words"] * 2


@pytest.mark.parametrize("job", [{"id": None}, {"id": "../x"}])
def test_a_job_without_a_usable_id_is_left_as_hermes_has_it(hermes, job):
    assert cron_report_cards.install()
    _opt_in(hermes)
    _run(hermes, dict(JOB, **job))
    assert all(not text.startswith("[Cron job") for _, text, _ in _notes(hermes))


def test_an_unreadable_choice_leaves_the_delivery_as_hermes_makes_it(hermes):
    assert cron_report_cards.install()
    _opt_in(hermes)
    (hermes.home / "conduit-cron.json").write_text("{not json")
    assert _run(hermes) is None
    assert _notes(hermes) == [(CHAT, _hermes_text(), False)]


def test_a_failing_card_never_costs_the_delivery(hermes, monkeypatch):
    assert cron_report_cards.install()
    _opt_in(hermes)

    def broken(*args, **kwargs):
        raise RuntimeError("redaction broke")

    monkeypatch.setattr(sys.modules["cron.scheduler_delivery"], "_redact_cron_payload",
                        lambda text, what: text if what == "delivery content" else broken())
    assert _run(hermes) is None
    assert _notes(hermes) == [(CHAT, _hermes_text(), False)]


def test_hermes_refusing_the_note_is_still_hermes_refusal(hermes):
    assert cron_report_cards.install()
    _opt_in(hermes)
    hermes.refuses = True
    assert _run(hermes) == f"local chat {CHAT}: delivery not confirmed: storage_unavailable"
    assert hermes.notes == []


def test_the_scheduler_alias_is_wrapped_too_and_both_hand_back(hermes):
    original, note = hermes.original
    assert cron_report_cards.install() and cron_report_cards.install()  # once per process
    _opt_in(hermes)
    assert hermes.scheduler._deliver_result is not original
    hermes.scheduler._deliver_result(dict(JOB), REPORT)
    assert _notes(hermes) == [(CHAT, CARD + REPORT, False)]
    cron_report_cards.uninstall()
    assert hermes.delivery._deliver_result is original
    assert hermes.scheduler._deliver_result is original
    assert hermes.local.deliver_to_local_chat is note


def test_unloading_puts_hermes_own_back_and_a_reload_wraps_it_once(hermes):
    original, note = hermes.original
    assert cron_report_cards.install()
    first = cron_report_cards._installed
    first_pair = hermes.delivery._deliver_result, hermes.local.deliver_to_local_chat
    cron_report_cards._installed = None  # another load: the first one's wrappers are still in place
    assert cron_report_cards.install()
    assert hermes.delivery._deliver_result.__wrapped__ is original
    assert hermes.local.deliver_to_local_chat.__wrapped__ is note
    _opt_in(hermes)
    _run(hermes)
    assert _notes(hermes) == [(CHAT, CARD + REPORT, False)]  # a card, not a card of a card
    cron_report_cards.uninstall()
    # The first load is still loaded, so its wrappers go back on (notifier#1196).
    assert (hermes.delivery._deliver_result, hermes.local.deliver_to_local_chat) == first_pair
    cron_report_cards._installed = first
    cron_report_cards.uninstall()
    assert (hermes.delivery._deliver_result, hermes.local.deliver_to_local_chat) == (original, note)


def test_a_hermes_without_the_local_note_installs_nothing(hermes, monkeypatch):
    original, _ = hermes.original
    del hermes.local.deliver_to_local_chat
    assert not cron_report_cards.supported()
    assert cron_report_cards.install() is False
    assert hermes.delivery._deliver_result is original
    cron_report_cards.uninstall()  # nothing to hand back

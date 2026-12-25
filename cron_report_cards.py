"""A cron job's report in an ordinary local chat as a report card, when its job opts in (notifier issue 1806).

Hermes delivers ``deliver: local:<chat id>`` by writing the report into that chat as a note
(gateway/session_cron.py ``deliver_to_local_chat``): no turn, no model call. The note is plain
text. In a Bot Chat the same kind of note opens with ``cron_bot_chat.HEADER``, which Conduit
for iPhone, Conduit for Android and Conduit for desktop draw as the job's report card (its
name, the first lines, the whole report a tap away).

A job that opts in (``cron_store`` ``cards``, the job's choice in the profile's
``conduit-cron.json``) gets that header on its report in a local chat. Nothing else about the
delivery changes: Hermes still writes the note, through its own door, in its own queue, and
no turn, push, timer or delivery of ours is added. An app that doesn't draw the card shows
the header line and the report as text.

Only a plain report to a named job is changed. These stay as Hermes delivers them:

- a job that hasn't opted in, and every report while the setting is unreadable;
- a failure notice (``for_failure``, or Hermes' ``diagnostic`` note);
- a report Hermes' silence rule drops, and one with nothing to show after its files are taken out;
- a job with no name of its own (Hermes names it from its prompt, skill or script);
- a lane that also delivers to a Bot Chat (cron_bot_chat writes that note) and a chat the
  job doesn't deliver to by ``local:<chat id>``.

The body is the run's report through the file filtering and redaction Hermes applies to the
note's text, and only when the text Hermes is delivering holds it: nothing Hermes didn't
deliver is shown.
"""

from __future__ import annotations

import contextvars
import functools
import importlib
import logging
import threading
from typing import Any, Callable, Optional

from . import on_duty
from .cron_store import CronStore, valid_job_id

logger = logging.getLogger(__name__)

DELIVERY = "cron.scheduler_delivery"
SCHEDULER = "cron.scheduler"
LOCAL_NOTE = "gateway.session_cron"
RESULT_METHOD = "_deliver_result"
NOTE_METHOD = "deliver_to_local_chat"
_GUARD_FLAG = "__conduit_cron_report_cards__"
# Every load's guard on duty (on_duty, notifier#1196).
ON_DUTY = "conduit_push_cron_report_cards_guards"
# Hermes names a job it was given no name from its prompt, skill or script, cut here.
HERMES_NAME_CUT = 50

# The job and the report of the delivery in progress, set around Hermes' _deliver_result so
# the note it writes knows whose report it is.
_delivery: contextvars.ContextVar[Optional[tuple[dict, Any, bool]]] = contextvars.ContextVar(
    "conduit_cron_report_card_delivery", default=None)
_lock = threading.Lock()
_installed: Optional[tuple[list[tuple[Any, Callable[..., Any], Callable[..., Any]]],
                           tuple[Any, Callable[..., Any], Callable[..., Any]]]] = None


def _module(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except Exception:  # noqa: BLE001 - a Hermes without it
        return None


def _targets(deliver: Any) -> list[str]:
    parts = deliver if isinstance(deliver, (list, tuple)) else str(deliver or "").split(",")
    return [text for text in (str(part).strip() for part in parts) if text]


def local_chats(deliver: Any) -> list[str]:
    """The chats a delivery names as ``local:<chat id>``, in its order."""
    return [text[len("local:"):].strip() for text in _targets(deliver)
            if text.lower().startswith("local:") and text[len("local:"):].strip()]


def _has_bot_chat(deliver: Any) -> bool:
    return any(text.lower() == "bot-chat" or text.lower().startswith("bot-chat:") for text in _targets(deliver))


def named(job: dict) -> bool:
    """Whether the job has a name of its own. Hermes names one from its prompt,
    skill or script (cut at HERMES_NAME_CUT) and keeps that name when the prompt is
    edited, so a name that is one of those, a line break or a cut one doesn't count."""
    own = str(job.get("name") or "").strip()
    if not own or "\n" in own:
        return False
    skills = job.get("skills")
    stand_ins = {job.get("id"), job.get("prompt"), job.get("script"),
                 skills[0] if isinstance(skills, (list, tuple)) and skills else None}
    cut = {" ".join(str(value or "").strip()[:HERMES_NAME_CUT].split()) for value in stand_ins}
    return not (HERMES_NAME_CUT - 2 <= len(own) <= HERMES_NAME_CUT
                or " ".join(own.split()) in cut | {"cron job"})


def _card(home: Any, chat: str, text: str, job: dict, report: Any) -> str:
    """``text`` as the report card's note when this job and chat are eligible, else ``text``
    as it is."""
    job_id = valid_job_id(job.get("id"))
    if (job_id is None or not isinstance(text, str) or not isinstance(report, str)
            or text.startswith("[Cron job \"")
            or chat not in local_chats(job.get("deliver", "local"))
            or _has_bot_chat(job.get("deliver", "local"))
            or not named(job)):
        return text
    from .cron_runs import is_silent

    if is_silent(report) or not CronStore(home).shows_card(job_id):
        return text
    from . import cron_bot_chat

    delivery = _module(DELIVERY)
    redact = getattr(delivery, "_redact_cron_payload", None)
    base = _module("gateway.platforms.base")
    if not callable(redact) or base is None:
        return text
    _, body = base.BasePlatformAdapter.extract_media(report)
    body = redact(body, "delivery content").strip()
    # What Hermes delivers holds the report as it filtered and redacted it, with the scheduler's
    # own wrapper around it when it adds one: no body to find is no card.
    if not body or body not in text:
        return text
    name = " ".join(str(redact(str(job["name"]), "job name")).replace('"', "'").split())
    return cron_bot_chat.HEADER.format(name=name) + "\n\n" + body if name else text


def _result_wrapper(original: Callable[..., Any]) -> Callable[..., Any]:
    def _deliver_result(job: dict, content: Any, *args: Any, **kwargs: Any) -> Any:
        token = _delivery.set((job if isinstance(job, dict) else {}, content, bool(kwargs.get("for_failure", False))))
        try:
            return original(job, content, *args, **kwargs)
        finally:
            _delivery.reset(token)

    functools.update_wrapper(_deliver_result, original)
    setattr(_deliver_result, _GUARD_FLAG, True)
    return _deliver_result


def _note_wrapper(original: Callable[..., Any]) -> Callable[..., Any]:
    def deliver_to_local_chat(home: Any, chat_id: str, text: str, *args: Any, **kwargs: Any) -> Any:
        current = _delivery.get()
        if current is not None and not current[2] and not kwargs.get("diagnostic", False):
            try:
                text = _card(home, chat_id, text, current[0], current[1])
            except Exception:  # noqa: BLE001 - the card is a presentation: the report goes as Hermes made it
                logger.debug("conduit_push: report card unavailable", exc_info=True)
        return original(home, chat_id, text, *args, **kwargs)

    functools.update_wrapper(deliver_to_local_chat, original)
    setattr(deliver_to_local_chat, _GUARD_FLAG, True)
    return deliver_to_local_chat


def _own(module: Any, method: str) -> Optional[Callable[..., Any]]:
    own = getattr(module, method, None) if module is not None else None
    # A wrapper an earlier load of the plugin left behind wraps Hermes' own.
    while callable(own) and getattr(own, _GUARD_FLAG, False):
        own = getattr(own, "__wrapped__", None)
    return own if callable(own) else None


def supported() -> bool:
    """Whether this Hermes writes a cron result into a local chat and tells us whose it is."""
    return (_own(_module(DELIVERY), RESULT_METHOD) is not None
            and _own(_module(LOCAL_NOTE), NOTE_METHOD) is not None)


def install() -> bool:
    """Puts the two wrappers on Hermes once per process; False when this Hermes has
    no local-chat note, and a report then goes as Hermes writes it."""
    global _installed
    with _lock:
        if _installed is not None:
            return True
        delivery, local = _module(DELIVERY), _module(LOCAL_NOTE)
        own_result, own_note = _own(delivery, RESULT_METHOD), _own(local, NOTE_METHOD)
        if own_result is None or own_note is None:
            logger.info("conduit_push: this Hermes has no local chat note for a cron report; no report cards")
            return False
        result_wrapper = _result_wrapper(own_result)
        on_duty.put_on(ON_DUTY, delivery, RESULT_METHOD, result_wrapper)
        results = [(delivery, own_result, result_wrapper)]
        # The scheduler binds _deliver_result by value, and may have been imported first.
        scheduler = _module(SCHEDULER)
        if scheduler is not None and scheduler is not delivery and getattr(scheduler, RESULT_METHOD, None) is own_result:
            alias = _result_wrapper(own_result)
            on_duty.put_on(ON_DUTY, scheduler, RESULT_METHOD, alias)
            results.append((scheduler, own_result, alias))
        note_wrapper = _note_wrapper(own_note)
        on_duty.put_on(ON_DUTY, local, NOTE_METHOD, note_wrapper)
        _installed = (results, (local, own_note, note_wrapper))
        return True


def uninstall() -> None:
    """Takes this load's wrappers off duty (the plugin unloads): another load's take over,
    else Hermes' own go back (on_duty)."""
    global _installed
    with _lock:
        installed, _installed = _installed, None
        if installed is not None:
            results, (local, own_note, note_wrapper) = installed
            for owner, own_result, result_wrapper in reversed(results):
                on_duty.hand_back(ON_DUTY, owner, RESULT_METHOD, own_result, result_wrapper)
            on_duty.hand_back(ON_DUTY, local, NOTE_METHOD, own_note, note_wrapper)

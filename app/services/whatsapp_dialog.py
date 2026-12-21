"""Only explicit, confirmed turns may modify an appointment or an inquiry."""

import re
from contextlib import aclosing

from fastapi import BackgroundTasks
from pydantic import EmailStr, TypeAdapter, ValidationError

from app.api.routers.followup import LeadInput, save_lead
from app.api.routers.hosted import Question, reply_events
from app.core.exceptions import AppException
from app.core.plans import MAX_QUESTION_LENGTH
from app.services.appointments import Booking, availability, reserve
from app.services.care import commands, details, manage, stamp
from app.services.hosted_chat import public_profile
from app.services.whatsapp import opted_out
from app.services.whatsapp_copy import language, say

YES = {
    "yes",
    "y",
    "confirm",
    "ہاں",
    "جی",
    "جی ہاں",
    "ہاں جی",
    "haan",
    "han",
    "ji",
    "jee",
}
NO = {"no", "n", "نہیں", "nahi", "nahin", "nai"}
CANCEL = {"cancel", "stop", "menu", "منسوخ", "روکیں", "بس", "band karo", "رکیں"}
BOOK = re.compile(
    r"\b(book(ing)?|appointments?|slots?|"
    r"بکنگ|اپائنٹمنٹ|ملاقات|وقت لینا|waqt lena|time lena)\b"
)
CALL = re.compile(
    r"\b(call ?back|call|human|agent|representative|"
    r"کال|نمائندہ|رابطہ کریں|rabta karein)\b"
)


def menu(state, profile):
    return say(state, "menu") + (
        "\n" + say(state, "callback") if profile["capture_leads"] else ""
    )


def slot_prompt(state):
    draft = state["draft"]
    start = draft["start"]
    lines = [say(state, "slots")]
    for index, slot in enumerate(draft["slots"][start : start + 6], start + 1):
        lines.append(f"{index}. {slot['label']}")
    if start + 6 < len(draft["slots"]):
        lines.append(say(state, "more"))
    return "\n".join([*lines, say(state, "stop")])


async def offer(db, target, state, profile):
    state.pop("draft", None)
    slots = await availability(db, target)
    if not slots:
        return say(state, "empty") + (
            "\n" + say(state, "callback") if profile["capture_leads"] else ""
        )
    state["draft"] = {
        "kind": "book",
        "start": 0,
        "slots": [
            {
                "id": str(s["id"]),
                "label": stamp(s["starts_at"], state.get("zone", "Asia/Karachi")),
            }
            for s in slots
        ],
    }
    return slot_prompt(state)


def lead_fields(profile):
    form = profile["lead_form"]
    fields = [
        f
        for f in ("name", "email", "message")
        if form[f] == "required" or (f == "email" and form["phone"] == "hidden")
    ]
    return fields + [q for q in form["questions"] if q["required"]]


def prompt(state):
    draft = state["draft"]
    if draft["fields"]:
        field = draft["fields"][0]
        if isinstance(field, str):
            question = say(state, field)
        else:
            question = "\n".join(
                [
                    field["label"],
                    *[f"{i}. {o}" for i, o in enumerate(field["options"], 1)],
                ]
            )
        return question + "\n" + say(state, "stop")
    if draft["kind"] == "book":
        summary = draft["label"] + "\n" + say(state, "book")
    else:
        summary = say(state, "lead", days=draft["days"])
        if draft["phone"]:
            summary += "\n" + say(state, "number")
    if draft.get("alerts"):
        return summary + "\n" + say(state, "opt")
    return summary + "\n" + say(state, "confirm")


def collect(draft, text):
    field = draft["fields"][0]
    if not text or any(ord(c) < 32 for c in text):
        return False
    if isinstance(field, dict):
        options = field["options"]
        if options and text.isdecimal() and 1 <= int(text) <= len(options):
            text = options[int(text) - 1]
        if (options and text not in options) or len(text) > 200:
            return False
        draft["answers"][field["id"]] = text
    else:
        if len(text) > {"name": 80, "topic": 160, "email": 254, "message": 500}[field]:
            return False
        if field == "email":
            try:
                text = TypeAdapter(EmailStr).validate_python(text)
            except ValidationError:
                return False
        draft[field] = text
    draft["fields"].pop(0)
    return True


async def turn(db, target, state, sender, text, client):
    profile = public_profile(target.bot, target.owner)
    text = text.strip()
    word = text.casefold().strip(" .!؟?۔")
    draft = state.get("draft")
    if not draft:
        state["lang"] = language(text, state.get("lang", 0))
    if not text or len(text) > MAX_QUESTION_LENGTH or "\x00" in text:
        return say(state, "text")
    settings = getattr(target.bot, "automation", None) or {}
    state["zone"] = settings.get("zone", "Asia/Karachi")

    if opted_out(word):
        state.pop("draft", None)
        return say(state, "off")
    if db is not None and word not in NO and (not draft or word not in CANCEL):
        result = await manage(db, target, state, client, word, profile)
        if result is not None:
            return result
    if word in CANCEL or (draft and not draft.get("fields") and word in NO):
        state.pop("draft", None)
        return say(state, "cancel") + "\n" + menu(state, profile)
    if draft:
        if draft.get("kind") == "lead" and (
            not profile["capture_leads"]
            or draft["revision"] != profile["lead_form"]["revision"]
        ):
            state.pop("draft")
            return say(state, "changed")
        if "slots" in draft:
            if word in {"more", "مزید", "aur"}:
                if draft["start"] + 6 < len(draft["slots"]):
                    draft["start"] += 6
                return slot_prompt(state)
            if not word.isdecimal() or not draft["start"] < int(word) <= min(
                len(draft["slots"]), draft["start"] + 6
            ):
                return slot_prompt(state)
            slot = draft.pop("slots")[int(word) - 1]
            draft.update(
                slot=slot["id"], label=slot["label"], fields=["name", "email", "topic"]
            )
            if draft.get("action"):
                draft["fields"] = []
                draft["summary"] = (
                    draft["old"] + " → " + draft["label"] + "\n" + say(state, "confirm")
                )
                return draft["summary"]
            if settings.get("reminder") or settings.get("missed"):
                from app.services.whatsapp_signup import cipher

                try:
                    cipher()
                    draft["alerts"] = True
                except ValueError:
                    pass
            return prompt(state)
        if draft["fields"]:
            ok = collect(draft, text)
            return ("" if ok else say(state, "retry") + "\n") + prompt(state)
        consent = draft.get("alerts") and word == "yes alerts"
        if word not in YES and not consent:
            return prompt(state)
        try:
            if draft["kind"] == "book":
                data = Booking(
                    session=state["session"],
                    slot=draft["slot"],
                    name=draft["name"],
                    email=draft["email"],
                    topic=draft["topic"],
                )
                tasks = BackgroundTasks()
                info = (
                    details(target, state, sender, client, consent)
                    if db is not None
                    else {}
                )
                result = await reserve(db, target, data, client, tasks, care=info)
                await tasks()
                response = (
                    say(state, "booked")
                    + " · "
                    + stamp(result["starts_at"], state["zone"])
                    + commands(info.get("code", ""))
                )
                state["booked"] = True
            else:
                lead = LeadInput(
                    session=state["session"],
                    slug=target.bot.hosted_slug,
                    name=draft.get("name", ""),
                    phone="+" + sender if draft["phone"] else None,
                    email=draft.get("email"),
                    message=draft.get("message"),
                    answers=draft["answers"],
                    form_revision=draft["revision"],
                    retention_days=draft["days"],
                    consent=True,
                )
                await save_lead(lead, target, db)
                response = say(state, "received")
        except AppException as exc:
            if exc.error_code == "SLOT_TAKEN":
                return (
                    say(state, "taken") + "\n" + await offer(db, target, state, profile)
                )
            if exc.status_code == 409:
                state.pop("draft")
                return say(state, "already" if draft["kind"] == "book" else "changed")
            raise
        state.pop("draft")
        return response
    if word in {
        "hi",
        "hello",
        "hey",
        "help",
        "start",
        "salam",
        "aoa",
        "assalam o alaikum",
        "assalamualaikum",
        "سلام",
        "السلام علیکم",
        "ہیلو",
        "english",
        "اردو",
        "roman urdu",
    }:
        return (
            say(state, "welcome", business=profile["display_name"])
            + "\n"
            + menu(state, profile)
        )
    if (
        CALL.search(word)
        and profile["capture_leads"]
        and not re.search(
            r"\b(call charges|phone number|call time|what|when|how much|hours|"
            r"cost|fees?|price|kitn[aiy]|فیس|قیمت)\b",
            word,
        )
    ):
        form = profile["lead_form"]
        state["draft"] = {
            "kind": "lead",
            "fields": lead_fields(profile),
            "answers": {},
            "revision": form["revision"],
            "phone": form["phone"] != "hidden",
            "days": profile["retention_days"],
        }
        return prompt(state)
    if BOOK.search(word) and not re.search(
        r"\b(fees?|cost|price|charges|فیس|قیمت|policy|cancel|reschedule|منسوخ|"
        r"duration|long|last|kitn[aiy]|کتنی|کتنا|read|author|books)\b",
        word,
    ):
        if state.get("booked"):
            return say(state, "already")
        return await offer(db, target, state, profile)
    async with aclosing(
        reply_events(Question(session=state["session"], message=text), db, target)
    ) as events:
        async for event in events:
            if event["type"] == "reply":
                reply = event["reply"]
                if reply["answered"]:
                    return reply["answer"]
                contacts = "\n".join(str(c) for c in profile["contacts"].values() if c)
                return "\n".join(
                    filter(
                        None, [say(state, "missing"), contacts, menu(state, profile)]
                    )
                )
    return say(state, "wait")

import csv
import hashlib
import io
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import (
    BaseModel,
    EmailStr,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)
from sqlalchemy import Text, cast, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.api.routers.business import ProfileInput
from app.api.routers.hosted import ChatToken, owner_bot
from app.core.database import get_db
from app.core.exceptions import AppException
from app.core.plans import account_plan
from app.core.rate_limit import rate_limit
from app.models.business import BusinessProfile
from app.models.document import Document, DocumentStatus
from app.models.hosted import Appointment, VisitorLead, VisitorQuestion
from app.models.user import User
from app.rag.hosted_answer import PRIVATE_QUESTION
from app.services.hosted_chat import (
    inbox_cutoff,
    public_target,
    session_history,
)
from app.services.lead_forms import LeadForm, form_definition, validated_answers

router = APIRouter(tags=["customer follow-up"])
DB = Annotated[AsyncSession, Depends(get_db)]
Owner = Annotated[User, Depends(get_current_active_user)]


class FollowupSettings(BaseModel):
    capture_leads: StrictBool
    show_contacts: StrictBool
    contact_preview: dict[str, str] | None = None
    public_fields: list[Literal["email", "phone", "whatsapp"]] | None = None
    lead_form: LeadForm | None = None


@router.get("/business/follow-up")
async def read_followup(db: DB, owner: Owner):
    bot = await owner_bot(db, owner)
    return {
        "capture_leads": bool(bot.lead_capture_enabled),
        "lead_form": form_definition(bot.lead_form),
        "show_contacts": bool(bot.handoff_contacts),
        "contacts": bot.handoff_contacts,
    }


@router.put("/business/follow-up")
async def save_followup(data: FollowupSettings, db: DB, owner: Owner):
    bot = await owner_bot(db, owner, lock=True)
    profile = await db.get(BusinessProfile, owner.id)
    contacts = {}
    if data.show_contacts:
        if profile is None:
            raise AppException("Save your business contact details first.", 422)
        contacts = {
            key: value
            for key, value in {
                "email": profile.contact_email,
                "phone": profile.phone,
                "whatsapp": profile.whatsapp,
            }.items()
            if value and (data.public_fields is None or key in data.public_fields)
        }
        if data.contact_preview is not None and contacts != data.contact_preview:
            raise AppException(
                "Contact details changed. Reload and review before publishing.", 409
            )
        if not contacts:
            raise AppException("Add a business email or phone number first.", 422)
    if data.lead_form is not None:
        if (
            data.lead_form.revision
            and data.lead_form.revision != form_definition(bot.lead_form)["revision"]
        ):
            raise AppException("Form settings changed. Refresh before saving.", 409)
        bot.lead_form = data.lead_form.model_dump()
    bot.lead_capture_enabled = data.capture_leads
    bot.handoff_contacts = contacts
    await db.commit()
    return {
        "capture_leads": bot.lead_capture_enabled,
        "lead_form": form_definition(bot.lead_form),
        "show_contacts": bool(contacts),
        "contacts": contacts,
    }


class VisitorSession(BaseModel):
    session: ChatToken
    slug: ChatToken | None = None
    widget_id: uuid.UUID | None = None
    origin: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def one_channel(self):
        if bool(self.slug) == bool(self.widget_id):
            raise ValueError("Choose one chat channel.")
        if self.widget_id and not self.origin:
            raise ValueError("A widget origin is required.")
        return self


async def visitor(data: VisitorSession, request: Request, db):
    ip = request.client.host if request.client else "unknown"
    await rate_limit("folio:followup:ip", ip, 12, 60)
    target = await public_target(
        db,
        data.widget_id if data.widget_id else data.slug,
        widget_origin=data.origin if data.widget_id else None,
    )
    async with session_history(target.session_key(data.session)):
        pass
    return target


class LeadInput(VisitorSession):
    retention_days: Literal[7, 30, 60, 90] = 7
    name: str = Field(default="", max_length=100)
    form_revision: str | None = Field(default=None, max_length=64)
    answers: dict[str, Annotated[str, StringConstraints(max_length=200)]] = Field(
        default_factory=dict, max_length=3
    )
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=32)
    message: str | None = Field(default=None, max_length=500)
    consent: StrictBool

    @field_validator("email", "phone", "message", mode="before")
    @classmethod
    def clean_optional(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if "\x00" in value:
                raise ValueError("Remove invalid characters from your request.")
            return value or None
        return value

    @model_validator(mode="after")
    def contact_and_consent(self):
        self.name = self.name.strip()
        if any(ord(char) < 32 for char in self.name):
            raise ValueError("Use a name without control characters.")
        self.phone = ProfileInput.phone_number(self.phone)
        if not self.consent or not (self.email or self.phone):
            raise ValueError("Consent and an email or phone number are required.")
        return self


@router.post("/hosted/leads", status_code=201)
async def capture_lead(data: LeadInput, request: Request, db: DB):
    target = await visitor(data, request, db)
    return await save_lead(data, target, db)


async def save_lead(data: LeadInput, target, db: DB):
    await db.refresh(target.bot, with_for_update=True)
    if not target.bot.lead_capture_enabled:
        raise AppException("Callback requests are unavailable.", 404)
    await rate_limit("folio:followup:bot", str(target.bot.id), 30, 3600)
    answers = validated_answers(target.bot.lead_form, data)
    # Never extend consent for an older widget or a plan change during a session.
    days = min(data.retention_days, account_plan(target.owner)[1].retention_days)
    now = datetime.now(UTC)
    values = {
        "id": uuid.uuid4(),
        "bot_id": target.bot.id,
        "source_channel": "whatsapp"
        if target.surface == "whatsapp"
        else ("widget" if target.widget_origin else "hosted"),
        "source_origin": target.widget_origin,
        "session_hash": hashlib.sha256(data.session.encode()).hexdigest(),
        "name": data.name,
        "answers": answers,
        "email": str(data.email) if data.email else None,
        "phone": data.phone,
        "message": data.message,
        "consented_at": now,
        "expires_at": now + timedelta(days=days),
    }
    statement = insert(VisitorLead).values(**values)
    await db.execute(
        statement.on_conflict_do_update(
            constraint="uq_lead_bot_session",
            set_={
                **{
                    key: value
                    for key, value in values.items()
                    if key not in ("id", "bot_id", "session_hash")
                },
                "needs_follow_up": True,
            },
        )
    )
    await db.commit()
    return {"status": "received", "retention_days": days}


class FeedbackInput(VisitorSession):
    question_id: uuid.UUID
    helpful: StrictBool


@router.post("/hosted/feedback", status_code=204)
async def answer_feedback(data: FeedbackInput, request: Request, db: DB):
    target = await visitor(data, request, db)
    question = await db.scalar(
        select(VisitorQuestion)
        .where(
            VisitorQuestion.id == data.question_id,
            VisitorQuestion.bot_id == target.bot.id,
            VisitorQuestion.session_hash
            == hashlib.sha256(data.session.encode()).hexdigest(),
            VisitorQuestion.created_at >= inbox_cutoff(),
        )
        .with_for_update()
    )
    if question is None:
        raise AppException("This answer is no longer available for feedback.", 404)
    question.feedback_helpful = data.helpful
    await db.commit()
    return Response(status_code=204)


class FollowupState(BaseModel):
    needs_follow_up: StrictBool


@router.put("/bot/questions/{question_id}/follow-up")
async def mark_question(
    question_id: uuid.UUID, data: FollowupState, db: DB, owner: Owner
):
    bot = await owner_bot(db, owner)
    row = await db.scalar(
        select(VisitorQuestion)
        .where(
            VisitorQuestion.id == question_id,
            VisitorQuestion.bot_id == bot.id,
            VisitorQuestion.created_at >= inbox_cutoff(),
        )
        .with_for_update()
    )
    if row is None:
        raise AppException("Inquiry not found.", 404)
    row.needs_follow_up = data.needs_follow_up
    await db.commit()
    return {"needs_follow_up": row.needs_follow_up}


def lead_query(bot_id, q="", channel="all", status="all"):
    lead = VisitorLead
    query = select(lead).where(lead.bot_id == bot_id, lead.expiry() > datetime.now(UTC))
    if q.strip():
        query = query.where(
            or_(
                *(
                    col.icontains(q.strip(), autoescape=True)
                    for col in (
                        lead.name,
                        lead.email,
                        lead.phone,
                        lead.message,
                        cast(lead.answers, Text),
                        lead.owner_note,
                    )
                )
            )
        )
    if channel != "all":
        query = query.where(
            lead.source_channel.is_(None)
            if channel == "unknown"
            else lead.source_channel == channel
        )
    if status in ("pending", "handled"):
        query = query.where(lead.needs_follow_up.is_(status == "pending"))
    elif status == "due":
        query = query.where(lead.needs_follow_up, lead.remind_at <= datetime.now(UTC))
    elif status != "all":
        query = query.where(lead.followup_stage == status)
    return query


def lead_dict(row):
    return {
        "expires_at": row.expires_at or row.created_at + timedelta(days=7),
        "stage": row.followup_stage or ("new" if row.needs_follow_up else "resolved"),
        **{
            key: getattr(row, key)
            for key in (
                "id",
                "name",
                "email",
                "phone",
                "message",
                "created_at",
                "needs_follow_up",
                "consented_at",
                "source_channel",
                "source_origin",
                "answers",
                "owner_note",
                "remind_at",
            )
        },
    }


@router.get("/bot/leads")
async def read_leads(db: DB, owner: Owner, status: str = "all"):
    bot = await owner_bot(db, owner)
    rows = await db.scalars(
        lead_query(bot.id, status=status)
        .order_by(VisitorLead.created_at.desc(), VisitorLead.id.desc())
        .limit(100)
    )
    return [lead_dict(row) for row in rows]


@router.get("/bot/inbox")
async def inbox(
    db: DB,
    owner: Owner,
    q: Annotated[str, Query(max_length=240)] = "",
    channel: str = "all",
    status: str = "all",
    offset: Annotated[int, Query(ge=0)] = 0,
):
    bot = await owner_bot(db, owner)
    base = lead_query(bot.id, q, channel).subquery()
    total, pending, due = (
        await db.execute(
            select(
                func.count(),
                func.count().filter(base.c.needs_follow_up),
                func.count().filter(
                    base.c.needs_follow_up, base.c.remind_at <= datetime.now(UTC)
                ),
            ).select_from(base)
        )
    ).one()
    query = lead_query(bot.id, q, channel, status)
    matched = await db.scalar(select(func.count()).select_from(query.subquery()))
    rows = await db.scalars(
        query.order_by(VisitorLead.created_at.desc(), VisitorLead.id.desc())
        .offset(offset)
        .limit(25)
    )
    return {
        "items": [lead_dict(row) for row in rows],
        "total": total,
        "pending": pending,
        "due": due,
        "matched": matched,
    }


class LeadUpdate(FollowupState):
    stage: Literal["new", "contacted", "waiting", "resolved", "closed"] | None = None
    owner_note: str | None = Field(None, max_length=1000)
    remind_at: datetime | None = None


@router.put("/bot/leads/{lead_id}/follow-up")
async def mark_lead(lead_id: uuid.UUID, data: LeadUpdate, db: DB, owner: Owner):
    bot = await owner_bot(db, owner)
    row = await db.scalar(
        select(VisitorLead)
        .where(
            VisitorLead.id == lead_id,
            VisitorLead.bot_id == bot.id,
            VisitorLead.expiry() > datetime.now(UTC),
        )
        .with_for_update()
    )
    if row is None:
        raise AppException("Callback request not found.", 404)
    row.followup_stage = data.stage or ("new" if data.needs_follow_up else "resolved")
    row.needs_follow_up = row.followup_stage not in ("resolved", "closed")
    if "owner_note" in data.model_fields_set:
        row.owner_note = data.owner_note
    if "remind_at" in data.model_fields_set:
        if data.remind_at and (
            not data.remind_at.tzinfo
            or not datetime.now(UTC)
            < data.remind_at
            < (row.expires_at or row.created_at + timedelta(days=7))
        ):
            raise AppException(
                "Choose a future reminder before this inquiry expires.", 422
            )
        row.remind_at = data.remind_at
    if not row.needs_follow_up:
        row.remind_at = None
    await db.commit()
    return {"needs_follow_up": row.needs_follow_up}


@router.delete("/bot/leads/{lead_id}", status_code=204)
async def remove_lead(lead_id: uuid.UUID, db: DB, owner: Owner):
    bot = await owner_bot(db, owner)
    await db.execute(
        delete(VisitorLead).where(
            VisitorLead.id == lead_id,
            VisitorLead.bot_id == bot.id,
        )
    )
    await db.commit()
    return Response(status_code=204)


def csv_cell(value):
    text = "" if value is None else str(value)
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r")):
        return "'" + text
    return text


@router.get("/bot/inquiries.csv")
async def export_inquiries(
    db: DB,
    owner: Owner,
    scope: Literal["all", "leads", "questions"] = Query(default="all"),
    q: str = "",
    status: str = "all",
    channel: str = "all",
    ids: Annotated[list[uuid.UUID] | None, Query()] = None,
):
    bot = await owner_bot(db, owner)
    questions = (
        []
        if scope == "leads"
        else list(
            await db.scalars(
                select(VisitorQuestion)
                .where(
                    VisitorQuestion.bot_id == bot.id,
                    VisitorQuestion.created_at >= inbox_cutoff(),
                )
                .order_by(VisitorQuestion.created_at.desc())
                .limit(10_001)
            )
        )
    )
    leads = (
        []
        if scope == "questions"
        else list(
            await db.scalars(
                lead_query(bot.id, q, channel, status)
                .where(VisitorLead.id.in_(ids) if ids is not None else True)
                .order_by(VisitorLead.created_at.desc())
                .limit(10_001)
            )
        )
    )
    if len(questions) + len(leads) > 10_000:
        raise AppException(
            "This export is too large. Contact support for an export.", 422
        )
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Type",
            "Created UTC",
            "Question or message",
            "Name",
            "Email",
            "Phone",
            "Answered",
            "Needs follow-up",
            "Business question answers",
            "Capture channel",
            "Capture website origin",
        ]
    )
    for row in questions:
        writer.writerow(
            [
                csv_cell(value)
                for value in (
                    "question",
                    row.created_at.isoformat(),
                    row.question,
                    "",
                    "",
                    "",
                    row.answered,
                    row.needs_follow_up,
                    "",
                    "",
                    "",
                )
            ]
        )
    for row in leads:
        writer.writerow(
            [
                csv_cell(value)
                for value in (
                    "callback",
                    row.created_at.isoformat(),
                    row.message,
                    row.name,
                    row.email,
                    row.phone,
                    "",
                    row.needs_follow_up,
                    " | ".join(
                        f"{item['label']}: {item['answer']}" for item in row.answers
                    ),
                    row.source_channel or "unknown",
                    row.source_origin or "",
                )
            ]
        )
    return Response(
        content="\ufeff" + output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": (
                'attachment; filename="folio-leads.csv"'
                if scope == "leads"
                else 'attachment; filename="folio-inquiries.csv"'
            ),
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/business/insights")
async def insights(db: DB, owner: Owner):
    bot = await owner_bot(db, owner)
    query = select(
        func.count(VisitorQuestion.id),
        func.count(VisitorQuestion.id).filter(VisitorQuestion.answered.is_(True)),
        func.count(VisitorQuestion.id).filter(
            VisitorQuestion.needs_follow_up.is_(True)
        ),
        func.count(VisitorQuestion.id).filter(
            VisitorQuestion.feedback_helpful.is_(False)
        ),
    ).where(
        VisitorQuestion.bot_id == bot.id, VisitorQuestion.created_at >= inbox_cutoff()
    )
    total, answered, follow_up, unhelpful = (await db.execute(query)).one()
    lead_count, pending_leads, reminders_due = (
        await db.execute(
            select(
                func.count(VisitorLead.id),
                func.count(VisitorLead.id).filter(
                    VisitorLead.needs_follow_up.is_(True)
                ),
                func.count().filter(
                    VisitorLead.needs_follow_up,
                    VisitorLead.remind_at <= datetime.now(UTC),
                ),
            ).where(
                VisitorLead.bot_id == bot.id, VisitorLead.expiry() > datetime.now(UTC)
            )
        )
    ).one()
    failed_sources = await db.scalar(
        select(func.count(Document.id)).where(
            Document.user_id == owner.id, Document.status == DocumentStatus.FAILED
        )
    )
    missing = await db.execute(
        select(
            VisitorQuestion.question,
            func.count().label("count"),
        )
        .where(
            VisitorQuestion.bot_id == bot.id,
            VisitorQuestion.created_at >= inbox_cutoff(),
            VisitorQuestion.answered.is_(False),
            VisitorQuestion.question != PRIVATE_QUESTION,
        )
        .group_by(VisitorQuestion.question)
        .order_by(func.count().desc())
        .limit(8)
    )
    channels = await db.execute(
        select(VisitorLead.source_channel, func.count())
        .where(VisitorLead.bot_id == bot.id, VisitorLead.expiry() > datetime.now(UTC))
        .group_by(VisitorLead.source_channel)
    )
    upcoming = await db.scalar(
        select(func.count(Appointment.id)).where(
            Appointment.bot_id == bot.id,
            Appointment.email.is_not(None),
            Appointment.starts_at > datetime.now(UTC),
            Appointment.outcome.is_distinct_from("cancelled"),
        )
    )
    now = datetime.now(UTC)
    recent, prior = (
        await db.execute(
            select(
                func.count().filter(
                    VisitorQuestion.created_at >= now - timedelta(days=3)
                ),
                func.count().filter(
                    VisitorQuestion.created_at < now - timedelta(days=3)
                ),
            ).where(
                VisitorQuestion.bot_id == bot.id,
                VisitorQuestion.created_at >= now - timedelta(days=6),
            )
        )
    ).one()
    return {
        "inquiry_channels": {key or "unknown": value for key, value in channels},
        "upcoming": upcoming,
        "recent_questions": recent,
        "prior_questions": prior,
        "window_days": 7,
        "recorded_questions": total,
        "answered": answered,
        "unanswered": total - answered,
        "needs_follow_up": follow_up,
        "unhelpful_feedback": unhelpful,
        "leads": lead_count,
        "reminders_due": reminders_due,
        "failed_sources": failed_sources,
        "leads_to_follow_up": pending_leads,
        "unanswered_questions": [{"question": q, "count": n} for q, n in missing],
    }

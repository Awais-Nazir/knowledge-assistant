"""Bounded owner-defined lead forms. Contact/consent rules cannot be overridden."""

import hashlib
import json
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

from app.core.exceptions import AppException

Mode = Literal["hidden", "optional", "required"]


class LeadQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9_-]{1,40}$")
    label: str = Field(min_length=2, max_length=80)
    kind: Literal["text", "choice"] = "text"
    required: StrictBool = False
    options: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("label", "options", mode="before")
    @classmethod
    def clean_strings(cls, value):
        def clean(text):
            if not isinstance(text, str):
                raise ValueError("Use plain text.")
            text = text.strip()
            if not text or len(text) > 80 or any(ord(c) < 32 for c in text):
                raise ValueError("Use non-empty plain text up to 80 characters.")
            return text

        return (
            [clean(text) for text in value] if isinstance(value, list) else clean(value)
        )

    @model_validator(mode="after")
    def valid_options(self):
        if self.kind == "choice" and not self.options:
            raise ValueError("Dropdown questions need at least one option.")
        if self.kind == "text" and self.options:
            raise ValueError("Text questions cannot have dropdown options.")
        if len({s.casefold() for s in self.options}) != len(self.options):
            raise ValueError("Dropdown options must be unique.")
        return self


class LeadForm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    heading: str = Field(default="Request a callback", min_length=2, max_length=100)
    confirmation: str = Field(
        default="Your request was saved for the business.", min_length=2, max_length=250
    )
    name: Mode = "required"
    email: Mode = "optional"
    phone: Mode = "optional"
    message: Mode = "optional"
    questions: list[LeadQuestion] = Field(default_factory=list, max_length=3)
    revision: str | None = Field(default=None, max_length=64, exclude=True)

    @field_validator("heading", "confirmation", mode="before")
    @classmethod
    def clean_copy(cls, value):
        if not isinstance(value, str) or any(ord(c) < 32 for c in value):
            raise ValueError("Use plain text without control characters.")
        return value.strip()

    @model_validator(mode="after")
    def valid_form(self):
        if self.email == self.phone == "hidden":
            raise ValueError("Keep email or phone available so you can follow up.")
        if len({q.id for q in self.questions}) != len(self.questions):
            raise ValueError("Question IDs must be unique.")
        if len({q.label.casefold() for q in self.questions}) != len(self.questions):
            raise ValueError("Question labels must be unique.")
        return self


def form_definition(stored):
    data = LeadForm.model_validate(stored or {}).model_dump()
    revision = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[
        :24
    ]
    return {**data, "revision": revision}


def validated_answers(form, data):
    expected = form_definition(form)
    default = form_definition({})
    if data.form_revision != expected["revision"] and (
        data.form_revision is not None or expected["revision"] != default["revision"]
    ):
        raise AppException(
            "This form changed. Open a new chat and try again.",
            409,
            "LEAD_FORM_CHANGED",
        )
    for field in ("name", "email", "phone", "message"):
        value = getattr(data, field)
        if expected[field] == "required" and not value:
            raise AppException(
                f"{field.capitalize()} is required by this business.", 422
            )
        if expected[field] == "hidden" and value:
            raise AppException(f"This form does not request {field}.", 422)
    questions = {q["id"]: q for q in expected["questions"]}
    if set(data.answers) - set(questions):
        raise AppException("This form contains an unknown question.", 422)
    answers = []
    for key, question in questions.items():
        answer = data.answers.get(key, "").strip()
        if "\x00" in answer or any(ord(c) < 32 for c in answer):
            raise AppException(
                "Use plain text answers without control characters.", 422
            )
        if question["required"] and not answer:
            raise AppException(f"Answer required: {question['label']}", 422)
        if (
            answer
            and question["kind"] == "choice"
            and answer not in question["options"]
        ):
            raise AppException(f"Choose a listed option: {question['label']}", 422)
        if answer:
            answers.append({"id": key, "label": question["label"], "answer": answer})
    return answers

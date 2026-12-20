"""Provider-neutral transactional delivery; no credentials or payloads in errors."""

import copy
import smtplib
import ssl
from contextlib import closing
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import getaddresses
from typing import Literal

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import settings

EmailKind = Literal["auth", "notification"]


class EmailDeliveryError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__("Email delivery failed (" + code + ")")


def one_address(header: str) -> str:
    if not header or "\r" in header or "\n" in header:
        raise ValueError("Configure one valid email address")
    addresses = getaddresses([header])
    if len(addresses) != 1:
        raise ValueError("Configure one valid email address")
    address = addresses[0][1]
    parsed = Address(addr_spec=address)
    if not parsed.username or not parsed.domain:
        raise ValueError("Configure one valid email address")
    return address


def sender_for(kind: EmailKind = "notification") -> str:
    if kind not in {"auth", "notification"}:
        raise ValueError("Unsupported email purpose")
    if settings.EMAIL_PROVIDER == "smtp":
        return settings.SMTP_FROM
    return (
        settings.AUTH_EMAIL_FROM if kind == "auth" else settings.NOTIFICATION_EMAIL_FROM
    )


def email_ready(kind: EmailKind = "notification") -> bool:
    if settings.EMAIL_PROVIDER == "smtp":
        return bool(settings.SMTP_HOST and settings.SMTP_FROM)
    try:
        one_address(sender_for(kind))
        if settings.EMAIL_REPLY_TO:
            one_address(settings.EMAIL_REPLY_TO)
        return bool(settings.AWS_DEFAULT_REGION.strip())
    except (TypeError, ValueError):
        return False


def ses_client():
    options = {}
    access = settings.AWS_ACCESS_KEY_ID.get_secret_value()
    secret = settings.AWS_SECRET_ACCESS_KEY.get_secret_value()
    session = settings.AWS_SESSION_TOKEN.get_secret_value()
    if bool(access) != bool(secret) or (session and not access):
        raise EmailDeliveryError("CREDENTIAL_CONFIGURATION")
    if access:
        options.update(aws_access_key_id=access, aws_secret_access_key=secret)
        if session:
            options["aws_session_token"] = session
    # With no explicit keys, retain the SDK role/temporary-credential chain.
    return boto3.client(
        "sesv2",
        region_name=settings.AWS_DEFAULT_REGION.strip(),
        config=Config(
            connect_timeout=5,
            read_timeout=10,
            retries={"mode": "standard", "total_max_attempts": 1},
        ),
        **options,
    )


def send_email(
    message: EmailMessage, *, kind: EmailKind = "notification"
) -> str | None:
    if not email_ready(kind):
        raise EmailDeliveryError("NOT_CONFIGURED")
    prepared = copy.deepcopy(message)
    if "From" in prepared:
        prepared.replace_header("From", sender_for(kind))
    else:
        prepared["From"] = sender_for(kind)
    if settings.EMAIL_REPLY_TO:
        if "Reply-To" in prepared:
            prepared.replace_header("Reply-To", settings.EMAIL_REPLY_TO)
        else:
            prepared["Reply-To"] = settings.EMAIL_REPLY_TO
    if settings.EMAIL_PROVIDER == "smtp":
        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=20) as smtp:
            smtp.ehlo()
            if settings.SMTP_STARTTLS:
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            if settings.SMTP_USERNAME:
                smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
            smtp.send_message(prepared)
        return None

    try:
        if (
            len(prepared.get_all("To", [])) != 1
            or prepared.get("Cc")
            or prepared.get("Bcc")
        ):
            raise ValueError("Transactional delivery requires one recipient")
        recipient = one_address(str(prepared["To"]))
        one_address(str(prepared["From"]))
        if any(prepared.iter_attachments()):
            raise ValueError("Attachments are not supported for transactional mail")
        body = {}
        for preference, label in [("plain", "Text"), ("html", "Html")]:
            part = prepared.get_body(preferencelist=(preference,))
            if part:
                body[label] = {"Data": part.get_content(), "Charset": "UTF-8"}
        if not body or not prepared.get("Subject"):
            raise ValueError("Transactional mail requires a subject and body")
    except (TypeError, ValueError):
        raise EmailDeliveryError("INVALID_MESSAGE") from None

    request = {
        "FromEmailAddress": str(prepared["From"]),
        "Destination": {"ToAddresses": [recipient]},
        "Content": {
            "Simple": {
                "Subject": {"Data": str(prepared["Subject"]), "Charset": "UTF-8"},
                "Body": body,
            }
        },
    }
    if prepared.get("Reply-To"):
        request["ReplyToAddresses"] = [one_address(str(prepared["Reply-To"]))]
    try:
        with closing(ses_client()) as client:
            result = client.send_email(**request)
        return result["MessageId"]
    except ClientError as exc:
        known = {
            "AccessDenied",
            "AccessDeniedException",
            "InvalidClientTokenId",
            "SignatureDoesNotMatch",
            "ExpiredToken",
            "MessageRejected",
            "MailFromDomainNotVerifiedException",
            "AccountSuspendedException",
            "SendingPausedException",
            "TooManyRequestsException",
            "Throttling",
            "ServiceUnavailable",
            "InternalFailure",
            "ValidationException",
            "NotFoundException",
            "BadRequestException",
        }
        code = exc.response.get("Error", {}).get("Code", "")
        raise EmailDeliveryError(code if code in known else "SES_ERROR") from None
    except BotoCoreError:
        raise EmailDeliveryError("SES_CONNECTION_OR_CREDENTIALS") from None

from email.message import EmailMessage
from unittest import TestCase
from unittest.mock import MagicMock, patch

import boto3
from botocore.exceptions import ClientError, NoCredentialsError
from botocore.stub import Stubber
from pydantic import SecretStr

from app.core.config import settings
from app.services.email import EmailDeliveryError, email_ready, send_email, ses_client


class EmailDeliveryTests(TestCase):
    def setUp(self):
        self.enterContext(
            patch.multiple(
                settings,
                EMAIL_PROVIDER="ses",
                AWS_DEFAULT_REGION="us-east-1",
                AUTH_EMAIL_FROM="Folio Accounts <accounts@saswares.com>",
                NOTIFICATION_EMAIL_FROM="Folio <hello@saswares.com>",
                EMAIL_REPLY_TO="support@saswares.com",
                AWS_ACCESS_KEY_ID=SecretStr(""),
                AWS_SECRET_ACCESS_KEY=SecretStr(""),
                AWS_SESSION_TOKEN=SecretStr(""),
            )
        )
        self.client = MagicMock()
        self.client.__enter__.return_value = self.client
        self.client.send_email.return_value = {"MessageId": "fixture-message"}

    def message(self):
        message = EmailMessage()
        message["To"] = "Fixture <owner@example.com>"
        message["From"] = "untrusted@example.com"
        message["Subject"] = "Folio test"
        message.set_content("Plain text message")
        message.add_alternative("<p>HTML message</p>", subtype="html")
        return message

    def test_auth_and_notification_senders_are_selected_by_server(self):
        for kind, sender in [
            ("auth", "Folio Accounts <accounts@saswares.com>"),
            ("notification", "Folio <hello@saswares.com>"),
        ]:
            message = self.message()
            with patch("app.services.email.ses_client", return_value=self.client):
                self.assertEqual(send_email(message, kind=kind), "fixture-message")
            sent = self.client.send_email.call_args.kwargs
            self.assertEqual(sent["FromEmailAddress"], sender)
            self.assertEqual(sent["ReplyToAddresses"], ["support@saswares.com"])
            self.assertEqual(
                sent["Destination"], {"ToAddresses": ["owner@example.com"]}
            )
            self.assertIn("Text", sent["Content"]["Simple"]["Body"])
            self.assertIn("Html", sent["Content"]["Simple"]["Body"])
            self.assertEqual(str(message["From"]), "untrusted@example.com")

    def test_unconfigured_delivery_does_not_call_provider(self):
        with (
            patch.object(settings, "AWS_DEFAULT_REGION", ""),
            patch("app.services.email.ses_client") as factory,
        ):
            self.assertFalse(email_ready())
            with self.assertRaises(EmailDeliveryError):
                send_email(self.message())
            factory.assert_not_called()

    def test_invalid_sender_or_reply_configuration_is_not_ready(self):
        for key, value in [
            ("AUTH_EMAIL_FROM", "one@example.com, two@example.com"),
            ("AUTH_EMAIL_FROM", "invalid"),
            ("EMAIL_REPLY_TO", "\r\nBcc: attacker@example.com"),
        ]:
            with self.subTest(setting=key), patch.object(settings, key, value):
                self.assertFalse(email_ready("auth"))

    def test_recipients_and_attachments_cannot_expand_a_transactional_send(self):
        for variant in ["to", "cc", "bcc", "attachment"]:
            message = self.message()
            if variant == "to":
                message.replace_header("To", "one@example.com, two@example.com")
            elif variant == "attachment":
                message.add_attachment(
                    b"data",
                    maintype="application",
                    subtype="octet-stream",
                    filename="file.bin",
                )
            else:
                message[variant] = "another@example.com"
            with (
                self.subTest(variant=variant),
                patch("app.services.email.ses_client") as factory,
            ):
                with self.assertRaises(EmailDeliveryError):
                    send_email(message)
                factory.assert_not_called()

    def test_ses_errors_redact_provider_messages_and_unknown_codes(self):
        self.client.send_email.side_effect = ClientError(
            {
                "Error": {
                    "Code": "AccessDeniedException",
                    "Message": "SECRET value and email body",
                }
            },
            "SendEmail",
        )
        with patch("app.services.email.ses_client", return_value=self.client):
            with self.assertRaises(EmailDeliveryError) as caught:
                send_email(self.message())
        self.assertEqual(caught.exception.code, "AccessDeniedException")
        self.assertNotIn("SECRET", str(caught.exception))
        self.client.send_email.side_effect = ClientError(
            {"Error": {"Code": "SECRET-provider-payload", "Message": "SECRET"}},
            "SendEmail",
        )
        with patch("app.services.email.ses_client", return_value=self.client):
            with self.assertRaises(EmailDeliveryError) as caught:
                send_email(self.message())
        self.assertEqual(caught.exception.code, "SES_ERROR")

    def test_missing_sdk_credentials_is_safe(self):
        with patch("app.services.email.ses_client", side_effect=NoCredentialsError()):
            with self.assertRaises(EmailDeliveryError) as caught:
                send_email(self.message())
        self.assertEqual(caught.exception.code, "SES_CONNECTION_OR_CREDENTIALS")

    def test_instance_role_chain_is_preserved_and_retries_are_bounded(self):
        with patch("app.services.email.boto3.client") as factory:
            ses_client()
        options = factory.call_args.kwargs
        self.assertNotIn("aws_access_key_id", options)
        self.assertEqual(options["config"].retries["total_max_attempts"], 1)

    def test_partial_explicit_credentials_are_rejected_without_sdk_call(self):
        with (
            patch.object(settings, "AWS_ACCESS_KEY_ID", SecretStr("fixture-access")),
            patch("app.services.email.boto3.client") as factory,
        ):
            with self.assertRaises(EmailDeliveryError):
                ses_client()
            factory.assert_not_called()

    def test_explicit_temporary_credentials_are_passed_without_repr_exposure(self):
        with (
            patch.multiple(
                settings,
                AWS_ACCESS_KEY_ID=SecretStr("fixture-access"),
                AWS_SECRET_ACCESS_KEY=SecretStr("fixture-secret"),
                AWS_SESSION_TOKEN=SecretStr("fixture-session"),
            ),
            patch("app.services.email.boto3.client") as factory,
        ):
            ses_client()
            options = factory.call_args.kwargs
            self.assertEqual(options["aws_session_token"], "fixture-session")
            self.assertNotIn("fixture-secret", repr(settings))

    def test_smtp_transport_still_uses_existing_configuration(self):
        smtp = MagicMock()
        smtp.__enter__.return_value = smtp
        with (
            patch.multiple(
                settings,
                EMAIL_PROVIDER="smtp",
                SMTP_HOST="smtp.example.com",
                SMTP_FROM="legacy@example.com",
                SMTP_USERNAME="",
                SMTP_PASSWORD="",
            ),
            patch("app.services.email.smtplib.SMTP", return_value=smtp),
        ):
            self.assertIsNone(send_email(self.message()))
            sent = smtp.send_message.call_args.args[0]
            self.assertEqual(str(sent["From"]), "legacy@example.com")
            smtp.starttls.assert_called_once()

    def test_real_sdk_client_contract_with_stubbed_send(self):
        client = boto3.client(
            "sesv2",
            region_name="us-east-1",
            aws_access_key_id="fixture-access",
            aws_secret_access_key="fixture-secret",
        )
        with Stubber(client) as stub:
            stub.add_response("send_email", {"MessageId": "stubbed-sdk-message"})
            with patch("app.services.email.ses_client", return_value=client):
                self.assertEqual(
                    send_email(self.message(), kind="auth"), "stubbed-sdk-message"
                )
            stub.assert_no_pending_responses()

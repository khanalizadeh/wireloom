"""Build plain-text emails and deliver them through the configured SMTP server."""

import asyncio
import os
import smtplib
import ssl
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate, make_msgid
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, model_validator

from ...config.schemas import NonBlank
from ...interfaces import (
    AdapterFailureReason, DeliveryReceipt, PermanentAdapterError, PublishContext, RetryableAdapterError,
)
from ...models import NewsItem
from ...registry import AdapterOptions


def _mailbox(value: str) -> str:
    if not value.isascii() or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Expected an ASCII email address")
    try:
        address = Address(addr_spec=value)
    except HeaderParseError:
        raise ValueError("Expected an email address") from None
    if not address.domain:
        raise ValueError("Expected an email address with a domain")
    return address.addr_spec


Mailbox = Annotated[str, AfterValidator(_mailbox)]


class MailOptions(AdapterOptions):
    host: NonBlank
    port: int = Field(default=587, ge=1, le=65535)
    security: Literal["starttls", "tls", "none"] = "starttls"
    username: NonBlank | None = None
    password_env: NonBlank | None = None
    from_address: Mailbox
    to_addresses: list[Mailbox] = Field(min_length=1)
    timeout_seconds: float = Field(default=10, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_credentials(self) -> "MailOptions":
        if (self.username is None) != (self.password_env is None):
            raise ValueError("Set both username and password_env to enable SMTP authentication")
        if self.username is not None and self.security == "none":
            raise ValueError("SMTP authentication requires starttls or tls")
        return self


def format_item(item: NewsItem, context: PublishContext) -> str:
    lines = [item.title, item.url, f"Source: {item.source_id} (feed: {context.feed_id})"]
    if item.summary:
        lines.extend(("", item.summary))
    return "\n".join(lines)


class MailPublisher:
    def __init__(self, options: MailOptions) -> None:
        self.options = options

    async def publish(self, item: NewsItem, context: PublishContext, /) -> DeliveryReceipt:
        subject = " ".join(item.title.split()) or "Wireloom news item"
        return await self.send_message(subject, format_item(item, context))

    async def send_message(self, subject: str, body: str) -> DeliveryReceipt:
        return await asyncio.to_thread(self._send_message, subject, body)

    def _send_message(self, subject: str, body: str) -> DeliveryReceipt:
        settings = self.options
        password = os.environ.get(settings.password_env) if settings.password_env is not None else None
        if settings.username is not None and not password:
            raise PermanentAdapterError("SMTP password environment variable is empty",
                                        reason=AdapterFailureReason.INVALID_CREDENTIALS)

        message = EmailMessage(policy=SMTP)
        message_id = make_msgid()
        message["Message-ID"] = message_id
        message["Date"] = formatdate()
        message["Subject"] = subject
        message["From"] = Address(addr_spec=settings.from_address)
        message["To"] = tuple(Address(addr_spec=address) for address in settings.to_addresses)
        message.set_content(body, cte="quoted-printable")

        try:
            if settings.security == "tls":
                client = smtplib.SMTP_SSL(settings.host, settings.port, timeout=settings.timeout_seconds,
                                          context=ssl.create_default_context())
            else:
                client = smtplib.SMTP(settings.host, settings.port, timeout=settings.timeout_seconds)
            try:
                if settings.security == "starttls":
                    client.starttls(context=ssl.create_default_context())
                if settings.username is not None and password is not None:
                    client.login(settings.username, password)
                client.ehlo_or_helo_if_needed()
                # Submit DATA only after every configured recipient is accepted.
                self._require_reply(client.mail(settings.from_address), (250,))
                for address in dict.fromkeys(settings.to_addresses):
                    self._require_reply(client.rcpt(address), (250, 251, 252))
                self._require_reply(client.data(message.as_bytes()), (250,))
            finally:
                client.close()
        except smtplib.SMTPResponseException as error:
            if 400 <= error.smtp_code < 500:
                raise RetryableAdapterError("SMTP server returned a temporary failure",
                                            reason=AdapterFailureReason.PROVIDER_UNAVAILABLE) from None
            reason = (AdapterFailureReason.INVALID_CREDENTIALS if isinstance(error, smtplib.SMTPAuthenticationError)
                      else AdapterFailureReason.REQUEST_REJECTED)
            raise PermanentAdapterError("SMTP server rejected the operation", reason=reason) from None
        except (smtplib.SMTPNotSupportedError, ssl.SSLCertVerificationError):
            raise PermanentAdapterError("SMTP security or authentication setup failed",
                                        reason=AdapterFailureReason.REQUEST_REJECTED) from None
        except TimeoutError:
            raise RetryableAdapterError("SMTP operation timed out", reason=AdapterFailureReason.TIMEOUT) from None
        except OSError:
            raise RetryableAdapterError("SMTP connection failed", reason=AdapterFailureReason.NETWORK_ERROR) from None
        return DeliveryReceipt(remote_id=message_id)

    @staticmethod
    def _require_reply(reply: tuple[int, bytes], accepted: tuple[int, ...]) -> None:
        code, response = reply
        if code not in accepted:
            raise smtplib.SMTPResponseException(code, response)

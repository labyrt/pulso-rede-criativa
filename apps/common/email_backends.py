"""Transactional e-mail through Brevo's HTTPS API.

The free Render web service blocks outbound SMTP (ports 25/465/587), so
sending password-reset mail over SMTP hangs until it times out in
production. Brevo's transactional API goes over HTTPS (443), which is not
blocked. Only the standard library is used, so no new dependency is needed.

Configuration (environment variables):

- ``BREVO_API_KEY``: Brevo *API* key (Settings -> SMTP & API -> API Keys
  tab). This is not the SMTP key. When set, this backend is selected
  automatically in ``config/settings.py``.
- ``DEFAULT_FROM_EMAIL``: verified sender, e.g. ``PULSO <contato@exemplo.com>``.
- ``BREVO_API_TIMEOUT``: seconds to wait for the API (default 10), so a
  slow provider can never hang the request for minutes.
"""

import base64
import json
import logging
import urllib.error
import urllib.request
from email.utils import parseaddr

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

logger = logging.getLogger(__name__)

BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"
DEFAULT_TIMEOUT_SECONDS = 10


class BrevoEmailError(Exception):
    """Delivery failed. The message never contains the API key."""


def _address(value):
    """Split ``Name <email@example.com>`` into Brevo's {name, email} shape."""
    name, email = parseaddr(value or "")
    entry = {"email": email or (value or "").strip()}
    if name:
        entry["name"] = name
    return entry


class BrevoApiEmailBackend(BaseEmailBackend):
    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently, **kwargs)
        self.api_key = getattr(settings, "BREVO_API_KEY", "") or ""
        self.api_url = getattr(settings, "BREVO_API_URL", "") or BREVO_API_URL
        self.timeout = float(
            getattr(settings, "BREVO_API_TIMEOUT", DEFAULT_TIMEOUT_SECONDS)
            or DEFAULT_TIMEOUT_SECONDS
        )

    def send_messages(self, email_messages):
        sent = 0
        for message in email_messages:
            try:
                self._send(message)
            except Exception:
                if not self.fail_silently:
                    raise
                logger.exception("Falha ao enviar e-mail pela API da Brevo")
            else:
                sent += 1
        return sent

    def _payload(self, message):
        payload = {
            "sender": _address(message.from_email or settings.DEFAULT_FROM_EMAIL),
            "to": [_address(address) for address in message.to],
            "subject": message.subject,
            "textContent": message.body,
        }
        if message.cc:
            payload["cc"] = [_address(address) for address in message.cc]
        if message.bcc:
            payload["bcc"] = [_address(address) for address in message.bcc]
        if message.reply_to:
            payload["replyTo"] = _address(message.reply_to[0])
        for content, mimetype in getattr(message, "alternatives", []):
            if mimetype == "text/html":
                payload["htmlContent"] = content
        attachments = []
        for attachment in message.attachments:
            if isinstance(attachment, tuple):
                filename, content, _mimetype = attachment
            else:  # MIMEBase
                filename = attachment.get_filename()
                content = attachment.get_payload(decode=True) or b""
            if isinstance(content, str):
                content = content.encode()
            attachments.append(
                {
                    "name": filename,
                    "content": base64.b64encode(content).decode("ascii"),
                }
            )
        if attachments:
            payload["attachment"] = attachments
        return payload

    def _send(self, message):
        if not self.api_key:
            raise BrevoEmailError(
                "BREVO_API_KEY não configurada; e-mail não enviado."
            )
        request = urllib.request.Request(
            self.api_url,
            data=json.dumps(self._payload(message)).encode("utf-8"),
            headers={
                "api-key": self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = response.status
        except urllib.error.HTTPError as exc:
            # Do not include the response body: keep logs free of anything
            # that could echo request data back.
            raise BrevoEmailError(
                f"API da Brevo recusou o envio (HTTP {exc.code})."
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BrevoEmailError(
                f"Falha de rede ao enviar e-mail pela API da Brevo: {exc.__class__.__name__}."
            ) from None
        if status not in (200, 201, 202):
            raise BrevoEmailError(
                f"API da Brevo respondeu HTTP {status} ao enviar e-mail."
            )

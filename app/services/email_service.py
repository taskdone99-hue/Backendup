"""
Email delivery for OTP codes (sign-up / login / change email / delete
account) and password-reset codes.

Backends, picked by EMAIL_BACKEND (default "auto"):
  * msg91   - MSG91 Email API (POST https://control.msg91.com/api/v5/email/send)
              with an approved template. Needs MSG91_AUTHKEY,
              MSG91_EMAIL_DOMAIN (the domain verified in MSG91, used for
              DKIM), MSG91_EMAIL_FROM (an address on that domain) and
              MSG91_EMAIL_OTP_TEMPLATE_ID (+ optional
              MSG91_EMAIL_RESET_TEMPLATE_ID for password reset). The template
              must use the variable named by MSG91_EMAIL_OTP_VARIABLE
              (default "otp"), e.g. {{otp}}.
  * smtp    - any SMTP server (SMTP_HOST / SMTP_USERNAME / SMTP_PASSWORD).
  * console - logs the email INCLUDING the code. Local development only.
  * auto    - msg91 if fully configured, else smtp if configured; otherwise
              the send fails with EmailNotConfiguredError (it used to fall
              back to logging the code silently, so nothing was delivered).

Codes are never written to the logs except by the explicit console backend.

Check a deployment from the project root (prints which settings are set,
never their values, and with an address sends a real test email):
    python -m app.services.email_service --check you@example.com
"""

import logging
import os
import smtplib
import sys
import uuid
from email.message import EmailMessage

import requests
from dotenv import load_dotenv

load_dotenv()  # --check runs without the app, which loads it otherwise

logger = logging.getLogger("email_service")
logging.basicConfig(level=logging.INFO)

EMAIL_BACKEND = os.getenv("EMAIL_BACKEND", "auto").strip().lower()

SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USERNAME = os.getenv("SMTP_USERNAME")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL", "no-reply@example.com")

MSG91_AUTHKEY = os.getenv("MSG91_AUTHKEY")
MSG91_EMAIL_URL = os.getenv("MSG91_EMAIL_URL", "https://control.msg91.com/api/v5/email/send")
MSG91_EMAIL_DOMAIN = os.getenv("MSG91_EMAIL_DOMAIN")
MSG91_EMAIL_FROM = os.getenv("MSG91_EMAIL_FROM")
MSG91_EMAIL_FROM_NAME = os.getenv("MSG91_EMAIL_FROM_NAME", "Backendup")
MSG91_EMAIL_OTP_TEMPLATE_ID = os.getenv("MSG91_EMAIL_OTP_TEMPLATE_ID")
MSG91_EMAIL_RESET_TEMPLATE_ID = os.getenv("MSG91_EMAIL_RESET_TEMPLATE_ID")
MSG91_EMAIL_OTP_VARIABLE = os.getenv("MSG91_EMAIL_OTP_VARIABLE", "otp")
MSG91_REQUEST_TIMEOUT_SECONDS = int(os.getenv("MSG91_REQUEST_TIMEOUT_SECONDS", "10"))
OTP_EXPIRE_MINUTES = int(os.getenv("OTP_EXPIRE_MINUTES", "5"))


class EmailDeliveryError(Exception):
    """The email could not be handed to the provider (message is safe to log)."""
    status_code = 502  # what signup answers


class EmailNotConfiguredError(EmailDeliveryError):
    """No email backend is configured."""
    status_code = 503


class EmailTimeoutError(EmailDeliveryError):
    """The provider did not answer in time."""
    status_code = 504


def _mask(email: str) -> str:
    name, _, domain = (email or "").partition("@")
    return (name[:2] + "***@" + domain) if domain else "***"


def msg91_missing_settings(reset: bool = False) -> list[str]:
    required = {
        "MSG91_AUTHKEY": MSG91_AUTHKEY,
        "MSG91_EMAIL_DOMAIN": MSG91_EMAIL_DOMAIN,
        "MSG91_EMAIL_FROM": MSG91_EMAIL_FROM,
        "MSG91_EMAIL_OTP_TEMPLATE_ID": MSG91_EMAIL_OTP_TEMPLATE_ID or (MSG91_EMAIL_RESET_TEMPLATE_ID if reset else None),
    }
    missing = [name for name, value in required.items() if not value]
    if MSG91_EMAIL_FROM and MSG91_EMAIL_DOMAIN and not MSG91_EMAIL_FROM.lower().endswith("@" + MSG91_EMAIL_DOMAIN.lower()) \
            and not MSG91_EMAIL_FROM.lower().endswith("." + MSG91_EMAIL_DOMAIN.lower()):
        missing.append("MSG91_EMAIL_FROM (must be an address on MSG91_EMAIL_DOMAIN)")
    return missing


def smtp_configured() -> bool:
    return bool(SMTP_HOST and SMTP_USERNAME and SMTP_PASSWORD)


def active_backend(reset: bool = False) -> str | None:
    """The backend that will be used, or None if none is usable."""
    if EMAIL_BACKEND == "console":
        return "console"
    if EMAIL_BACKEND == "msg91":
        return "msg91" if not msg91_missing_settings(reset) else None
    if EMAIL_BACKEND == "smtp":
        return "smtp" if smtp_configured() else None
    if not msg91_missing_settings(reset):
        return "msg91"
    if smtp_configured():
        return "smtp"
    return None


def delivery_configured() -> bool:
    """True when codes really leave the server (MSG91 or SMTP)."""
    return active_backend() in ("msg91", "smtp")


def send_otp_email(to_email: str, otp: str) -> None:
    subject = "Your verification code"
    body = f"Your verification code is {otp}. It expires in {OTP_EXPIRE_MINUTES} minutes."
    _send(to_email, subject, body, otp, MSG91_EMAIL_OTP_TEMPLATE_ID)


def send_password_reset_email(to_email: str, otp: str) -> None:
    subject = "Reset your password"
    body = (
        f"Your password reset code is {otp}. It expires in {OTP_EXPIRE_MINUTES} minutes. "
        "If you didn't request this, you can safely ignore this email."
    )
    _send(to_email, subject, body, otp, MSG91_EMAIL_RESET_TEMPLATE_ID or MSG91_EMAIL_OTP_TEMPLATE_ID, reset=True)


def _send(to_email: str, subject: str, body: str, otp: str, template_id: str | None, reset: bool = False) -> None:
    backend = active_backend(reset)
    if backend == "msg91":
        _send_via_msg91(to_email, otp, template_id)
    elif backend == "smtp":
        try:
            _send_via_smtp(to_email, subject, body)
        except (smtplib.SMTPException, OSError) as exc:
            # smtplib turns a timeout after connecting into SMTPServerDisconnected
            timed_out = isinstance(exc, TimeoutError) or isinstance(exc.__context__, TimeoutError)
            logger.error("SMTP send to %s failed: %s%s%s", _mask(to_email), exc.__class__.__name__,
                         f" (code {exc.smtp_code})" if isinstance(exc, smtplib.SMTPResponseException) else "",
                         " (timed out)" if timed_out else "")
            raise (EmailTimeoutError if timed_out else EmailDeliveryError)("SMTP send failed") from exc
        logger.info("OTP email sent via SMTP to %s", _mask(to_email))
    elif backend == "console":
        # Explicit local-development backend: the code is printed on purpose.
        logger.info("[console email to %s] %s: %s", to_email, subject, body)
    else:
        missing = msg91_missing_settings(reset)
        logger.error("Email not sent to %s: no email backend configured (EMAIL_BACKEND=%s; MSG91 missing: %s; "
                     "SMTP_HOST/SMTP_USERNAME/SMTP_PASSWORD %s)", _mask(to_email), EMAIL_BACKEND,
                     ", ".join(missing) or "nothing", "set" if smtp_configured() else "not set")
        raise EmailNotConfiguredError("Email delivery is not configured")


def _send_via_msg91(to_email: str, otp: str, template_id: str | None) -> dict:
    """MSG91 Email API. Returns MSG91's JSON reply; raises EmailDeliveryError
    on HTTP errors, hasError=true or an unreachable API."""
    payload = {
        "recipients": [{"to": [{"email": to_email}],
                        "variables": {MSG91_EMAIL_OTP_VARIABLE: otp, "expiry_minutes": str(OTP_EXPIRE_MINUTES)}}],
        "from": {"name": MSG91_EMAIL_FROM_NAME, "email": MSG91_EMAIL_FROM},
        "domain": MSG91_EMAIL_DOMAIN,
        "template_id": template_id,
    }
    request_id = uuid.uuid4().hex[:12]
    try:
        response = requests.post(
            MSG91_EMAIL_URL, json=payload, timeout=MSG91_REQUEST_TIMEOUT_SECONDS,
            headers={"authkey": MSG91_AUTHKEY, "accept": "application/json", "content-type": "application/json"},
        )
    except requests.RequestException as exc:
        logger.error("MSG91 email [%s] to %s: request failed (%s)", request_id, _mask(to_email), exc.__class__.__name__)
        raise (EmailTimeoutError if isinstance(exc, requests.Timeout) else EmailDeliveryError)(
            "MSG91 email API unreachable") from exc
    try:
        data = response.json()
    except ValueError:
        data = {"raw": response.text[:300]}
    has_error = (not isinstance(data, dict)) or bool(data.get("hasError")) or str(data.get("status", "")).lower() in ("fail", "error")
    if response.status_code >= 400 or has_error:
        # MSG91's reply never contains the code; safe to log for diagnosis
        logger.error("MSG91 email [%s] to %s rejected: HTTP %s %s", request_id, _mask(to_email),
                     response.status_code, str(data)[:500])
        raise EmailDeliveryError(f"MSG91 rejected the email (HTTP {response.status_code})")
    logger.info("MSG91 email [%s] queued to %s (template %s, unique_id %s)", request_id, _mask(to_email),
                template_id, (data.get("data") or {}).get("unique_id") if isinstance(data.get("data"), dict) else None)
    return data


def _send_via_smtp(to_email: str, subject: str, body: str) -> None:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = SMTP_FROM_EMAIL
    message["To"] = to_email
    message.set_content(body)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=MSG91_REQUEST_TIMEOUT_SECONDS) as server:
        server.starttls()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        server.send_message(message)


def _check(to_email: str | None) -> int:
    """Diagnose email delivery on a server: which settings are present (never
    their values) and, with an address, a real test send with the code 000000."""
    print("EMAIL_BACKEND:", EMAIL_BACKEND)
    for name in ("MSG91_AUTHKEY", "MSG91_EMAIL_DOMAIN", "MSG91_EMAIL_FROM", "MSG91_EMAIL_OTP_TEMPLATE_ID",
                 "MSG91_EMAIL_RESET_TEMPLATE_ID", "SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD"):
        print(f"  {name}: {'set' if os.getenv(name) else 'NOT SET'}")
    missing = msg91_missing_settings(reset=True)
    print("MSG91 email missing:", ", ".join(missing) or "nothing")
    print("Active backend for password reset:", active_backend(reset=True) or "NONE - emails will fail")
    if to_email and active_backend(reset=True) == "msg91":
        try:
            reply = _send_via_msg91(to_email, "000000", MSG91_EMAIL_RESET_TEMPLATE_ID or MSG91_EMAIL_OTP_TEMPLATE_ID)
            print("MSG91 reply:", reply)
        except EmailDeliveryError as exc:
            print("MSG91 send failed:", exc, "(see the error log line above for MSG91's reply)")
            return 1
    elif to_email and active_backend(reset=True) == "smtp":
        try:
            send_password_reset_email(to_email, "000000")
            print("SMTP server accepted the email")
        except EmailDeliveryError:
            print("SMTP send failed (see the error log line above)")
            return 1
    return 0 if active_backend(reset=True) else 1


if __name__ == "__main__":  # python -m app.services.email_service --check you@example.com
    if len(sys.argv) >= 2 and sys.argv[1] == "--check":
        sys.exit(_check(sys.argv[2] if len(sys.argv) > 2 else None))
    print(__doc__)

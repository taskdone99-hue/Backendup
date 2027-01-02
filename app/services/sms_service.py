"""
SMS delivery for locally generated OTP codes (e.g. forgot-password by
phone, change-phone).

Backends (SMS_BACKEND):
  auto (default) — MSG91 when it is configured, otherwise nothing is sent
                   and an error without the code is logged (the request
                   itself still succeeds, as before).
  msg91          — MSG91 Send OTP API (POST /api/v5/otp) with OUR code, so the
                   same 6-digit code is verified locally. Needs MSG91_AUTHKEY
                   and MSG91_SMS_OTP_TEMPLATE_ID (a DLT-approved OTP template
                   containing ##OTP##); MSG91_SMS_RESET_TEMPLATE_ID optionally
                   overrides the template for password reset.
  console        — log the code (local development only).

Phone login/signup still goes through the MSG91 OTP Widget and
POST /api/auth/verify-msg91-token (app.services.msg91_service); this module
is not in that path. MSG91_AUTHKEY is read from the environment only and
never logged; codes are never logged except by the console backend.
"""
import logging
import os
import uuid

import requests

logger = logging.getLogger("sms_service")
logging.basicConfig(level=logging.INFO)

SMS_BACKEND = os.getenv("SMS_BACKEND", "auto").strip().lower()
MSG91_AUTHKEY = os.getenv("MSG91_AUTHKEY")
MSG91_SMS_OTP_URL = os.getenv("MSG91_SMS_OTP_URL", "https://control.msg91.com/api/v5/otp")
MSG91_SMS_OTP_TEMPLATE_ID = os.getenv("MSG91_SMS_OTP_TEMPLATE_ID")
MSG91_SMS_RESET_TEMPLATE_ID = os.getenv("MSG91_SMS_RESET_TEMPLATE_ID")
MSG91_REQUEST_TIMEOUT_SECONDS = int(os.getenv("MSG91_REQUEST_TIMEOUT_SECONDS", "10"))
OTP_EXPIRE_MINUTES = int(os.getenv("OTP_EXPIRE_MINUTES", "5"))


class SmsDeliveryError(Exception):
    """The SMS could not be handed to the provider (message is safe to log)."""
    status_code = 502  # what signup answers


class SmsNotConfiguredError(SmsDeliveryError):
    """SMS_BACKEND=msg91 but MSG91 isn't fully configured."""
    status_code = 503


class SmsTimeoutError(SmsDeliveryError):
    """The provider did not answer in time."""
    status_code = 504


def _mask(phone: str) -> str:
    return f"{phone[:4]}****{phone[-2:]}" if phone and len(phone) > 6 else "****"


def _template(reset: bool) -> str | None:
    return (MSG91_SMS_RESET_TEMPLATE_ID if reset else None) or MSG91_SMS_OTP_TEMPLATE_ID


def msg91_configured(reset: bool = False) -> bool:
    return bool(MSG91_AUTHKEY and _template(reset))


def active_backend(reset: bool = False) -> str | None:
    if SMS_BACKEND == "console":
        return "console"
    if SMS_BACKEND == "msg91":
        return "msg91" if msg91_configured(reset) else None
    return "msg91" if msg91_configured(reset) else "console"


def delivery_configured(reset: bool = False) -> bool:
    """True when codes really leave the server."""
    return active_backend(reset) == "msg91"


def send_otp_sms(phone_number: str, otp: str, reset: bool = False) -> None:
    backend = active_backend(reset)
    if backend == "msg91":
        _send_via_msg91(phone_number, otp, _template(reset))
    elif backend == "console":
        if SMS_BACKEND == "console":
            logger.info("[SMS to %s] Your verification code is %s", phone_number, otp)
        else:
            logger.error("SMS not sent to %s: MSG91_AUTHKEY / MSG91_SMS_OTP_TEMPLATE_ID are not both set",
                         _mask(phone_number))
    else:
        logger.error("SMS not sent to %s: SMS_BACKEND=msg91 but MSG91_AUTHKEY / MSG91_SMS_OTP_TEMPLATE_ID "
                     "are not both set", _mask(phone_number))
        raise SmsNotConfiguredError("SMS delivery is not configured")


def _send_via_msg91(phone_number: str, otp: str, template_id: str | None) -> dict:
    """MSG91 Send OTP API with our own code. Raises SmsDeliveryError on HTTP
    errors, type=error replies or an unreachable API."""
    params = {
        "template_id": template_id,
        "mobile": phone_number.lstrip("+"),     # country code + number, no '+'
        "otp": otp,
        "otp_length": len(otp),
        "otp_expiry": OTP_EXPIRE_MINUTES,
    }
    request_id = uuid.uuid4().hex[:12]
    try:
        response = requests.post(
            MSG91_SMS_OTP_URL, params=params, timeout=MSG91_REQUEST_TIMEOUT_SECONDS,
            headers={"authkey": MSG91_AUTHKEY, "accept": "application/json", "content-type": "application/json"},
        )
    except requests.RequestException as exc:
        logger.error("MSG91 SMS [%s] to %s: request failed (%s)", request_id, _mask(phone_number),
                     exc.__class__.__name__)
        raise (SmsTimeoutError if isinstance(exc, requests.Timeout) else SmsDeliveryError)(
            "MSG91 OTP API unreachable") from exc
    try:
        data = response.json()
    except ValueError:
        data = {"raw": response.text[:300]}
    failed = not isinstance(data, dict) or str(data.get("type", "")).lower() == "error"
    if response.status_code >= 400 or failed:
        # MSG91's reply never contains the code
        logger.error("MSG91 SMS [%s] to %s rejected: HTTP %s %s", request_id, _mask(phone_number),
                     response.status_code, str(data)[:300])
        raise SmsDeliveryError(f"MSG91 rejected the SMS (HTTP {response.status_code})")
    logger.info("MSG91 SMS [%s] sent to %s (template %s, request_id %s)", request_id, _mask(phone_number),
                template_id, data.get("request_id"))
    return data

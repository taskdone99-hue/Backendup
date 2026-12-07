"""Payment provider calls used by app/routers/payment_routes.py.

This module was committed empty, so POST /api/payments/create-order and
POST /api/payments/webhook always failed with a 500 (AttributeError).

Configuration (environment variables; all optional):
  RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET      create real Razorpay orders
  RAZORPAY_WEBHOOK_SECRET                   verify X-Razorpay-Signature
  STRIPE_SECRET_KEY, STRIPE_PUBLISHABLE_KEY create real Stripe PaymentIntents
  STRIPE_WEBHOOK_SECRET                     verify Stripe-Signature
  PAYMENT_WEBHOOK_ALLOW_UNSIGNED=true       dev only: accept webhooks when no
                                            webhook secret is configured

Without provider keys the server runs in dev/log mode (the behaviour
schemas.CreateOrderResponse documents): a local order id is created and
provider_key is null. Webhooks are rejected unless they can be verified,
so nobody can mark an order paid by posting to the webhook.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import time

import requests
from fastapi import HTTPException, status

from app import models

logger = logging.getLogger(__name__)

_TIMEOUT = 15
STRIPE_SIGNATURE_TOLERANCE_SECONDS = 300


def _env(name: str) -> str | None:
    value = os.getenv(name, "").strip()
    return value or None


def _provider_error(provider: models.PaymentProvider, exc: Exception) -> HTTPException:
    logger.warning("[Payments] %s order creation failed: %s", provider.value, exc)
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Payment provider is unavailable, please try again",
    )


def create_order(*, provider: models.PaymentProvider, amount: int, currency: str, receipt: str) -> tuple[str, str | None]:
    """Create an order with the provider. Returns (provider_order_id,
    public key for the client checkout or None in dev/log mode). `amount` is
    in the currency's smallest unit (paise / cents)."""
    provider = models.PaymentProvider(provider)
    currency = (currency or "INR").upper()

    if provider == models.PaymentProvider.razorpay:
        key_id, key_secret = _env("RAZORPAY_KEY_ID"), _env("RAZORPAY_KEY_SECRET")
        if key_id and key_secret:
            try:
                resp = requests.post(
                    "https://api.razorpay.com/v1/orders",
                    auth=(key_id, key_secret),
                    json={"amount": amount, "currency": currency, "receipt": receipt[:40]},
                    timeout=_TIMEOUT,
                )
                resp.raise_for_status()
                return resp.json()["id"], key_id
            except (requests.RequestException, KeyError, ValueError) as exc:
                raise _provider_error(provider, exc) from exc

    elif provider == models.PaymentProvider.stripe:
        secret_key = _env("STRIPE_SECRET_KEY")
        if secret_key:
            try:
                resp = requests.post(
                    "https://api.stripe.com/v1/payment_intents",
                    headers={"Authorization": f"Bearer {secret_key}"},
                    data={"amount": amount, "currency": currency.lower(), "metadata[receipt]": receipt},
                    timeout=_TIMEOUT,
                )
                resp.raise_for_status()
                return resp.json()["id"], _env("STRIPE_PUBLISHABLE_KEY")
            except (requests.RequestException, KeyError, ValueError) as exc:
                raise _provider_error(provider, exc) from exc

    order_id = f"dev_order_{secrets.token_hex(8)}"
    logger.info("[Payments] dev/log mode (no %s keys): created %s for %s %s, receipt=%s",
                provider.value, order_id, amount, currency, receipt)
    return order_id, None


def verify_webhook_signature(provider: models.PaymentProvider, raw_body: bytes, signature: str | None) -> bool:
    provider = models.PaymentProvider(provider)
    secret_name = "RAZORPAY_WEBHOOK_SECRET" if provider == models.PaymentProvider.razorpay else "STRIPE_WEBHOOK_SECRET"
    secret = _env(secret_name)
    if secret is None:
        allowed = os.getenv("PAYMENT_WEBHOOK_ALLOW_UNSIGNED", "").strip().lower() in ("1", "true", "yes")
        if not allowed:
            logger.warning("[Payments] webhook rejected: %s is not configured", secret_name)
        return allowed
    if not signature:
        return False

    if provider == models.PaymentProvider.razorpay:
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature.strip())

    # Stripe: "t=<timestamp>,v1=<hex>[,v1=...]"
    parts: dict[str, list[str]] = {}
    for item in signature.split(","):
        key, _, value = item.strip().partition("=")
        parts.setdefault(key, []).append(value)
    try:
        timestamp = int(parts.get("t", [""])[0])
    except ValueError:
        return False
    if abs(time.time() - timestamp) > STRIPE_SIGNATURE_TOLERANCE_SECONDS:
        return False
    signed = f"{timestamp}.".encode() + raw_body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, v) for v in parts.get("v1", []))

"""
stripe_link.py — real Stripe subscription payment links, nothing else.

This module does not build or deploy anything. It assumes you've already
built and deployed the approved SaaS spec yourself, and just need a real,
working payment link to actually charge for it — quick from "approved spec"
to "here's the subscription link," not a fully automated build pipeline.

Requires STRIPE_SECRET_KEY. Use a test-mode key (starts with sk_test_) to
verify this works before ever pointing it at a live key — everything it
creates is a real object in your Stripe account either way.
"""

from __future__ import annotations

import logging
from typing import Any

from config import STRIPE_SECRET_KEY

logger = logging.getLogger("income_agents.stripe_link")


def create_subscription_link(
    product_name: str,
    monthly_price_usd: float,
    description: str = "",
) -> dict[str, Any]:
    """
    Create a real Stripe Product, monthly Price, and Payment Link.

    Returns {"payment_link_url": ..., "product_id": ..., "price_id": ...}.
    Raises RuntimeError if STRIPE_SECRET_KEY isn't set, or stripe.error.StripeError
    (from the stripe package) if Stripe rejects the request — callers should let
    that surface rather than silently swallow it, since this creates real billable
    objects and a silent failure here is worse than a loud one.
    """
    if not STRIPE_SECRET_KEY:
        raise RuntimeError("STRIPE_SECRET_KEY is not set — see .env.example")

    import stripe
    stripe.api_key = STRIPE_SECRET_KEY

    product = stripe.Product.create(
        name=product_name,
        description=description or None,
    )
    price = stripe.Price.create(
        product=product.id,
        unit_amount=round(monthly_price_usd * 100),  # Stripe wants cents
        currency="usd",
        recurring={"interval": "month"},
    )
    link = stripe.PaymentLink.create(
        line_items=[{"price": price.id, "quantity": 1}],
    )

    logger.info("Created Stripe subscription link for %r: %s", product_name, link.url)
    return {
        "payment_link_url": link.url,
        "product_id": product.id,
        "price_id": price.id,
    }

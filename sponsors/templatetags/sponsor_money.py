from decimal import Decimal

from django import template

register = template.Library()

SYMBOLS = {"cad": "$", "usd": "$", "aud": "$", "nzd": "$", "gbp": "£", "eur": "€"}


@register.filter
def money(amount, currency):
    """40.00 cad as "$40": how a price is said, to someone buying locally.

    A currency with no symbol here keeps its code. Stripe's page names the
    currency in full either way.
    """
    if amount is None or amount == "":
        return ""
    amount = Decimal(amount)
    number = f"{amount:,.0f}" if amount == amount.to_integral_value() else f"{amount:,.2f}"
    symbol = SYMBOLS.get((currency or "").lower())
    return f"{symbol}{number}" if symbol else f"{number} {(currency or '').upper()}"

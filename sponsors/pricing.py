"""What a placement costs this person: the list price, less any code.

A code is a gift or a discount: a free week for the first shops, starter
credits, a giveaway. What it takes off is worked out here and nowhere else, so
the price on the page and the price at checkout are the same sum.

Uses are counted from the orders themselves, not a tally. An order that is
turned down, withdrawn or never paid for gives its use back by changing status,
with nothing to remember to decrement.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from .errors import CodeError
from .models import SponsorCode, SponsorOrder

Status = SponsorOrder.Status

USED = (
    Status.CHECKOUT, Status.AWAITING_REVIEW, Status.PROCESSING,
    Status.APPROVED, Status.STOPPED, Status.REFUNDED,
)
# Stripe refuses very small charges, so what is left of one is not worth asking for.
SMALLEST_CHARGE = Decimal("1.00")


@dataclass
class Quote:
    list_price: Decimal
    amount: Decimal
    code: SponsorCode | None = None
    # Why a code that was given is not taken into account.
    problem: str = ""

    @property
    def is_free(self):
        return self.amount == 0

    @property
    def is_reduced(self):
        return self.amount < self.list_price


def find(text):
    text = "".join((text or "").split()).upper()
    return SponsorCode.objects.filter(code=text).first() if text else None


def problem_with(code, product, buyer=None):
    """Why `code` can't be used for this, in words, or "" when it can."""
    if not code.is_live:
        return "That code has ended."
    if code.product and code.product != product:
        return f"That code is for something else: {code.get_product_display().lower()}."
    used = SponsorOrder.objects.filter(code=code, status__in=USED)
    if code.max_uses is not None and used.count() >= code.max_uses:
        return "That code has been fully used."
    if buyer is not None and buyer.is_authenticated:
        if used.filter(buyer=buyer).count() >= code.uses_per_person:
            return "You've already used that code."
    return ""


def discounted(price, percent):
    amount = (price * (100 - percent) / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return Decimal("0.00") if amount < SMALLEST_CHARGE else amount


def quote(product, config, buyer=None, code_text=""):
    """The price as things stand, for showing. Nothing is reserved."""
    price = config.price_of(product)
    code = find(code_text)
    if code is None:
        return Quote(price, price)
    problem = problem_with(code, product, buyer)
    if problem:
        return Quote(price, price, problem=problem)
    return Quote(price, discounted(price, code.percent_off), code)


def claim(product, config, buyer, code_text=""):
    """The price to charge. Call inside the transaction that saves the order.

    The code's row is locked, so the last use of a code cannot be taken twice.
    A code that no longer works is an error rather than the full price: nobody
    is charged more than the page said.
    """
    if code_text:
        code = find(code_text)
        if code is None:
            raise CodeError("That code has ended.")
        SponsorCode.objects.select_for_update().get(pk=code.pk)
    found = quote(product, config, buyer, code_text)
    if found.problem:
        raise CodeError(found.problem)
    return found

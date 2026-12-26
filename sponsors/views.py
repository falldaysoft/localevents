"""The buyer's side, and the Stripe webhook."""

import logging
from datetime import date, timedelta

import stripe
from django.conf import settings
from django.contrib import messages
from django.db import DatabaseError
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseNotModified
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.csp import CSP
from django.views.decorators.csp import csp_override
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_safe

from events.models import Event

from . import payments, results, services, traffic
from .forms import AdForm, PromoteForm, WeeklyForm
from .models import SponsorConfig, SponsorImage, SponsorOrder, SponsorStat

logger = logging.getLogger("sponsors")


def sponsor_info(request):
    """What can be bought, for how much, and how it is decided."""
    config = SponsorConfig.load()
    if not config.on_sale:
        raise Http404
    Product = SponsorOrder.Product
    return render(request, "sponsors/info.html", {
        "config": config,
        "sells_newsletter": config.sells(Product.NEWSLETTER),
        "sells_ads": config.sells(Product.TIMELINE_AD),
        "front_page_week": traffic.front_page_week(),
        "newsletter_estimate": traffic.for_newsletter(),
        "ad_estimate": traffic.for_ad(),
    })


def terms(request):
    """What a buyer agrees to: the instance's own page, or the built-in one.

    Readable whether or not anything is on sale, because someone who bought
    last month may want to check what they agreed to.
    """
    config = SponsorConfig.load()
    if config.terms_page and config.terms_page.is_published:
        return redirect(config.terms_page)
    return render(request, "sponsors/terms.html", {"config": config})


def _book_week(request, product, order=None):
    config = SponsorConfig.load()
    if not config.sells(product):
        raise Http404
    is_ad = product == SponsorOrder.Product.TIMELINE_AD
    initial, kwargs = {}, {}
    if order is not None:
        initial = {
            "week": order.starts_on, "headline": order.headline, "body": order.body,
            "link_url": order.link_url, "image_alt": order.image_alt,
            "note": order.buyer_note, "agree": True,
        }
    has_image = order is not None and SponsorImage.objects.filter(order=order).exists()
    if is_ad:
        kwargs["has_image"] = has_image
    form = (AdForm if is_ad else WeeklyForm)(
        request.POST or None, request.FILES or None, initial=initial, **kwargs
    )
    if request.method == "POST" and form.is_valid():
        try:
            order = services.save_draft(
                product, request.user, form.cleaned_data["week"], form.creative(),
                image=form.cleaned_data.get("image"), note=form.cleaned_data["note"],
                order=order,
            )
        except services.SponsorError as exc:
            form.add_error(None, str(exc))
        else:
            return redirect("sponsor_preview", pk=order.pk)
    return render(request, "sponsors/book_week.html", {
        "config": config,
        "form": form,
        "weeks": services.week_calendar(product, config),
        "is_ad": is_ad,
        "price": config.price_of(product),
        "chosen": str(form["week"].value() or ""),
        "order": order,
        "has_image": has_image,
        "estimate": traffic.for_ad() if is_ad else traffic.for_newsletter(),
    })


@login_required
def book_newsletter(request):
    return _book_week(request, SponsorOrder.Product.NEWSLETTER)


@login_required
def book_ad(request):
    return _book_week(request, SponsorOrder.Product.TIMELINE_AD)


def _draft(request, pk):
    return get_object_or_404(
        SponsorOrder, pk=pk, buyer=request.user, status=SponsorOrder.Status.DRAFT
    )


@login_required
def draft_edit(request, pk):
    order = _draft(request, pk)
    return _book_week(request, order.product, order=order)


@login_required
def preview(request, pk):
    """How it will look and how many will see it, before any money is held."""
    order = _draft(request, pk)
    if request.method == "POST":
        try:
            _order, url = services.checkout_draft(order, request.user)
        except services.SponsorError as exc:
            messages.error(request, str(exc))
            return redirect("sponsor_preview", pk=pk)
        return _see_other(url)
    is_ad = order.product == SponsorOrder.Product.TIMELINE_AD
    return render(request, "sponsors/preview.html", {
        "order": order,
        "config": SponsorConfig.load(),
        "is_ad": is_ad,
        "issue_date": None if is_ad else services.issue_date(order.starts_on),
        "estimate": traffic.for_ad() if is_ad else traffic.for_newsletter(),
        "frame_url": reverse("sponsor_preview_frame", args=[order.pk]),
        "slot": reverse("sponsor_go", args=[order.pk]),
    })


# The only pages here that may be put in a frame, and only by this site. The
# override also leaves out whatever analytics the site loads, so a preview is
# not counted as a visit there either.
_framed = csp_override({**settings.SECURE_CSP, "frame-ancestors": [CSP.SELF]})


@login_required
@_framed
def preview_frame(request, pk):
    """The real front page, or the real email, with this draft in it."""
    from web.views import front_page_preview

    order = _draft(request, pk)
    if order.product == SponsorOrder.Product.TIMELINE_AD:
        return front_page_preview(request, ad=order)
    from digest import content
    from digest.models import Subscriber

    base = content.base_listing(content.default_filter(), timezone.now())
    base["sponsor"] = order
    digest = content.render_for(
        Subscriber(), base=base, unsubscribe_url=content.absolute_url(reverse("digest_signup"))
    )
    return HttpResponse(digest.html)


@login_required
@_framed
def promote_frame(request, slug):
    from web.views import front_page_preview

    event = get_object_or_404(Event, slug=slug, status=Event.Status.PUBLISHED)
    if not services.may_promote(event, request.user):
        raise Http404
    return front_page_preview(request, event_id=event.pk)


@login_required
@require_POST
def draft_discard(request, pk):
    try:
        services.discard_draft(_draft(request, pk), request.user)
    except services.SponsorError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Discarded. Nothing was charged.")
    return redirect("sponsor_orders")


@login_required
@require_POST
def order_reopen(request, pk):
    order = _own_order(request, pk)
    try:
        order = services.reopen(order, request.user)
    except services.SponsorError as exc:
        messages.error(request, str(exc))
    return redirect("sponsor_order", pk=order.pk)


@require_safe
def ad_image(request, pk):
    """An ad's picture: for everyone while it runs, otherwise only for the
    people deciding about it. A stranger's upload is not published by being
    uploaded."""
    order = get_object_or_404(SponsorOrder, pk=pk)
    public = order.is_running
    if not public and not (
        request.user.is_authenticated
        and (order.buyer_id == request.user.pk or request.user.is_moderator)
    ):
        raise Http404
    image = get_object_or_404(SponsorImage.objects.defer("data"), order=order)
    etag = f'"{image.checksum}"'
    if request.headers.get("If-None-Match") == etag:
        response = HttpResponseNotModified()
    else:
        response = HttpResponse(bytes(image.data), content_type=image.content_type)
    response["ETag"] = etag
    # An hour, not a year: an ad taken down has to actually go.
    response["Cache-Control"] = "public, max-age=3600" if public else "private, no-cache"
    return response


def go(request, pk):
    """Count a click and send the reader on.

    Only ever to the listing that was promoted or the link an editor
    approved, never to anywhere named in the request, so this cannot be used
    to disguise a link. A finished placement still forwards, since last
    week's email is still in people's inboxes; one that was stopped does not.
    """
    order = get_object_or_404(SponsorOrder.objects.select_related("event"), pk=pk)
    if order.status != SponsorOrder.Status.APPROVED or not order.has_started:
        target = None
    elif order.is_weekly:
        target = order.link_url
    else:
        target = _listing_url(order)
    if target:
        Surface = SponsorStat.Surface
        results.record_click(
            request, order, Surface.EMAIL if request.GET.get("via") == "email" else Surface.SITE
        )
    response = redirect(target or _listing_url(order) or "index")
    response["Cache-Control"] = "no-store"
    return response


def _listing_url(order):
    event = order.event
    if event and event.status == Event.Status.PUBLISHED:
        return reverse("event_detail", args=[event.slug])
    return ""


@login_required
def promote(request, slug):
    config = SponsorConfig.load()
    if not config.on_sale:
        raise Http404
    event = get_object_or_404(Event, slug=slug, status=Event.Status.PUBLISHED)
    if not services.may_promote(event, request.user):
        return render(request, "sponsors/promote.html", {
            "config": config, "event": event, "not_yours": services.NOT_YOURS,
        }, status=403)
    today = timezone.localdate()
    last_day = services.last_upcoming_day(event)

    if request.method == "POST":
        form = PromoteForm(request.POST)
        if form.is_valid():
            try:
                _order, url = services.start_promotion(
                    event, request.user, form.cleaned_data["starts_on"],
                    note=form.cleaned_data["note"],
                )
            except services.SponsorError as exc:
                form.add_error(None, str(exc))
            else:
                # Stripe's origin is in the CSP's form-action, which some
                # browsers apply to the redirect that follows a form POST.
                return _see_other(url)
    else:
        chosen = parse_day(request.GET.get("starts_on"))
        form = PromoteForm(initial={
            "starts_on": chosen or _suggested_start(event, today, last_day, config)
        })

    first = (
        form.cleaned_data.get("starts_on") if form.is_bound and hasattr(form, "cleaned_data")
        else form.initial.get("starts_on")
    )
    window = None
    if first and last_day:
        try:
            window = services.promote_window(event, first, config)
        except services.SponsorError:
            pass

    return render(request, "sponsors/promote.html", {
        "config": config,
        "event": event,
        "form": form,
        "last_day": last_day,
        "window": window,
        "estimate": traffic.for_promotion(event, *window) if window else None,
        "frame_url": reverse("sponsor_promote_frame", args=[event.slug]),
        # Order 0 stands in for the one that does not exist yet.
        "slot": reverse("sponsor_go", args=[0]),
        "today": today,
    })


def parse_day(value):
    try:
        return date.fromisoformat(value or "")
    except ValueError:
        return None


def _see_other(url):
    response = HttpResponse(status=303)
    response["Location"] = url
    return response


def _suggested_start(event, today, last_day, config):
    """The latest start that still uses every day: the run ends at the event."""
    if last_day is None:
        return today
    return max(today, last_day - timedelta(days=config.promote_max_days - 1))


@login_required
def my_orders(request):
    """Every sponsorship this buyer has made, with what each one did."""
    orders = list(
        SponsorOrder.objects.filter(buyer=request.user)
        .exclude(status=SponsorOrder.Status.CHECKOUT, stripe_checkout_session_id="")
        .select_related("event")
    )
    ran = [o for o in orders if o.has_results]
    found = results.for_orders(ran)
    for order in ran:
        order.results = found[order.pk]
    return render(request, "sponsors/orders.html", {
        "orders": orders,
        "ran": ran,
        "total": results.total(found.values()),
    })


def _own_order(request, pk):
    order = get_object_or_404(SponsorOrder.objects.select_related("event"), pk=pk)
    if order.buyer_id != request.user.pk and (
        not request.user.is_moderator or order.status == SponsorOrder.Status.DRAFT
    ):
        raise Http404
    return order


@login_required
def order_detail(request, pk):
    order = _own_order(request, pk)
    if order.status == SponsorOrder.Status.DRAFT:
        return redirect("sponsor_preview", pk=order.pk)
    return render(request, "sponsors/order.html", {
        "order": order,
        "results": results.for_order(order) if order.has_results else None,
        "issue_date": (
            services.issue_date(order.starts_on)
            if order.product == SponsorOrder.Product.NEWSLETTER else None
        ),
    })


@login_required
def order_return(request, pk):
    """Where Stripe sends the buyer after paying.

    The webhook is the source of truth, but it can arrive a second after the
    buyer does, so this reads the session too rather than showing "at
    checkout" to someone who has just paid.
    """
    order = _own_order(request, pk)
    if order.status == SponsorOrder.Status.CHECKOUT:
        try:
            order = services.sync_checkout(order)
        except (stripe.StripeError, payments.NotConfigured):
            logger.exception("could not read checkout for sponsor order %s", order.pk)
    return redirect("sponsor_order", pk=order.pk)


@login_required
@require_POST
def order_withdraw(request, pk):
    order = _own_order(request, pk)
    try:
        order = services.withdraw(order, request.user)
    except services.SponsorError as exc:
        messages.error(request, str(exc))
    else:
        if order.status == SponsorOrder.Status.PROCESSING:
            messages.info(request, "Withdrawing. Stripe is slow to answer; this page will update once it has.")
        else:
            messages.success(request, "Withdrawn. Nothing was charged.")
    return redirect("sponsor_order", pk=order.pk)


@csrf_exempt
@require_POST
def webhook(request):
    """Stripe's notifications. Authenticated by signature, not by session."""
    try:
        event = payments.parse_webhook(
            request.body, request.headers.get("Stripe-Signature", "")
        )
    except (ValueError, stripe.SignatureVerificationError):
        return HttpResponseBadRequest("bad signature")
    try:
        services.handle_webhook(event)
    except (stripe.StripeError, payments.NotConfigured, DatabaseError):
        # A 500 asks Stripe to deliver it again later, which is the point.
        logger.exception("webhook %s could not be applied", event.id)
        return HttpResponse(status=500)
    return HttpResponse("ok")

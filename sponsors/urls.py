from django.urls import path

from . import views

urlpatterns = [
    path("sponsor/", views.sponsor_info, name="sponsor_info"),
    path("sponsor/code/", views.use_code, name="sponsor_code"),
    path("sponsor/event/", views.pick_event, name="sponsor_pick_event"),
    path("sponsor/terms/", views.terms, name="sponsor_terms"),
    path("sponsor/weekly-email/", views.book_newsletter, name="sponsor_newsletter"),
    path("sponsor/ad/", views.book_ad, name="sponsor_ad"),
    path("sponsor/image/<int:pk>/", views.ad_image, name="sponsor_image"),
    path("sponsor/go/<int:pk>/", views.go, name="sponsor_go"),
    path("sponsor/promote/<slug:slug>/frame/", views.promote_frame, name="sponsor_promote_frame"),
    path("sponsor/promote/<slug:slug>/", views.promote, name="sponsor_promote"),
    path("sponsor/orders/", views.my_orders, name="sponsor_orders"),
    path("sponsor/orders/<int:pk>/", views.order_detail, name="sponsor_order"),
    path("sponsor/orders/<int:pk>/preview/", views.preview, name="sponsor_preview"),
    path("sponsor/orders/<int:pk>/preview/frame/", views.preview_frame, name="sponsor_preview_frame"),
    path("sponsor/orders/<int:pk>/edit/", views.draft_edit, name="sponsor_draft_edit"),
    path("sponsor/orders/<int:pk>/discard/", views.draft_discard, name="sponsor_draft_discard"),
    path("sponsor/orders/<int:pk>/reopen/", views.order_reopen, name="sponsor_order_reopen"),
    path("sponsor/orders/<int:pk>/return/", views.order_return, name="sponsor_order_return"),
    path("sponsor/orders/<int:pk>/withdraw/", views.order_withdraw, name="sponsor_order_withdraw"),
    path("sponsor/stripe/webhook/", views.webhook, name="sponsor_webhook"),
]

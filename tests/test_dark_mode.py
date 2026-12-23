"""Dark mode: who gets it, and whether it can be read.

The failure worth guarding is a colour that does not move with the rest: a
shade missing from the palette leaves pale text on a pale box, and only for
readers whose device is set to dark.
"""

import re
from pathlib import Path

import pytest
from django.urls import reverse

from core.models import SiteConfig
from core.themes import Theme

from .test_theme_contrast import (
    AA_NORMAL,
    CATEGORY_TEXT_MIX,
    CATEGORY_TINT_MIX,
    contrast,
    srgb_mix,
)

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"

AUTO = 'media="(prefers-color-scheme: dark)"'


def dark_links(client, url="index"):
    html = client.get(reverse(url)).content.decode()
    return re.findall(r'<link[^>]*dark\.css"[^>]*>', html)


@pytest.mark.django_db
def test_signed_out_follows_the_device(client):
    links = dark_links(client)
    assert len(links) == 1
    assert AUTO in links[0]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "mode,expected", [("auto", AUTO), ("dark", 'media="all"'), ("light", None)]
)
def test_the_choice_reaches_every_page(client, submitter, mode, expected):
    client.force_login(submitter)
    response = client.post(reverse("set_color_mode"), {"color_mode": mode})
    assert response.status_code == 302

    for url in ("index", "profile", "account_email"):
        links = dark_links(client, url)
        if expected is None:
            assert not links
        else:
            assert len(links) == 1 and expected in links[0]


@pytest.mark.django_db
def test_profile_marks_the_current_choice(client, submitter):
    submitter.color_mode = "dark"
    submitter.save()
    client.force_login(submitter)
    html = client.get(reverse("profile")).content.decode()
    pressed = re.findall(r'value="(\w+)"\s+aria-pressed="true"', html)
    assert pressed == ["dark"]


@pytest.mark.django_db
def test_an_unknown_choice_is_refused(client, submitter):
    client.force_login(submitter)
    response = client.post(reverse("set_color_mode"), {"color_mode": "sepia"})
    assert response.status_code == 400
    submitter.refresh_from_db()
    assert submitter.color_mode == "auto"


@pytest.mark.django_db
def test_choosing_needs_an_account_and_a_post(client, submitter):
    assert client.post(reverse("set_color_mode"), {"color_mode": "dark"}).status_code == 302
    client.force_login(submitter)
    assert client.get(reverse("set_color_mode")).status_code == 405
    submitter.refresh_from_db()
    assert submitter.color_mode == "auto"


@pytest.mark.django_db
def test_a_theme_brings_its_own_dark_stylesheet_last(client):
    config = SiteConfig.load()
    config.theme = "river"
    config.save()
    html = client.get(reverse("index")).content.decode()
    # Equal specificity throughout, so the order is what makes it work.
    assert (
        html.index("themes/river.css")
        < html.index('/dark.css"')
        < html.index("themes/river-dark.css")
    )


def test_a_theme_without_dark_colours_stays_light():
    assert not Theme("x", "X", "", stylesheet="themes/x.css").has_dark
    assert Theme("x", "X", "").has_dark


# ---------------------------------------------------------------------------
# The palette
# ---------------------------------------------------------------------------


def css_vars(path):
    text = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
    return dict(re.findall(r"--([a-z0-9-]+):\s*([^;]+);", text))


def palette_shades():
    text = (STATIC / "palette.js").read_text(encoding="utf-8")
    shades = {"white"}
    for hue, body in re.findall(r"(\w+): \{([^{}]*)\}", text):
        shades |= {f"{hue}-{n}" for n in re.findall(r'(\d+): "', body)}
    return shades


def test_every_shade_in_use_has_a_dark_value():
    used = set()
    files = [
        p for p in (ROOT / "templates").rglob("*.html")
        # Email has its own colours, and the admin its own dark mode.
        if "email" not in p.parts and "admin" not in p.parts
    ]
    files += ROOT.glob("*/forms.py")
    for path in files:
        used |= set(
            re.findall(
                r"\b(?:bg|text|border(?:-[trblxy])?|ring|divide|decoration|"
                r"accent|fill|stroke|outline|placeholder|from|via|to)-"
                r"(white|[a-z]+-(?:50|[1-9]00|950))\b",
                path.read_text(encoding="utf-8"),
            )
        )
    assert len(used) > 20
    assert used <= palette_shades()
    assert palette_shades() == set(css_vars(STATIC / "dark.css"))


def hexed(channels):
    return "#" + "".join(f"{int(c):02x}" for c in channels.split())


@pytest.mark.parametrize("theme", ["classic", "river"])
@pytest.mark.parametrize(
    "fg,bg",
    [
        *[(f"slate-{n}", s) for n in (500, 600, 700, 900) for s in ("white", "slate-50")],
        ("slate-700", "slate-100"),
        ("white", "slate-900"),
        *[(f"amber-{n}", "amber-50") for n in (700, 800, 900)],
        ("amber-800", "amber-100"),
        *[(f"red-{n}", s) for n in (600, 700, 800) for s in ("white", "red-50")],
        ("red-800", "red-100"),
        ("emerald-800", "emerald-100"),
        ("emerald-900", "emerald-50"),
        ("sky-800", "sky-50"),
        ("rose-800", "rose-100"),
    ],
)
def test_shared_pairs_read_in_the_dark(theme, fg, bg):
    values = css_vars(STATIC / "dark.css")
    if theme == "river":
        values |= css_vars(STATIC / "themes" / "river-dark.css")
    ratio = contrast(hexed(values[fg]), hexed(values[bg]))
    assert ratio >= AA_NORMAL, f"{fg} on {bg} is {ratio:.2f}:1"


@pytest.fixture(scope="module")
def river():
    return css_vars(STATIC / "themes" / "river.css") | css_vars(
        STATIC / "themes" / "river-dark.css"
    )


@pytest.mark.parametrize(
    "fg,bg",
    [
        ("ink", "card"),
        ("ink", "sand"),
        ("ink-2", "card"),
        ("ink-2", "sand"),
        ("ink-2", "sand-2"),
        ("ink", "sand-3"),
        ("heading", "card"),
        ("heading", "sand"),
        ("river", "card"),
        ("river", "sand"),
        ("moss", "card"),
    ],
)
def test_river_reads_in_the_dark(river, fg, bg):
    ratio = contrast(river[fg], river[bg])
    assert ratio >= AA_NORMAL, f"{fg} on {bg} is {ratio:.2f}:1"


def test_a_chosen_chip_reads_in_the_dark(river):
    assert contrast("#ffffff", river["selected"]) >= AA_NORMAL


def test_river_categories_read_in_the_dark(river):
    for name, hue in river.items():
        if not name.startswith("cat-"):
            continue
        text = srgb_mix(hue, river["ink"], CATEGORY_TEXT_MIX)
        tint = srgb_mix(hue, river["card"], CATEGORY_TINT_MIX)
        assert contrast(text, river["card"]) >= AA_NORMAL, name
        assert contrast(text, tint) >= AA_NORMAL, name

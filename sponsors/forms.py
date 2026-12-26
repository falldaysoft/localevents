from django import forms

from content.images import ImageRejected, normalise
from core.limits import URL_MAX_LENGTH

INPUT = "w-full rounded-lg border border-slate-300 px-3 py-2"


AGREE = (
    "I agree to the sponsor terms. An editor reviews every sponsorship, and my "
    "card is charged only if it is approved."
)


class PromoteForm(forms.Form):
    starts_on = forms.DateField(
        label="Start on",
        # The run and its estimate follow the date as it is changed.
        widget=forms.DateInput(attrs={
            "type": "date", "class": INPUT, "hx-get": "", "hx-trigger": "change",
            "hx-target": "#run", "hx-select": "#run", "hx-swap": "outerHTML",
        }),
        help_text="It starts on this day, or when an editor approves it if "
        "that is later.",
    )
    note = forms.CharField(
        label="A note for the editor (optional)",
        required=False,
        max_length=1000,
        widget=forms.Textarea(attrs={"rows": 3, "class": INPUT}),
    )
    agree = forms.BooleanField(
        label=AGREE,
    )


class WeeklyForm(forms.Form):
    """What the weekly email's sponsor says, and which week it says it in."""

    week = forms.DateField(
        error_messages={"required": "Choose a week."},
        # Drawn by the template as a calendar of radio buttons.
        widget=forms.HiddenInput,
    )
    headline = forms.CharField(
        max_length=80, widget=forms.TextInput(attrs={"class": INPUT}),
        help_text="Up to 80 characters.",
    )
    body = forms.CharField(
        label="A sentence or two", max_length=240,
        widget=forms.Textarea(attrs={"rows": 3, "class": INPUT}),
        help_text="Up to 240 characters.",
    )
    link_url = forms.URLField(
        label="Link", max_length=URL_MAX_LENGTH, assume_scheme="https",
        widget=forms.URLInput(attrs={"class": INPUT, "placeholder": "https://"}),
        help_text="Where a reader goes when they press it.",
    )
    note = forms.CharField(
        label="A note for the editor (optional)", required=False, max_length=1000,
        widget=forms.Textarea(attrs={"rows": 2, "class": INPUT}),
    )
    agree = forms.BooleanField(label=AGREE)

    def clean_body(self):
        # One paragraph everywhere it appears; line breaks would survive in
        # the plain-text email and nowhere else.
        return " ".join(self.cleaned_data["body"].split())

    def clean_link_url(self):
        # URLField takes ftp: too, which no reader should be sent to.
        url = self.cleaned_data["link_url"]
        if not url.lower().startswith(("http://", "https://")):
            raise forms.ValidationError("Use an http or https link.")
        return url

    def creative(self):
        names = ("headline", "body", "link_url", "image_alt")
        return {n: self.cleaned_data[n] for n in names if n in self.cleaned_data}


class AdForm(WeeklyForm):
    """A timeline ad: the same words, and a picture."""

    # FileField, not ImageField: `content.images` does the checking, and its
    # messages say what to do about a HEIC or an SVG.
    image = forms.FileField(
        label="Picture",
        widget=forms.ClearableFileInput(attrs={"accept": "image/*", "class": "block w-full text-sm"}),
        help_text="JPEG, PNG or WebP. A landscape picture around 1200 × 800 works best.",
    )
    image_alt = forms.CharField(
        label="What the picture shows", max_length=200,
        widget=forms.TextInput(attrs={"class": INPUT}),
        help_text="Read aloud to people who can't see it.",
    )
    field_order = ["week", "headline", "body", "link_url", "image", "image_alt", "note", "agree"]

    def __init__(self, *args, has_image=False, **kwargs):
        super().__init__(*args, **kwargs)
        if has_image:
            self.fields["image"].required = False
            self.fields["image"].label = "A different picture (optional)"

    def clean_image(self):
        if not self.cleaned_data["image"]:
            return None  # Changing a draft, and keeping its picture.
        try:
            return normalise(self.cleaned_data["image"])
        except ImageRejected as exc:
            raise forms.ValidationError(str(exc)) from exc


class DecisionForm(forms.Form):
    note = forms.CharField(
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 3, "class": INPUT}),
    )

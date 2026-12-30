from django import forms

from content.images import ImageRejected, normalise
from core.limits import URL_MAX_LENGTH

INPUT = "w-full rounded-lg border border-slate-300 px-3 py-2"


class PromoteForm(forms.Form):
    starts_on = forms.DateField(
        label="Start on",
        # The run and its estimate follow the date as it is changed.
        widget=forms.DateInput(attrs={
            "type": "date", "class": INPUT, "hx-get": "", "hx-trigger": "change",
            "hx-target": "#run", "hx-select": "#run", "hx-swap": "outerHTML",
            # The code box comes back to the date that was chosen.
            "hx-select-oob": "#code",
        }),
    )
    agree = forms.BooleanField()

    def __init__(self, *args, first=None, last=None, **kwargs):
        super().__init__(*args, **kwargs)
        for name, day in (("min", first), ("max", last)):
            if day:
                self.fields["starts_on"].widget.attrs[name] = day.isoformat()


class WeeklyForm(forms.Form):
    """What the weekly email's sponsor says, and which week it says it in."""

    week = forms.DateField(
        error_messages={"required": "Choose a week."},
        # Drawn by the template as a menu, with the taken weeks marked.
        widget=forms.HiddenInput,
    )
    headline = forms.CharField(
        max_length=80,
        widget=forms.TextInput(attrs={"class": INPUT, "placeholder": "Your business or offer"}),
    )
    body = forms.CharField(
        label="A sentence or two", max_length=240,
        widget=forms.Textarea(attrs={"rows": 3, "class": INPUT}),
    )
    link_url = forms.URLField(
        label="Link", max_length=URL_MAX_LENGTH, assume_scheme="https",
        # Not type="url": browsers refuse "yourshop.com" there, before the
        # https:// can be filled in for them.
        widget=forms.TextInput(attrs={
            "class": INPUT, "placeholder": "yourshop.com", "inputmode": "url",
            "autocapitalize": "none", "spellcheck": "false",
        }),
        help_text="Where people go when they tap it.",
    )

    def __init__(self, *args, booked=False, **kwargs):
        super().__init__(*args, **kwargs)
        if booked:
            del self.fields["week"]  # Already held on their card.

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
        return {n: self.cleaned_data[n] for n in ("headline", "body", "link_url")}


class AdForm(WeeklyForm):
    """A front page ad: the same words, and a picture."""

    # FileField, not ImageField: `content.images` does the checking, and its
    # messages say what to do about a HEIC or an SVG.
    image = forms.FileField(
        label="Picture",
        widget=forms.ClearableFileInput(attrs={"accept": "image/*", "class": "block w-full text-sm"}),
        help_text="A photo, logo or poster.",
    )
    field_order = ["week", "image", "headline", "body", "link_url"]

    def __init__(self, *args, has_image=False, **kwargs):
        super().__init__(*args, **kwargs)
        if has_image:
            self.fields["image"].required = False
            self.fields["image"].label = "Swap the picture"
            self.fields["image"].help_text = ""

    def creative(self):
        # Read out for the picture. The headline names whose ad it is, which
        # beats asking a shopkeeper to write alt text.
        return super().creative() | {"image_alt": self.cleaned_data["headline"]}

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

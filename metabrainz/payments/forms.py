from flask_wtf import FlaskForm
from flask_babel import gettext, lazy_gettext
from wtforms import StringField, BooleanField
from wtforms.fields import RadioField, DecimalField, IntegerField
from wtforms.fields.simple import HiddenField
from wtforms.validators import DataRequired, Optional, ValidationError
from metabrainz.i18n import N_
from metabrainz.payments import Currency


DONOR_VISIBILITY_CHOICES = (
    ("public", N_("Show my billing name and my username if I provide one")),
    ("username", N_("Show only my username")),
    ("anonymous", N_("Donate anonymously")),
)


class BasePaymentForm(FlaskForm):
    amount = DecimalField(validators=[DataRequired(lazy_gettext("You need to specify amount!"))])
    currency = RadioField(
        choices=[
            (Currency.US_Dollar.value, lazy_gettext("USD")),
            (Currency.Euro.value, lazy_gettext("EUR")),
        ],
        default=Currency.US_Dollar.value,
        validators=[DataRequired(lazy_gettext("You need to specify currency!"))],
    )
    recurring = BooleanField()


class DonationForm(BasePaymentForm):
    editor = StringField(default="", filters=[lambda value: (value or "").strip()])  # MusicBrainz username
    editor_id = HiddenField(render_kw={"disabled": True})
    can_contact = BooleanField()
    # Enable this only for protected gifts so an older Stripe handler will hide both.
    anonymous = HiddenField(default="yes", render_kw={"disabled": True})
    visibility = RadioField(
        choices=DONOR_VISIBILITY_CHOICES,
        validators=[DataRequired(lazy_gettext("Choose how to appear on the donor list."))],
    )

    def validate_visibility(self, field):
        legacy = self.anonymous.raw_data
        conflicting = legacy and (legacy != ["yes"] or field.data == "public")
        if len(field.raw_data or []) != 1 or conflicting or (self.editor_id.raw_data and field.data != "username"):
            raise ValidationError(gettext("Choose one option for the donor list."))

    def validate_editor(self, field):
        if self.visibility.data == "username" and (not field.data or len(field.raw_data or []) != 1):
            raise ValidationError(gettext("Enter your MusicBrainz username."))


class PaymentForm(BasePaymentForm):
    """Payment form for organizations."""
    currency = HiddenField()
    invoice_number = IntegerField(validators=[Optional()])

    def validate(self, extra_validators=None):
        result = super().validate(extra_validators=extra_validators)
        if not self.recurring.data and not self.invoice_number.data:
            self.invoice_number.errors.append(lazy_gettext("You need to specify invoice number!"))
            result = False
        return result

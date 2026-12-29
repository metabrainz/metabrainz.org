from flask_wtf import FlaskForm
from flask_babel import lazy_gettext
from wtforms import StringField, BooleanField
from wtforms.fields import RadioField, DecimalField, IntegerField
from wtforms.fields.simple import HiddenField
from wtforms.validators import DataRequired, Optional
from metabrainz.payments import Currency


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
    can_contact = BooleanField()
    anonymous = RadioField(
        choices=[
            ("yes", lazy_gettext("Anonymous")),
            ("no", lazy_gettext("Show my full name")),
        ],
        validators=[DataRequired(lazy_gettext("Choose how we should list your donation."))],
    )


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

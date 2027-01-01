from __future__ import division

from sqlalchemy import and_, case, exists, text

from metabrainz.model import db, Supporter
from metabrainz.model.user import User
from metabrainz.payments import Currency, SUPPORTED_CURRENCIES
from metabrainz.payments.forms import DONOR_VISIBILITY_CHOICES
from metabrainz.payments.receipts import send_receipt
from metabrainz.admin import AdminModelView
from sqlalchemy.sql import func, desc
from flask import current_app, request
from datetime import datetime
from werkzeug.datastructures import MultiDict
from wtforms import SelectField
from wtforms.validators import Optional, ValidationError
import stripe
import logging


PAYMENT_METHOD_STRIPE = 'stripe'
PAYMENT_METHOD_PAYPAL = 'paypal'
PAYMENT_METHOD_WEPAY = 'wepay'  # no longer supported
PAYMENT_METHOD_CHECK = 'check'
PAYPAL_USERNAME_PREFIX = "username-only-"


class StripeChargeNotReadyError(Exception):
    """Raised when Stripe has not finished settling a charge we were notified about."""


def stripe_get(obj, key):
    """Read an optional key out of a Stripe object.

    Stripe's StripeObject is not a dict subclass and has no ``get()``, so only
    the ``in``/``[]`` protocol can be used to read it safely. Fields Stripe drops
    entirely between API versions are absent rather than null, so subscripting them
    raises KeyError; this returns None for both cases.
    """
    if obj is None or key not in obj:
        return None
    return obj[key]


def _stripe_metadata_bool(metadata, key):
    value = stripe_get(metadata, key)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "true":
            return True
        if normalized == "false":
            return False
    raise ValueError(f"Invalid Stripe boolean metadata for {key}: {value!r}")


class Payment(db.Model):
    __tablename__ = 'payment'
    __table_args__ = (
        db.CheckConstraint(
            "NOT show_username_only OR (is_donation IS TRUE AND anonymous IS TRUE)",
            name="payment_username_only_check",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)

    # Personal details
    first_name = db.Column(db.Unicode, nullable=False)
    last_name = db.Column(db.Unicode, nullable=False)
    is_donation = db.Column(db.Boolean, nullable=False)
    email = db.Column(db.Unicode, nullable=False)
    address_street = db.Column(db.Unicode)
    address_city = db.Column(db.Unicode)
    address_state = db.Column(db.Unicode)
    address_postcode = db.Column(db.Unicode)
    address_country = db.Column(db.Unicode)

    # Donation-specific columns
    editor_name = db.Column(db.Unicode)  # MusicBrainz username
    editor_id = db.Column(db.Integer)  # MusicBrainz row id
    can_contact = db.Column(db.Boolean)
    anonymous = db.Column(db.Boolean)
    show_username_only = db.Column(db.Boolean, nullable=False, server_default=db.false())

    # Organization-specific columns
    invoice_number = db.Column(db.Integer)
    supporter_id = db.Column(db.Integer, db.ForeignKey('supporter.id', ondelete="SET NULL", onupdate="CASCADE"))

    # Transaction details
    payment_date = db.Column(db.DateTime(timezone=True), default=datetime.utcnow)
    payment_method = db.Column(db.Enum(
        PAYMENT_METHOD_STRIPE,
        PAYMENT_METHOD_PAYPAL,
        PAYMENT_METHOD_WEPAY,  # legacy
        PAYMENT_METHOD_CHECK,
        name='payment_method_types'
    ))
    transaction_id = db.Column(db.Unicode)
    amount = db.Column(db.Numeric(11, 2), nullable=False)
    fee = db.Column(db.Numeric(11, 2))
    currency = db.Column(
        db.Enum(
            Currency.US_Dollar.value,
            Currency.Euro.value,
            name='payment_currency'
        ),
        nullable=False,
        default='usd',
    )
    memo = db.Column(db.Unicode)

    def __str__(self):
        return 'Payment #%s' % self.id

    @property
    def visibility(self):
        if self.show_username_only:
            return "username"
        return "anonymous" if self.anonymous else "public"

    @visibility.setter
    def visibility(self, value):
        # An unrelated edit must not turn a historical NULL into explicit consent.
        if self.id is None or value != self.visibility:
            self.anonymous = value != "public"
            self.show_username_only = value == "username"

    @classmethod
    def get_by_transaction_id(cls, transaction_id):
        return cls.query.filter_by(transaction_id=str(transaction_id)).first()

    @staticmethod
    def get_nag_days(editor):
        """

        Returns:
            Two values. First one indicates if editor should be nagged:
            -1 = unknown person, 0 = no need to nag, 1 = should be nagged.
            Second is...
        """
        days_per_dollar = 6
        result = db.session.execute(
            text(
                "SELECT ((amount + COALESCE(fee, 0)) * :days_per_dollar) - "
                "((extract(epoch from now()) - extract(epoch from payment_date)) / 86400) as nag "
                "FROM payment "
                # Credit follows the account regardless of visibility. Only legacy
                # gifts without an account can fall back to the stored name.
                "WHERE editor_id = ("
                '       SELECT id FROM "user" WHERE id > 0 AND NOT deleted AND lower(name) = lower(:editor)'
                "   ) OR (editor_id IS NULL AND NOT show_username_only AND lower(editor_name) = lower(:editor)) "
                "ORDER BY nag DESC "
                "LIMIT 1"
            ),
            {'editor': editor, 'days_per_dollar': days_per_dollar}
        ).fetchone()

        if result is None:
            return -1, 0
        elif result[0] >= 0:
            return 0, result[0]
        else:
            return 1, result[0]

    @classmethod
    def _public_donations(cls):
        """Remove private fields before either listing can render or aggregate them."""
        # Legacy NULL flags mean named by date, but are excluded from totals.
        named = cls.anonymous.is_not(True)
        return db.session.query(
            cls.id, cls.payment_date, cls.amount, cls.fee, cls.currency, cls.anonymous,
            case((named, cls.first_name)).label("first_name"),
            case((named, cls.last_name)).label("last_name"),
            case((named, cls.editor_name), else_=User.name).label("editor_name"),
            User.id.label("public_editor_id"),
        ).select_from(cls).outerjoin(User, and_(
            cls.show_username_only.is_(True),
            User.id == cls.editor_id,
            User.id > 0,
            User.deleted.is_(False),
            User.name != "",
            func.lower(User.name) == func.lower(cls.editor_name),
        )).filter(cls.is_donation.is_(True))

    @classmethod
    def get_recent_donations(cls, limit=None, offset=None):
        """Return the donation count and a page of public rows, newest first."""
        query = cls._public_donations()
        count = query.count()
        query = query.order_by(cls.payment_date.desc(), cls.id.desc())
        return count, query.limit(limit).offset(offset).all()

    @classmethod
    def get_biggest_donations(cls, limit=None, offset=None):
        """Return the number of public groups and a page of their net totals."""
        donation = cls._public_donations().subquery().c
        username_only = donation.public_editor_id.is_not(None)
        # Keep the existing named groups. Username totals are per account and currency.
        currency = case((username_only, donation.currency))
        query = db.session.query(
            donation.first_name, donation.last_name, donation.editor_name,
            donation.anonymous, donation.public_editor_id, currency.label("currency"),
            func.max(donation.payment_date).label("payment_date"),
            func.sum(donation.amount).label("amount"),
            func.sum(donation.fee).label("fee"),
        ).filter(donation.anonymous.is_(False) | username_only).group_by(
            donation.first_name, donation.last_name, donation.editor_name,
            donation.anonymous, donation.public_editor_id, currency,
        )
        count = query.count()
        query = query.order_by(desc("amount"), func.max(donation.id).desc())
        return count, query.limit(limit).offset(offset).all()

    @staticmethod
    def get_active_editor(editor_name):
        """Resolve the local account using the same name comparison as MusicBrainz."""
        user = User.get(name=editor_name, deleted=False) if editor_name else None
        return user if user is not None and user.id > 0 else None

    @classmethod
    def get_user_id(cls, editor_name):
        user = cls.get_active_editor(editor_name)
        return user.id if user is not None else None

    def _set_donor(self, editor, anonymous, username_only=False, expected_id=None):
        """Associate the donation only after checking the provider's privacy and identity fields."""
        name = editor.strip() if isinstance(editor, str) else None
        editor_id = self.get_user_id(name)
        self.visibility = "anonymous"
        if username_only or expected_id is not None:
            # A renewal must still refer to the account checked at checkout.
            # Reminder credit uses the name, so a mismatch must leave both fields unset.
            if not (anonymous is True and username_only and editor_id and str(editor_id) == expected_id):
                return
            self.visibility = "username"
        elif anonymous is False:
            self.visibility = "public"
        self.editor_name = name
        self.editor_id = editor_id

    @classmethod
    def process_paypal_ipn(cls, form):
        """Processor for PayPal IPNs (Instant Payment Notifications).

        Should be used only after IPN request is verified. See PayPal documentation for
        more info about the process.

        Args:
            form: The form parameters from IPN request that contains IPN variables.
                See https://developer.paypal.com/docs/classic/ipn/integration-guide/IPNandPDTVariables/
                for more info about them.
        """
        logging.debug('Processing PayPal IPN...')

        # Only processing completed donations
        if form['payment_status'] != 'Completed':
            logging.info("PayPal: Payment is not completed: %s", form["payment_status"])
            return

        account_ids = current_app.config['PAYPAL_ACCOUNT_IDS']  # "currency => account" mapping

        if form['mc_currency'].lower() not in SUPPORTED_CURRENCIES:
            logging.warning("PayPal IPN: Unsupported currency")
            return

        # We shouldn't process transactions to address for payments
        # TODO: Clarify what this address is
        if form['business'] == current_app.config['PAYPAL_BUSINESS']:
            logging.info('PayPal: Received payment to address for payments.')
            return

        # Checking if payment was sent to the right account depending on the currency
        if form['mc_currency'].upper() in account_ids:
            receiver_email_expected = current_app.config['PAYPAL_ACCOUNT_IDS'][form['mc_currency'].upper()]
            if receiver_email_expected != form['receiver_email']:
                logging.warning("Received payment to an unexpected address", extra={
                    "currency": form['mc_currency'],
                    "received_to_address": form['receiver_email'],
                    "expected_address": receiver_email_expected,
                })
        if form['receiver_email'] not in account_ids.values():
            logging.warning('PayPal: Unexpected receiver email', extra={
                "received_to_address": form['receiver_email'],
            })

        if float(form['mc_gross']) < 0.50:
            # Tiny donation
            logging.info('PayPal: Tiny donation')
            return

        # Checking that txn_id has not been previously processed
        if cls.get_by_transaction_id(form['txn_id']) is not None:
            logging.info('PayPal: Transaction ID has been used before', extra={
                "transaction_id": form['txn_id'],
            })
            return

        form = MultiDict(form)
        options = cls._extract_paypal_ipn_options(form)

        # If donation option (whether it is donation or not) is not specified, assuming
        # that this payment is donation. This is done to support old IPN messages.
        is_donation = options.get("is_donation", "yes") == "yes"

        new_payment = cls(
            is_donation=is_donation,
            first_name=form['first_name'],
            last_name=form['last_name'],
            email=form['payer_email'],
            address_street=form.get('address_street'),
            address_city=form.get('address_city'),
            address_state=form.get('address_state'),
            address_postcode=form.get('address_zip'),
            address_country=form.get('address_country'),
            amount=float(form['mc_gross']) - float(form['mc_fee']),
            fee=float(form['mc_fee']),
            transaction_id=form['txn_id'],
            currency=form['mc_currency'].lower(),
            payment_method=PAYMENT_METHOD_PAYPAL,
        )

        if is_donation:
            anonymous = {"yes": True, "no": False}.get(options.get("anonymous"))
            editor = form.get("custom")
            item_number = form.get("item_number", "")
            if (not isinstance(item_number, str) or len(form.getlist("item_number")) > 1
                    or len(form.getlist("custom")) > 1):
                anonymous = None
                editor = None
                item_number = ""
            # Other item numbers on older subscriptions are unrelated to privacy.
            username_only = item_number.startswith(PAYPAL_USERNAME_PREFIX)
            if anonymous is None:
                # Legacy unchecked boxes can be omitted or returned as N/A.
                logging.warning("PayPal: Missing or ambiguous donation visibility")
            new_payment._set_donor(
                editor, anonymous, username_only=username_only,
                expected_id=item_number.removeprefix(PAYPAL_USERNAME_PREFIX) if username_only else None,
            )

            contact_opt = options.get("contact")
            if contact_opt is None:
                logging.warning("PayPal: Contact option is missing")
            else:
                new_payment.can_contact = contact_opt == "yes"

        else:
            invoice_num_opt = options.get("invoice_number")
            if invoice_num_opt is None:
                logging.warning("PayPal: Invoice number is missing from org payment")
            else:
                new_payment.invoice_number = int(invoice_num_opt)

            if supporter_id := form.get("custom"):
                try:
                    new_payment.supporter_id = int(supporter_id)
                except ValueError:
                    logging.warning("PayPal: Invalid supporter_id in custom field")

        db.session.add(new_payment)
        db.session.commit()
        logging.info('PayPal: Payment added. ID: %s.', new_payment.id)

        # The payment is already committed and the duplicate guard above stops a
        # retried IPN from getting this far, so a mail failure must not bubble up
        # and fail the webhook.
        try:
            send_receipt(
                email=new_payment.email,
                date=new_payment.payment_date,
                amount=new_payment.amount,
                name='%s %s' % (new_payment.first_name, new_payment.last_name),
                is_donation=new_payment.is_donation,
                editor_name=new_payment.editor_name,
            )
        except Exception:
            logging.exception("PayPal: Error sending receipt for payment %s", new_payment.id)

    @staticmethod
    def _extract_paypal_ipn_options(form: dict) -> dict:
        """Extracts all options from a PayPal IPN.

        This is necessary because the order or numbering of options might not
        what you expect it to be.

        Returns:
            Dictionary that maps options (by name) to their values.
        """
        if not isinstance(form, MultiDict):
            form = MultiDict(form)
        options = {}
        for number in range(1, 11):
            names = form.getlist(f"option_name{number}")
            values = form.getlist(f"option_selection{number}")
            for name in names:
                # Never let an ambiguous option overwrite an earlier privacy choice.
                if name in options or len(names) != 1 or len(values) != 1:
                    options[name] = None
                else:
                    options[name] = values[0]
        return options

    @classmethod
    def log_subscription_charge(cls, currency, invoice):
        """ Log successful Stripe charges for a recurring payment/donation """
        if currency.lower() == "usd":
            api_key = current_app.config["STRIPE_KEYS"]["USD"]["SECRET"]
        else:
            api_key = current_app.config["STRIPE_KEYS"]["EUR"]["SECRET"]
        charge_id = stripe_get(invoice, "charge")
        if not charge_id:
            raise StripeChargeNotReadyError(f"Invoice {invoice['id']} has no charge yet")

        charge = stripe.Charge.retrieve(charge_id, expand=["balance_transaction"], api_key=api_key)
        metadata = invoice["lines"]["data"][0]["metadata"]
        return cls._log_stripe_charge(charge, metadata)

    @classmethod
    def log_one_time_charge(cls, currency, session):
        """ Log successful Stripe charge for one time payment/donation """
        if currency.lower() == "usd":
            api_key = current_app.config["STRIPE_KEYS"]["USD"]["SECRET"]
        else:
            api_key = current_app.config["STRIPE_KEYS"]["EUR"]["SECRET"]
        payment_intent = stripe.PaymentIntent.retrieve(session["payment_intent"],
                                                       expand=["latest_charge.balance_transaction"],
                                                       api_key=api_key)
        charge = payment_intent["latest_charge"]
        if charge is None:
            raise StripeChargeNotReadyError(
                f"Payment intent {payment_intent['id']} has no charge yet"
            )

        metadata = payment_intent["metadata"]
        return cls._log_stripe_charge(charge, metadata)

    @classmethod
    def _log_stripe_charge(cls, charge, metadata):
        """Log successful Stripe charge.

        Args:
            session: The charge object from Stripe. More information about it is
                available at https://stripe.com/docs/api/python#charge_object.
        """
        current_app.logger.debug("Processing Stripe charge...")

        # Transaction already exists in the database, do not insert again
        if db.session.query(exists().where(Payment.transaction_id == charge["id"])).scalar():
            return

        details = charge["billing_details"]
        address = details["address"]

        transaction = charge["balance_transaction"]
        if transaction is None:
            # Stripe sometimes notifies us before the balance transaction exists, and we
            # need its net/fee amounts. Ask Stripe to redeliver the event later instead.
            raise StripeChargeNotReadyError(
                f"Balance transaction for charge {charge['id']} is not available yet"
            )

        currency = transaction["currency"].lower()
        if currency not in SUPPORTED_CURRENCIES:
            current_app.logger.warning("Unsupported currency: ", transaction["currency"])
            return

        is_donation = _stripe_metadata_bool(metadata, "is_donation")

        new_donation = cls(
            first_name=details["name"],
            last_name="",
            amount=transaction["net"] / 100,  # cents should be converted
            fee=transaction["fee"] / 100,  # cents should be converted
            currency=currency,
            transaction_id=charge["id"],
            payment_method=PAYMENT_METHOD_STRIPE,
            is_donation=is_donation,
            email=details["email"],
            address_street=address["line1"],  # TODO: stripe also gives line2, should we use it?
            address_city=address["city"],
            address_state=address["state"],
            address_postcode=address["postal_code"],
            address_country=address["country"],
        )

        if new_donation.is_donation:
            try:
                new_donation.can_contact = _stripe_metadata_bool(metadata, "can_contact")
            except ValueError:
                new_donation.can_contact = False
            try:
                anonymous = _stripe_metadata_bool(metadata, "anonymous")
                username_only = ("show_username_only" in metadata
                                 and _stripe_metadata_bool(metadata, "show_username_only"))
            except ValueError:
                logging.warning("Stripe: Missing or invalid donation visibility")
                anonymous, username_only = None, False
            new_donation._set_donor(
                stripe_get(metadata, "editor"), anonymous, username_only, stripe_get(metadata, "editor_id"),
            )

        else:  # Organization payment
            invoice_number = stripe_get(metadata, "invoice_number")
            if invoice_number is not None:
                new_donation.invoice_number = invoice_number
            supporter_id = stripe_get(metadata, "supporter_id")
            if supporter_id is not None:
                new_donation.supporter_id = supporter_id

        db.session.add(new_donation)
        db.session.commit()
        logging.info("Stripe: Payment added. ID: %s.", new_donation.id)

        # The payment is already committed and the duplicate guard above stops a
        # retried webhook from getting this far, so a mail failure must not bubble
        # up and fail the webhook.
        try:
            send_receipt(
                email=new_donation.email,
                date=new_donation.payment_date,
                amount=new_donation.amount,
                name=new_donation.first_name,  # Last name is not used with Stripe
                is_donation=new_donation.is_donation,
                editor_name=new_donation.editor_name,
            )
        except Exception:
            logging.exception("Stripe: Error sending receipt for payment %s", new_donation.id)


def _validate_donor_preferences(form, field):
    if not (form.is_donation.object_data or form.is_donation.data):
        return
    # A memo edit from an older tab must not undo a change to credit or consent.
    if (request.form.getlist("original_visibility") != [field.object_data]
            or request.form.getlist("original_editor") != [form.editor_name.object_data or ""]
            or request.form.getlist("original_can_contact") != ["yes" if form.can_contact.object_data else "no"]):
        field.data = field.object_data
        form.editor_name.data = form.editor_name.object_data
        form.can_contact.data = form.can_contact.object_data
        raise ValidationError("The donor's preferences have changed. Review the current values and save again.")
    # WTForms otherwise takes the first of multiple values or keeps the
    # existing choice on a stale form containing the old anonymous checkbox.
    if field.errors or len(field.raw_data or []) != 1 or "anonymous" in request.form:
        # A second save must not publish the first, rejected option.
        field.data = field.object_data
        raise ValidationError("Choose one donor list option and save again.")


class PaymentAdminView(AdminModelView):
    column_labels = dict(
        id='ID',
        is_donation='Donation',
        invoice_number='Invoice number',
        supporter_id='Supporter ID',
        editor_name='MusicBrainz username',
        address_street='Street',
        address_city='City',
        address_state='State',
        address_postcode='Postal code',
        address_country='Country',
    )
    column_descriptions = dict(
        can_contact='This donor may be contacted',
        amount='USD',
        fee='USD',
    )
    column_list = (
        'id',
        'email',
        'first_name',
        'last_name',
        'is_donation',
        'amount',
        'fee',
        'supporter_id',
        'invoice_number',
    )
    form_extra_fields = {
        "visibility": SelectField("Donor's choice", choices=DONOR_VISIBILITY_CHOICES,
                                  validators=[_validate_donor_preferences]),
    }
    form_columns = (
        'first_name',
        'last_name',
        'email',
        'payment_date',
        'address_street',
        'address_city',
        'address_state',
        'address_postcode',
        'address_country',
        'amount',
        'fee',
        'memo',
        'is_donation',
        'invoice_number',
        'supporter_id',
        'editor_name',
        'can_contact',
        'visibility',
    )

    can_create = False
    can_delete = False
    can_view_details = True
    can_edit = True

    column_details_list = (
        'id',
        'first_name',
        'last_name',
        'email',
        'is_donation',
        'amount',
        'fee',
        'currency',
        'payment_date',
        'payment_method',
        'transaction_id',
        'address_street',
        'address_city',
        'address_state',
        'address_postcode',
        'address_country',
        'editor_name',
        'can_contact',
        'visibility',
        'invoice_number',
        'memo',
    )

    details_template = 'admin/payments/details.html'
    edit_template = 'admin/payments/edit.html'

    def __init__(self, session, **kwargs):
        super(PaymentAdminView, self).__init__(Payment, session, name='Payments', **kwargs)

    def is_visible(self):
        # Hide from menu - accessed only via edit/details links
        return False

    def edit_form(self, obj=None):
        if obj is not None and request.method == "POST":
            # Keep the original values used by the validator current through commit.
            db.session.refresh(obj, with_for_update=True)
        form = super().edit_form(obj)
        # Stripe puts the complete billing name in first_name. Editing a donor's
        # preferences must not require splitting or changing their billing name.
        if obj and obj.is_donation and obj.payment_method == PAYMENT_METHOD_STRIPE and not obj.last_name:
            form.last_name.validators = [Optional()]
            form.last_name.flags.required = False
        return form

    def on_model_change(self, form, model, is_created):
        if not model.is_donation:
            model.show_username_only = False
            return
        if (model.editor_name != form.editor_name.object_data
                or (model.show_username_only and form.visibility.object_data != "username")):
            model.editor_name = (model.editor_name or "").strip()
            with db.session.no_autoflush:
                model.editor_id = Payment.get_user_id(model.editor_name)
            if model.show_username_only and model.editor_id is None:
                raise ValidationError("Username-only donations require an active MusicBrainz account.")

    def after_model_change(self, form, new_donation, is_created):
        if is_created:
            send_receipt(
                email=new_donation.email,
                date=new_donation.payment_date,
                amount=new_donation.amount,
                name='%s %s' % (new_donation.first_name, new_donation.last_name),
                is_donation=new_donation.is_donation,
                editor_name=new_donation.editor_name,
            )

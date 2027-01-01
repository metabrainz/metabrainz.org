import copy
from unittest.mock import patch

from flask import current_app
from stripe import StripeObject
from werkzeug.datastructures import MultiDict

from metabrainz.model import db
from metabrainz.model.payment import Payment, StripeChargeNotReadyError
from metabrainz.model.user import User
from metabrainz.payments import Currency
from metabrainz.supporter.copy_mb_row_ids import copy_row_ids
from metabrainz.testing import FlaskTestCase


class PaymentModelGeneralTestCase(FlaskTestCase):
    """General tests for the Payment model."""

    @patch("metabrainz.supporter.copy_mb_row_ids.copy_row_ids_for_table")
    def test_import_only_fills_missing_legacy_ids(self, copy_table):
        db.session.add_all([User(id=171, name="brook", password=""), User(id=202, name="river", password="")])
        db.session.flush()

        def gift(name, editor_id=None, username_only=False):
            return Payment(first_name="Private", last_name="Donor", email="donor@example.org", amount=10,
                           is_donation=True, anonymous=True, editor_name=name, editor_id=editor_id,
                           show_username_only=username_only)

        original = gift("river", 171, True)
        legacy = gift("River")
        unlinked = gift("RIVER", username_only=True)
        db.session.add_all([original, legacy, unlinked])
        db.session.commit()
        # Simulate the remote response, exercising both local queries.
        copy_row_ids()
        fetch, update = next(call.args[1:] for call in copy_table.call_args_list if call.args[0] == "payment")
        connection = db.session.connection()
        self.assertEqual(connection.exec_driver_sql(fetch).scalars().all(), ["River"])
        connection.exec_driver_sql(update, ((202, "river"),))
        db.session.commit()
        self.assertEqual((original.editor_id, legacy.editor_id, unlinked.editor_id), (171, 202, None))
        self.assertEqual(Payment.get_biggest_donations(), (0, []))

    def test_get_by_transaction_id(self):
        new = Payment()
        new.is_donation = True
        new.first_name = "Tester"
        new.last_name = "Testing"
        new.email = "test@example.org"
        new.transaction_id = "TEST"
        new.amount = 42.50
        new.currency = "eur"
        db.session.add(new)
        db.session.commit()

        result = Payment.get_by_transaction_id("TEST")
        self.assertIsNotNone(result)

        bad_result = Payment.get_by_transaction_id("MISSING")
        self.assertIsNone(bad_result)


class PaymentModelPayPalTestCase(FlaskTestCase):
    """PayPal-specific tests."""

    def setUp(self):
        super(PaymentModelPayPalTestCase, self).setUp()
        self.base_form = {
            # This is not a complete set of values:
            "first_name": "Tester",
            "last_name": "Testing",
            "custom": "tester",  # MusicBrainz username
            "payer_email": "test@example.org",
            "receiver_email": current_app.config["PAYPAL_ACCOUNT_IDS"]["USD"],
            "business": "donations@metabrainz.org",
            "address_street": "1 Main St",
            "address_city": "San Jose",
            "address_state": "CA",
            "address_country": "United States",
            "address_zip": "95131",
            "mc_currency": "USD",
            "mc_gross": "42.50",
            "mc_fee": "1",
            "txn_id": "TEST1",
            "payment_status": "Completed",

            # Additional variables:
            "option_name1": "anonymous",
            "option_selection1": "yes",
            "option_name2": "contact",
            "option_selection2": "yes",
        }

    @patch("metabrainz.model.payment.send_receipt")
    def test_username_only_gifts_have_their_own_total(self, send_receipt):
        user = User.add(name="river", unconfirmed_email="river@example.org", password=None)
        db.session.flush()
        for amount, anonymous, username_only in [(10, "no", False), (20, "yes", True),
                                                 (30, "yes", True), (5, "yes", False)]:
            form = dict(self.base_form, txn_id=str(amount), mc_gross=str(amount + 1),
                        first_name="Alex" if amount == 10 else "Private", last_name="Lee",
                        custom="RIVER" if amount == 20 else "river", option_selection1=anonymous)
            if username_only:
                form["item_number"] = f"username-only-{user.id}"
            Payment.process_paypal_ipn(form)

        count, recent = Payment.get_recent_donations()
        self.assertEqual(count, 4)
        self.assertEqual(len(recent), 4)
        count, totals = Payment.get_biggest_donations()
        self.assertEqual(count, 2)
        self.assertEqual([(row.first_name, row.editor_name, row.amount, row.fee) for row in totals],
                         [(None, "river", 50, 2), ("Alex", "river", 10, 1)])
        self.assertEqual(totals[0].currency, "usd")
        self.assertEqual(totals[0].payment_date, Payment.get_by_transaction_id("30").payment_date)
        self.assertEqual(send_receipt.call_count, 4)

    @patch("metabrainz.model.payment.send_receipt")
    def test_ambiguous_paypal_visibility_is_anonymous(self, send_receipt):
        user = User.add(name="tester", password=None, unconfirmed_email="test@example.org")
        db.session.flush()
        marker = f"username-only-{user.id}"
        for index, changes in enumerate([
            {},  # Legacy explicit anonymity, or a lost item_number.
            {"option_selection1": []},
            {"option_selection1": "unknown"},
            {"option_selection1": ["no", "yes"]},
            {"option_name3": "anonymous", "option_selection3": "no"},
            {"option_name1": ["anonymous", "contact"], "option_selection1": "no"},
            {"item_number": marker, "option_selection1": "no"},
            {"item_number": marker, "option_selection1": []},
            {"item_number": [marker, marker]},
            {"item_number": marker, "custom": ["tester", "other"]},
            {"item_number": marker, "custom": "missing"},
            {"item_number": marker, "custom": "  "},
            {"item_number": "username-only-0"},
            {"item_number": "username-only-", "option_selection1": "no"},
            {"item_number": user.id, "option_selection1": "no"},
            {"item_number": f"username-only-{user.id + 1}"},
            {"item_number": "username-only-invalid", "option_selection1": "no"},
        ]):
            with self.subTest(changes=changes):
                form = MultiDict(dict(self.base_form, txn_id=str(index), **changes))
                Payment.process_paypal_ipn(form)
                payment = Payment.get_by_transaction_id(index)
                self.assertIs(payment.anonymous, True)
                self.assertIs(payment.show_username_only, False)
        self.assertEqual(Payment.get_biggest_donations(), (0, []))
        self.assertEqual(send_receipt.call_count, Payment.query.count())

    @patch("metabrainz.model.payment.send_receipt")
    def test_paypal_renewal_with_mismatched_account_does_not_credit_the_name(self, send_receipt):
        user = User.add(name="tester", password=None, unconfirmed_email="test@example.org")
        db.session.flush()
        form = dict(self.base_form, txn_type="subscr_payment", item_number=f"username-only-{user.id + 1}")
        Payment.process_paypal_ipn(form)
        Payment.process_paypal_ipn(form)
        payment = Payment.get_by_transaction_id(form["txn_id"])
        self.assertEqual(payment.visibility, "anonymous")
        self.assertIsNone(payment.editor_id)
        self.assertIsNone(payment.editor_name)
        self.assertEqual(Payment.get_nag_days(user.name)[0], -1)
        self.assertEqual(Payment.get_biggest_donations(), (0, []))
        send_receipt.assert_called_once()
        self.assertEqual(send_receipt.call_args.kwargs["name"], "Tester Testing")

    @patch("metabrainz.model.payment.send_receipt")
    def test_legacy_paypal_renewals_require_explicit_permission_to_show_a_name(self, send_receipt):
        user = User.add(name="tester", password=None, unconfirmed_email="test@example.org")
        db.session.flush()
        for index, choice in enumerate((None, "", "N/A", "yes", "no")):
            with self.subTest(choice=choice):
                form = dict(self.base_form, txn_id=str(index), txn_type="subscr_payment")
                if choice is None:
                    del form["option_name1"], form["option_selection1"]
                else:
                    form["option_selection1"] = choice
                Payment.process_paypal_ipn(form)
                payment = Payment.get_by_transaction_id(index)
                self.assertEqual(payment.visibility, "public" if choice == "no" else "anonymous")
                if choice == "yes":
                    self.assertEqual(payment.editor_id, user.id)
                    self.assertEqual(Payment.get_nag_days(user.name)[0], 0)
        count, totals = Payment.get_biggest_donations()
        self.assertEqual(count, 1)
        self.assertEqual(totals[0].amount, 41.5)
        self.assertEqual(send_receipt.call_count, 5)

    @patch("metabrainz.model.payment.send_receipt")
    def test_paypal_legacy_item_number_preserves_an_explicit_choice(self, send_receipt):
        for item in ("legacy-subscription", "username-onlyLegacy"):
            for choice in ("no", "yes"):
                with self.subTest(item=item, choice=choice):
                    form = dict(self.base_form, txn_type="subscr_payment", item_number=item,
                                txn_id=item + choice, option_selection1=choice)
                    Payment.process_paypal_ipn(form)
                    payment = Payment.get_by_transaction_id(form["txn_id"])
                    self.assertIs(payment.anonymous, choice == "yes")
                    self.assertIs(payment.show_username_only, False)
        self.assertEqual(send_receipt.call_count, 4)

    def test_process_paypal_ipn(self):
        Payment.process_paypal_ipn(self.base_form)
        # Donation should be in the DB now
        payments = Payment.query.all()
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0].transaction_id, "TEST1")

        relatively_bad_form = copy.deepcopy(self.base_form)
        relatively_bad_form["txn_id"] = "TEST2"
        relatively_bad_form["mc_gross"] = "0.49"
        Payment.process_paypal_ipn(relatively_bad_form)
        # There should still be one recorded donation
        self.assertEqual(len(Payment.query.all()), 1)

        bad_form = copy.deepcopy(self.base_form)
        relatively_bad_form["txn_id"] = "TEST3"
        bad_form["business"] = current_app.config["PAYPAL_BUSINESS"]
        Payment.process_paypal_ipn(bad_form)
        # There should still be one recorded donation
        self.assertEqual(len(Payment.query.all()), 1)

        super_bad_form = copy.deepcopy(self.base_form)
        relatively_bad_form["txn_id"] = "TEST4"
        super_bad_form["payment_status"] = "Refunded"  # What kind of monster would do that?!
        Payment.process_paypal_ipn(super_bad_form)
        # There should still be one recorded donation
        self.assertEqual(len(Payment.query.all()), 1)

    def test_currency_case(self):
        """Try with different letter cases in the currency value."""
        form = copy.deepcopy(self.base_form)
        form["mc_currency"] = "UsD"
        Payment.process_paypal_ipn(form)
        payments = Payment.query.all()
        self.assertEqual(payments[0].currency, Currency.US_Dollar.value)

    def test_paypal_logs_outcome_without_donor_data(self):
        with self.assertLogs(level="INFO") as logs:
            Payment.process_paypal_ipn(dict(self.base_form, payment_status="Pending"))
            Payment.process_paypal_ipn(dict(self.base_form, mc_gross="0.01"))
        self.assertIn("Pending", logs.output[0])
        self.assertIn("Tiny donation", logs.output[1])
        for record in logs.records:
            self.assertNotIn("ipn_content", record.__dict__)
            self.assertNotIn(self.base_form["payer_email"], record.getMessage())

    def test_currency_euro(self):
        form = copy.deepcopy(self.base_form)
        form["mc_currency"] = "eur"
        Payment.process_paypal_ipn(form)
        payments = Payment.query.all()
        self.assertEqual(payments[0].currency, Currency.Euro.value)

    def test_unknown_currency(self):
        form = copy.deepcopy(self.base_form)
        form["mc_currency"] = "rub"
        Payment.process_paypal_ipn(form)
        payments = Payment.query.all()
        # Should ignore this payment notification
        self.assertEqual(len(payments), 0)

    def test_extract_paypal_ipn_options(self):
        form = copy.deepcopy(self.base_form)
        self.assertDictEqual(Payment._extract_paypal_ipn_options(form), {
            "anonymous": "yes",
            "contact": "yes",
        })

        self.assertDictEqual(Payment._extract_paypal_ipn_options({
            "option_name1": "contact",
            "option_name2": "anonymous",
            "option_name3": "is_donation",
            "option_selection1": "N/A",
            "option_selection2": "yes",
            "option_selection3": "yes",
        }), {
            "contact": "N/A",
            "anonymous": "yes",
            "is_donation": "yes",
        })


class PaymentModelStripeTestCase(FlaskTestCase):
    """Stripe-specific tests."""

    def setUp(self):
        super(PaymentModelStripeTestCase, self).setUp()
        self.session_without_metadata = {
            "id": "cs_test_a1Xnl40m2FIdI4qWQme3Sy2gPd2RnA4D764BqtueKvQC0sCfkQbWPnkZeU",
            "object": "checkout.session",
            "after_expiration": None,
            "allow_promotion_codes": None,
            "amount_subtotal": 5000,
            "amount_total": 5000,
            "automatic_tax": {
                "enabled": False,
                "liability": None,
                "status": None
            },
            "billing_address_collection": "required",
            "cancel_url": "https://test.metabrainz.org/payment/cancelled?is_donation=True",
            "client_reference_id": None,
            "client_secret": None,
            "consent": None,
            "consent_collection": None,
            "created": 1721063848,
            "currency": "usd",
            "currency_conversion": None,
            "custom_fields": [
            ],
            "custom_text": {
                "after_submit": None,
                "shipping_address": None,
                "submit": None,
                "terms_of_service_acceptance": None
            },
            "customer": None,
            "customer_creation": "if_required",
            "customer_details": {
                "address": {
                    "city": "Delhi",
                    "country": "IN",
                    "line1": "Chandni Chowk",
                    "line2": None,
                    "postal_code": "110006",
                    "state": "DL"
                },
                "email": "test@gmail.com",
                "name": "Lucifer",
                "phone": None,
                "tax_exempt": "none",
                "tax_ids": [
                ]
            },
            "customer_email": None,
            "expires_at": 1721150248,
            "invoice": None,
            "invoice_creation": {
                "enabled": False,
                "invoice_data": {
                    "account_tax_ids": None,
                    "custom_fields": None,
                    "description": None,
                    "footer": None,
                    "issuer": None,
                    "metadata": {
                    },
                    "rendering_options": None
                }
            },
            "livemode": False,
            "locale": None,
            "metadata": {
            },
            "mode": "payment",
            "payment_intent": "pi_3PcsXqISlclrXlsU1mOuLu09",
            "payment_link": None,
            "payment_method_collection": "if_required",
            "payment_method_configuration_details": None,
            "payment_method_options": {
                "card": {
                    "request_three_d_secure": "automatic"
                }
            },
            "payment_method_types": [
                "card"
            ],
            "payment_status": "paid",
            "phone_number_collection": {
                "enabled": False
            },
            "recovered_from": None,
            "saved_payment_method_options": None,
            "setup_intent": None,
            "shipping": None,
            "shipping_address_collection": None,
            "shipping_options": [
            ],
            "shipping_rate": None,
            "status": "complete",
            "submit_type": "donate",
            "subscription": None,
            "success_url": "https://test.metabrainz.org/payment/complete?is_donation=True",
            "total_details": {
                "amount_discount": 0,
                "amount_shipping": 0,
                "amount_tax": 0
            },
            "ui_mode": "hosted",
            "url": None
        }
        self.payment_intent = {
            "amount": 5000,
            "amount_capturable": 0,
            "amount_details": {
                "tip": {}
            },
            "amount_received": 5000,
            "application": None,
            "application_fee_amount": None,
            "automatic_payment_methods": None,
            "canceled_at": None,
            "cancellation_reason": None,
            "capture_method": "automatic",
            "client_secret": "",
            "confirmation_method": "automatic",
            "created": 1721063918,
            "currency": "usd",
            "customer": None,
            "description": "Donation to the MetaBrainz Foundation",
            "id": "pi_3PcsXqISlclrXlsU1mOuLu09",
            "invoice": None,
            "last_payment_error": None,
            "latest_charge": {
                "amount": 5000,
                "amount_captured": 5000,
                "amount_refunded": 0,
                "application": None,
                "application_fee": None,
                "application_fee_amount": None,
                "balance_transaction": {
                    "amount": 5000,
                    "available_on": 1721174400,
                    "created": 1721063919,
                    "currency": "usd",
                    "description": "Donation to the MetaBrainz Foundation",
                    "exchange_rate": None,
                    "fee": 175,
                    "fee_details": [
                        {
                            "amount": 175,
                            "application": None,
                            "currency": "usd",
                            "description": "Stripe processing fees",
                            "type": "stripe_fee"
                        }
                    ],
                    "id": "txn_3PcsXqISlclrXlsU1eOyDsoF",
                    "net": 4825,
                    "object": "balance_transaction",
                    "reporting_category": "charge",
                    "source": "ch_3PcsXqISlclrXlsU1OR5YDF6",
                    "status": "pending",
                    "type": "charge"
                },
                "billing_details": {
                    "address": {
                        "city": "Delhi",
                        "country": "IN",
                        "line1": "Chandni Chowk",
                        "line2": None,
                        "postal_code": "110006",
                        "state": "DL"
                    },
                    "email": "kartikohri13@gmail.com",
                    "name": "KARTIK OHRI",
                    "phone": None
                },
                "calculated_statement_descriptor": "METABRAINZ FOUNDATION",
                "captured": True,
                "created": 1721063919,
                "currency": "usd",
                "customer": None,
                "description": "Donation to the MetaBrainz Foundation",
                "destination": None,
                "dispute": None,
                "disputed": False,
                "failure_balance_transaction": None,
                "failure_code": None,
                "failure_message": None,
                "fraud_details": {},
                "id": "ch_3PcsXqISlclrXlsU1OR5YDF6",
                "invoice": None,
                "livemode": False,
                "metadata": {
                    "anonymous": "False",
                    "can_contact": "False",
                    "editor": "lucifer",
                    "is_donation": "True"
                },
                "object": "charge",
                "on_behalf_of": None,
                "order": None,
                "outcome": {
                    "network_status": "approved_by_network",
                    "reason": None,
                    "risk_level": "normal",
                    "risk_score": 38,
                    "seller_message": "Payment complete.",
                    "type": "authorized"
                },
                "paid": True,
                "payment_intent": "pi_3PcsXqISlclrXlsU1mOuLu09",
                "payment_method": "pm_1PcsXpISlclrXlsUAKE1YVd2",
                "payment_method_details": {
                    "card": {
                        "amount_authorized": 5000,
                        "brand": "visa",
                        "checks": {
                            "address_line1_check": "pass",
                            "address_postal_code_check": "pass",
                            "cvc_check": "pass"
                        },
                        "country": "US",
                        "exp_month": 1,
                        "exp_year": 2026,
                        "extended_authorization": {
                            "status": "disabled"
                        },
                        "fingerprint": "4mEB6pJ8j7eJWcK2",
                        "funding": "credit",
                        "incremental_authorization": {
                            "status": "unavailable"
                        },
                        "installments": None,
                        "last4": "4242",
                        "mandate": None,
                        "multicapture": {
                            "status": "unavailable"
                        },
                        "network": "visa",
                        "network_token": {
                            "used": False
                        },
                        "overcapture": {
                            "maximum_amount_capturable": 5000,
                            "status": "unavailable"
                        },
                        "three_d_secure": None,
                        "wallet": None
                    },
                    "type": "card"
                },
                "radar_options": {},
                "receipt_email": None,
                "receipt_number": None,
                "receipt_url": "",
                "refunded": False,
                "review": None,
                "shipping": None,
                "source": None,
                "source_transfer": None,
                "statement_descriptor": None,
                "statement_descriptor_suffix": None,
                "status": "succeeded",
                "transfer_data": None,
                "transfer_group": None
            },
            "livemode": False,
            "metadata": {
                "anonymous": "False",
                "can_contact": "False",
                "editor": "lucifer",
                "is_donation": "True"
            },
            "next_action": None,
            "object": "payment_intent",
            "on_behalf_of": None,
            "payment_method": "pm_1PcsXpISlclrXlsUAKE1YVd2",
            "payment_method_configuration_details": None,
            "payment_method_options": {
                "card": {
                    "installments": None,
                    "mandate_options": None,
                    "network": None,
                    "request_three_d_secure": "automatic"
                }
            },
            "payment_method_types": [
                "card"
            ],
            "processing": None,
            "receipt_email": None,
            "review": None,
            "setup_future_usage": None,
            "shipping": None,
            "source": None,
            "statement_descriptor": None,
            "statement_descriptor_suffix": None,
            "status": "succeeded",
            "transfer_data": None,
            "transfer_group": None
        }

    def stripe_payment_intent(self, metadata=None, **overrides):
        """Build a PaymentIntent the way the Stripe client hands one back.

        Stripe deserialises responses into StripeObject, which is *not* a dict and
        does not implement the dict API (notably ``get()``). A fixture left as a
        plain dict silently tests a type that never reaches production, so every
        fixture must go through construct_from.
        """
        payload = copy.deepcopy(self.payment_intent)
        if metadata is not None:
            payload["metadata"] = metadata
        payload.update(overrides)
        return StripeObject.construct_from(payload, "sk_test")

    @patch("stripe.PaymentIntent")
    def test_log_stripe_charge_donation(self, mock_stripe):
        # Function should execute without any exceptions
        mock_stripe.retrieve.return_value = self.stripe_payment_intent({
            "is_donation": "True",
            "editor": "lucifer",
            "anonymous": "False",
            "can_contact": "False"
        })
        session = self.session_without_metadata.copy()
        Payment.log_one_time_charge("usd", session)
        self.assertEqual(len(Payment.query.all()), 1)

    @patch("stripe.PaymentIntent")
    def test_log_stripe_charge_accepts_lowercase_boolean_metadata(self, mock_stripe):
        mock_stripe.retrieve.return_value = self.stripe_payment_intent({
            "is_donation": "true",
            "editor": "lucifer",
            "anonymous": "false",
            "can_contact": "true",
        })

        Payment.log_one_time_charge("usd", self.session_without_metadata)

        payment = Payment.query.one()
        self.assertIs(payment.is_donation, True)
        self.assertIs(payment.anonymous, False)
        self.assertIs(payment.can_contact, True)

    @patch("metabrainz.model.payment.send_receipt")
    @patch("stripe.PaymentIntent.retrieve")
    @patch("stripe.Charge.retrieve")
    def test_username_only_stripe_charges_and_replays(self, charge, intent, send_receipt):
        user = User.add(name="river", password=None, unconfirmed_email="river@example.org")
        db.session.flush()
        metadata = {"is_donation": "true", "editor": "river", "editor_id": str(user.id),
                    "anonymous": "True", "show_username_only": "true", "can_contact": "False"}
        unsettled = self.stripe_payment_intent(metadata)
        unsettled["latest_charge"]["balance_transaction"] = None
        intent.return_value = unsettled
        with self.assertRaises(StripeChargeNotReadyError):
            Payment.log_one_time_charge("usd", self.session_without_metadata)
        send_receipt.assert_not_called()
        intent.return_value = self.stripe_payment_intent(metadata)
        Payment.log_one_time_charge("usd", self.session_without_metadata)
        Payment.log_one_time_charge("usd", self.session_without_metadata)

        invoice = self.stripe_invoice(charge="ch_renewal", lines={"data": [{"metadata": metadata}]})
        charge.return_value = self.stripe_payment_intent()["latest_charge"]
        charge.return_value["id"] = "ch_renewal"
        Payment.log_subscription_charge("usd", invoice)
        Payment.log_subscription_charge("usd", invoice)

        self.assertEqual(Payment.query.count(), 2)
        self.assertEqual(send_receipt.call_count, 2)
        for payment in Payment.query.all():
            self.assertIs(payment.anonymous, True)
            self.assertIs(payment.show_username_only, True)
            self.assertEqual(payment.editor_id, user.id)
            self.assertEqual(payment.first_name, send_receipt.call_args.kwargs["name"])
        self.assertEqual(Payment.get_biggest_donations()[0], 1)

    @patch("metabrainz.model.payment.send_receipt")
    def test_mismatched_stripe_account_gets_no_reminder_credit(self, send_receipt):
        user = User.add(name="river", password=None, unconfirmed_email="test@example.org")
        db.session.flush()
        intent = self.stripe_payment_intent({
            "is_donation": "true", "editor": user.name, "editor_id": str(user.id + 1),
            "anonymous": "true", "show_username_only": "true", "can_contact": "true",
        })
        for attempt in range(2):
            Payment._log_stripe_charge(intent["latest_charge"], intent["metadata"])
        payment = Payment.query.one()
        self.assertEqual(payment.visibility, "anonymous")
        self.assertIsNone(payment.editor_id)
        self.assertIsNone(payment.editor_name)
        self.assertEqual(Payment.get_nag_days(user.name)[0], -1)
        self.assertIs(payment.can_contact, True)
        send_receipt.assert_called_once()

    @patch("metabrainz.model.payment.send_receipt")
    def test_missing_or_inconsistent_stripe_visibility_is_anonymous(self, send_receipt):
        user = User.add(name="river", password=None, unconfirmed_email="river@example.org")
        db.session.flush()
        protected = {"show_username_only": "true", "editor_id": str(user.id)}
        for index, fields in enumerate([
            {}, {"anonymous": True}, {"anonymous": "unknown"},
            {"anonymous": "true", "show_username_only": "yes"},
            {"anonymous": "false", "show_username_only": "invalid"},
            {"anonymous": "false", **protected}, protected,
            {"anonymous": "true", "show_username_only": True},
            {"anonymous": "true", **protected, "editor": ""},
            {"anonymous": "true", **protected, "editor_id": -1},
            {"anonymous": "true", **protected, "editor_id": "invalid"},
        ]):
            with self.subTest(fields=fields):
                intent = self.stripe_payment_intent({"is_donation": True, "editor": "river", **fields})
                charge = intent["latest_charge"]
                charge["id"] = f"ch_{index}"
                Payment._log_stripe_charge(charge, intent["metadata"])
                payment = Payment.get_by_transaction_id(charge["id"])
                self.assertIs(payment.anonymous, True)
                self.assertIs(payment.show_username_only, False)
                self.assertIs(payment.can_contact, False)
        self.assertEqual(Payment.get_biggest_donations(), (0, []))
        self.assertEqual(send_receipt.call_count, Payment.query.count())

    @patch("stripe.PaymentIntent")
    def test_log_stripe_charge_payment(self, mock_stripe):
        # Function should execute without any exceptions
        mock_stripe.retrieve.return_value = self.stripe_payment_intent({
            "is_donation": "False",
            "email": "mail@example.com",
            "invoice_number": 42,
        })
        Payment.log_one_time_charge("usd", self.session_without_metadata)
        self.assertEqual(len(Payment.query.all()), 1)

    @patch("stripe.PaymentIntent")
    def test_log_stripe_charge_payment_with_invoice_number(self, mock_stripe):
        mock_stripe.retrieve.return_value = self.stripe_payment_intent({
            "is_donation": "False",
            "invoice_number": 42,
        })
        Payment.log_one_time_charge("usd", self.session_without_metadata)
        payments = Payment.query.all()
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0].invoice_number, 42)

    @patch("stripe.PaymentIntent")
    def test_log_stripe_charge_payment_without_invoice_number(self, mock_stripe):
        mock_stripe.retrieve.return_value = self.stripe_payment_intent({
            "is_donation": "False",
        })
        Payment.log_one_time_charge("usd", self.session_without_metadata)
        payments = Payment.query.all()
        self.assertEqual(len(payments), 1)
        self.assertIsNone(payments[0].invoice_number)

    @patch("stripe.PaymentIntent")
    def test_log_stripe_charge_without_balance_transaction(self, mock_stripe):
        """Stripe can notify us before the balance transaction has settled."""
        payment_intent = self.stripe_payment_intent()
        payment_intent["latest_charge"]["balance_transaction"] = None
        mock_stripe.retrieve.return_value = payment_intent

        with self.assertRaises(StripeChargeNotReadyError):
            Payment.log_one_time_charge("usd", self.session_without_metadata)

        self.assertEqual(len(Payment.query.all()), 0)

    @patch("stripe.PaymentIntent")
    def test_log_stripe_charge_without_charge(self, mock_stripe):
        mock_stripe.retrieve.return_value = self.stripe_payment_intent(latest_charge=None)

        with self.assertRaises(StripeChargeNotReadyError):
            Payment.log_one_time_charge("usd", self.session_without_metadata)

        self.assertEqual(len(Payment.query.all()), 0)

    @staticmethod
    def stripe_invoice(**overrides):
        """Build an invoice.paid payload the way Stripe hands one back."""
        payload = {
            "id": "in_test_1",
            "object": "invoice",
            "lines": {"data": [{"metadata": {
                "is_donation": "True",
                "editor": "lucifer",
                "anonymous": "False",
                "can_contact": "False",
            }}]},
        }
        payload.update(overrides)
        return StripeObject.construct_from(payload, "sk_test")

    @patch("stripe.Charge")
    def test_log_subscription_charge(self, mock_charge):
        mock_charge.retrieve.return_value = self.stripe_payment_intent()["latest_charge"]

        Payment.log_subscription_charge("usd", self.stripe_invoice(charge="ch_test_1"))

        self.assertEqual(mock_charge.retrieve.call_args[0][0], "ch_test_1")
        self.assertEqual(len(Payment.query.all()), 1)

    @patch("stripe.Charge")
    def test_log_subscription_charge_without_charge_field(self, mock_charge):
        """Newer Stripe API versions dropped Invoice.charge, so the key is absent
        rather than null. Subscripting it raises KeyError before the guard runs."""
        with self.assertRaises(StripeChargeNotReadyError):
            Payment.log_subscription_charge("usd", self.stripe_invoice())

        mock_charge.retrieve.assert_not_called()
        self.assertEqual(len(Payment.query.all()), 0)

    @patch("stripe.Charge")
    def test_log_subscription_charge_with_null_charge(self, mock_charge):
        with self.assertRaises(StripeChargeNotReadyError):
            Payment.log_subscription_charge("usd", self.stripe_invoice(charge=None))

        mock_charge.retrieve.assert_not_called()
        self.assertEqual(len(Payment.query.all()), 0)

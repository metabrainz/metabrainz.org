import hashlib
import hmac
import json
import time
from unittest.mock import patch, MagicMock

from flask import url_for
from requests.exceptions import Timeout
from werkzeug.datastructures import MultiDict

from metabrainz.model import db
from metabrainz.model.payment import StripeChargeNotReadyError
from metabrainz.model.supporter import Supporter
from metabrainz.model.user import User
from metabrainz.testing import FlaskTestCase


class StripePayViewTestCase(FlaskTestCase):

    @classmethod
    def create_app(cls):
        app = super().create_app()
        app.config['WTF_CSRF_ENABLED'] = False
        return app

    def _create_supporter(self, **kwargs):
        user = User.add(
            name='test_user',
            unconfirmed_email='test@example.org',
            password='testing',
        )
        defaults = dict(
            is_commercial=True,
            contact_name='Test User',
            data_usage_desc='Testing',
            user=user,
        )
        defaults.update(kwargs)
        supporter = Supporter.add(**defaults)
        db.session.flush()
        return supporter

    @patch("stripe.checkout.Session")
    def test_one_time_payment_with_invoice_number(self, mock_session):
        self.client.post(
            url_for("payments_stripe.pay", donation=False),
            data={
                "amount": "100",
                "currency": "usd",
                "invoice_number": "42",
            },
        )

        call_kwargs = mock_session.create.call_args[1]
        metadata = call_kwargs["payment_intent_data"]["metadata"]
        self.assertEqual(metadata["invoice_number"], 42)
        self.assertIn("Invoice 42", call_kwargs["payment_intent_data"]["description"])

    @patch("stripe.checkout.Session")
    def test_one_time_payment_without_invoice_number_fails(self, mock_session):
        """One-time payment without invoice number should redirect to error."""
        resp = self.client.post(
            url_for("payments_stripe.pay", donation=False),
            data={
                "amount": "100",
                "currency": "usd",
            },
        )
        self.assertRedirects(resp, url_for("payments.error", is_donation=False))
        mock_session.create.assert_not_called()

    @patch("stripe.checkout.Session")
    def test_recurring_payment_without_invoice_number(self, mock_session):
        self.client.post(
            url_for("payments_stripe.pay", donation=False),
            data={
                "amount": "100",
                "currency": "usd",
                "recurring": "y",
            },
        )

        call_kwargs = mock_session.create.call_args[1]
        metadata = call_kwargs["subscription_data"]["metadata"]
        self.assertNotIn("invoice_number", metadata)

    @patch("stripe.checkout.Session")
    def test_recurring_payment_with_invoice_number(self, mock_session):
        self.client.post(
            url_for("payments_stripe.pay", donation=False),
            data={
                "amount": "100",
                "currency": "usd",
                "recurring": "y",
                "invoice_number": "42",
            },
        )

        call_kwargs = mock_session.create.call_args[1]
        metadata = call_kwargs["subscription_data"]["metadata"]
        self.assertEqual(metadata["invoice_number"], 42)

    @patch("stripe.checkout.Session")
    def test_one_time_payment_includes_supporter_id(self, mock_session):
        supporter = self._create_supporter()
        self.temporary_login(supporter.user)
        self.client.post(
            url_for("payments_stripe.pay", donation=False),
            data={
                "amount": "100",
                "currency": "usd",
                "invoice_number": "42",
            },
        )

        call_kwargs = mock_session.create.call_args[1]
        metadata = call_kwargs["payment_intent_data"]["metadata"]
        self.assertEqual(metadata["supporter_id"], supporter.id)

    @patch("stripe.checkout.Session")
    def test_recurring_payment_includes_supporter_id(self, mock_session):
        supporter = self._create_supporter()
        self.temporary_login(supporter.user)
        self.client.post(
            url_for("payments_stripe.pay", donation=False),
            data={
                "amount": "100",
                "currency": "usd",
                "recurring": "y",
            },
        )

        call_kwargs = mock_session.create.call_args[1]
        metadata = call_kwargs["subscription_data"]["metadata"]
        self.assertEqual(metadata["supporter_id"], supporter.id)

    @patch("stripe.checkout.Session")
    def test_donation_does_not_include_supporter_id(self, mock_session):
        supporter = self._create_supporter()
        self.temporary_login(supporter.user)
        self.client.post(
            url_for("payments_stripe.pay", donation=True),
            data={
                "amount": "100",
                "currency": "usd",
                "editor": " tester \t",
                "visibility": "public",
            },
        )

        call_kwargs = mock_session.create.call_args[1]
        metadata = call_kwargs["payment_intent_data"]["metadata"]
        self.assertNotIn("supporter_id", metadata)
        self.assertEqual(metadata["editor"], "tester")
        self.assertIs(metadata["anonymous"], False)

    @patch("metabrainz.payments.stripe.views.lookup_editor_id", return_value=17)
    @patch("stripe.checkout.Session.create")
    def test_donation_visibility_metadata(self, create_session, lookup):
        create_session.return_value.url = "https://checkout.example.org/"
        for schedule in ("payment_intent_data", "subscription_data"):
            for mode in ("public", "username", "anonymous"):
                with self.subTest(schedule=schedule, mode=mode):
                    data = {"amount": "42", "currency": "eur", "visibility": mode, "can_contact": "y"}
                    if mode != "public":
                        data["anonymous"] = "yes"
                    if mode == "username":
                        data["editor"] = "  river  "
                        data["editor_id"] = "17"
                    if schedule == "subscription_data":
                        data["recurring"] = "y"
                    response = self.client.post(url_for("payments_stripe.pay", donation=True), data=data)
                    self.assertEqual(response.status_code, 303)
                    metadata = create_session.call_args.kwargs[schedule]["metadata"]
                    self.assertIs(metadata["anonymous"], mode != "public")
                    self.assertIs(metadata["can_contact"], True)
                    if mode == "username":
                        self.assertIs(metadata["show_username_only"], True)
                        self.assertEqual(metadata["editor_id"], "17")
                        self.assertEqual(metadata["editor"], "river")
                        lookup.assert_called_once_with("river")
                    else:
                        self.assertNotIn("show_username_only", metadata)
                        self.assertNotIn("editor_id", metadata)
                        lookup.assert_not_called()
                    lookup.reset_mock()

    @patch("metabrainz.payments.stripe.views.lookup_editor_id")
    @patch("stripe.checkout.Session.create")
    def test_donation_requires_one_valid_choice(self, create_session, lookup):
        for fields in [{}, {"anonymous": "y"}, {"visibility": "other"},
                       {"visibility": ["public", "anonymous"]}, {"visibility": ["public", "public"]},
                       {"visibility": "username", "editor": " \t"},
                       {"visibility": "username", "editor": ["river", "other"]},
                       {"visibility": "public", "anonymous": "yes"}]:
            with self.subTest(fields=fields):
                data = MultiDict({"amount": "21.57", "currency": "eur", "recurring": "y", **fields})
                response = self.client.post(url_for("payments_stripe.pay", donation=True), data=data)
                self.assert400(response)
                self.assertTemplateUsed("payments/donate.html")
                form = self.get_context_variable("form")
                self.assertEqual(str(form.amount.data), "21.57")
                self.assertEqual(form.currency.data, "eur")
                self.assertTrue(form.recurring.data)
                self.assertTrue(form.visibility.errors or form.editor.errors)
                if form.visibility.errors:
                    self.assertFalse(any(option.checked for option in form.visibility))
                self.assertIn(str((form.visibility.errors or form.editor.errors)[0]), response.text)
        create_session.assert_not_called()
        lookup.assert_not_called()

    @patch("metabrainz.payments.requests.get")
    @patch("stripe.checkout.Session.create")
    def test_stripe_accepts_exact_account_without_autocomplete_hits(self, create_session, mock_get):
        db.session.add(User(id=512, name="🎵🎵", password=""))
        db.session.commit()
        mock_get.return_value.json.return_value = [{"current": 1, "pages": 1}]
        create_session.return_value.url = "https://checkout.example.org/"
        data = {"amount": "21.57", "currency": "usd", "visibility": "username",
                "editor": " 🎵🎵 ", "editor_id": "512", "anonymous": "yes"}
        response = self.client.post(url_for("payments_stripe.pay", donation=True), data=data)
        self.assertStatus(response, 303)
        metadata = create_session.call_args.kwargs["payment_intent_data"]["metadata"]
        self.assertEqual(metadata["editor_id"], "512")
        self.assertEqual(metadata["editor"], "🎵🎵")
        self.assertIs(metadata["anonymous"], True)
        self.assertIs(metadata["show_username_only"], True)

    @patch("metabrainz.payments.requests.get")
    @patch("stripe.checkout.Session.create")
    def test_stripe_username_requires_a_local_match(self, create_session, mock_get):
        mock_get.return_value.json.return_value = [{"name": "Brook", "id": 512}]
        data = {"amount": "21.57", "currency": "eur", "visibility": "username",
                "editor": "brook", "editor_id": "512", "anonymous": "yes"}
        response = self.client.post(url_for("payments_stripe.pay", donation=True), data=data)
        self.assertStatus(response, 503)
        self.assertContext("editor_error", "unavailable")
        create_session.assert_not_called()

    @patch("metabrainz.payments.requests.get")
    @patch("stripe.checkout.Session.create")
    def test_stripe_does_not_start_checkout_for_a_conflicting_name_on_a_partial_page(self, create_session, mock_get):
        db.session.add(User(id=512, name="Brook", password=""))
        db.session.commit()
        mock_get.return_value.json.return_value = [
            {"name": "Brook North", "id": 512}, {"current": 1, "pages": 2},
        ]
        create_session.return_value.url = "https://checkout.example.org/"
        data = {"amount": "21.57", "currency": "eur", "visibility": "username",
                "editor": "brook", "editor_id": "512", "anonymous": "yes"}
        response = self.client.post(url_for("payments_stripe.pay", donation=True), data=data)
        self.assertStatus(response, 503)
        self.assertContext("editor_error", "unavailable")
        create_session.assert_not_called()

    @patch("metabrainz.payments.stripe.views.lookup_editor_id", side_effect=[None, Timeout(), 18])
    @patch("stripe.checkout.Session.create")
    def test_username_only_rechecks_before_stripe_checkout(self, create_session, lookup):
        data = {"amount": "42", "currency": "eur", "visibility": "username", "editor": "river",
                "can_contact": "y", "recurring": "y"}
        # The last lookup resolves the same name to a different account.
        cases = [(400, "missing", {}), (503, "unavailable", {}), (400, "missing", {"editor_id": "17"})]
        for status, reason, extra in cases:
            response = self.client.post(url_for("payments_stripe.pay", donation=True), data={**data, **extra})
            self.assertEqual(response.status_code, status)
            self.assertContext("editor_error", reason)
            form = self.get_context_variable("form")
            self.assertEqual(form.editor.data, "river")
            self.assertTrue(form.recurring.data and form.can_contact.data)
            self.assertEqual(form.visibility.data, "username")
        create_session.assert_not_called()


class StripeWebhookViewTestCase(FlaskTestCase):
    """Tests for the inbound Stripe webhook.

    These drive the endpoint the way Stripe does: a signed JSON body. That makes
    stripe.Webhook.construct_event deserialise the payload for real, so the event
    reaching the view is a StripeObject rather than a dict we made up.
    """

    WEBHOOK_SECRET = "whsec_test_secret"

    @classmethod
    def create_app(cls):
        app = super().create_app()
        app.config["WTF_CSRF_ENABLED"] = False
        return app

    def setUp(self):
        super().setUp()
        for currency in ("USD", "EUR"):
            self.app.config["STRIPE_KEYS"][currency]["WEBHOOK_SECRET"] = self.WEBHOOK_SECRET

    def post_event(self, event, currency="usd", secret=None):
        """POST an event with a valid Stripe-Signature header, as Stripe would."""
        payload = json.dumps(event)
        timestamp = int(time.time())
        signature = hmac.new(
            (secret or self.WEBHOOK_SECRET).encode("utf-8"),
            msg=f"{timestamp}.{payload}".encode("utf-8"),
            digestmod=hashlib.sha256,
        ).hexdigest()
        return self.client.post(
            url_for("payments_stripe.webhook", currency=currency),
            data=payload,
            content_type="application/json",
            headers={"Stripe-Signature": f"t={timestamp},v1={signature}"},
        )

    @staticmethod
    def checkout_session_completed(mode="payment"):
        return {
            "id": "evt_test_webhook",
            "object": "event",
            "created": int(time.time()),
            "type": "checkout.session.completed",
            "data": {"object": {
                "id": "cs_test_1",
                "object": "checkout.session",
                "mode": mode,
                "payment_intent": "pi_test_1",
            }},
        }

    def test_webhook_rejects_bad_signature(self):
        response = self.post_event(self.checkout_session_completed(), secret="whsec_wrong")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json, {"error": "invalid signature"})

    def test_webhook_rejects_unknown_currency(self):
        response = self.post_event(self.checkout_session_completed(), currency="gbp")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json, {"error": "invalid currency"})

    @patch("metabrainz.model.Payment.log_one_time_charge")
    def test_webhook_logs_one_time_charge(self, mock_log):
        response = self.post_event(self.checkout_session_completed())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {"status": "ok"})
        mock_log.assert_called_once()
        currency, session = mock_log.call_args[0]
        self.assertEqual(currency, "usd")
        self.assertEqual(session["payment_intent"], "pi_test_1")

    @patch("metabrainz.model.Payment.log_one_time_charge")
    def test_webhook_ignores_subscription_checkout_session(self, mock_log):
        response = self.post_event(self.checkout_session_completed(mode="subscription"))

        self.assertEqual(response.status_code, 200)
        mock_log.assert_not_called()

    @patch("metabrainz.model.Payment.log_subscription_charge")
    def test_webhook_logs_subscription_charge(self, mock_log):
        event = {
            "id": "evt_test_invoice",
            "object": "event",
            "created": int(time.time()),
            "type": "invoice.paid",
            "data": {"object": {"id": "in_test_1", "object": "invoice", "charge": "ch_test_1"}},
        }
        response = self.post_event(event, currency="eur")

        self.assertEqual(response.status_code, 200)
        mock_log.assert_called_once()
        self.assertEqual(mock_log.call_args[0][0], "eur")

    @patch("metabrainz.model.Payment.log_one_time_charge")
    def test_webhook_asks_stripe_to_retry_unsettled_charge(self, mock_log):
        mock_log.side_effect = StripeChargeNotReadyError("balance transaction missing")

        response = self.post_event(self.checkout_session_completed())

        # 5xx makes Stripe redeliver once the charge has settled.
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json, {"error": "charge not ready, please retry"})

    @patch("metabrainz.model.Payment.log_one_time_charge")
    def test_webhook_ignores_unhandled_event_types(self, mock_log):
        event = {
            "id": "evt_test_other",
            "object": "event",
            "created": int(time.time()),
            "type": "customer.created",
            "data": {"object": {"id": "cus_test_1", "object": "customer"}},
        }
        response = self.post_event(event)

        self.assertEqual(response.status_code, 200)
        mock_log.assert_not_called()

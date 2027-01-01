from unittest.mock import patch
from urllib.parse import urlencode

from metabrainz.testing import FlaskTestCase
from metabrainz.model import db
from metabrainz.model.payment import Payment
from metabrainz.model.supporter import Supporter
from metabrainz.model.user import User
from flask import current_app, url_for
from metabrainz.payments.paypal import views


class FakeResponse(object):
    """Fake response object for fake requests."""

    def __init__(self, text):
        self.text = text


class FakeRequests(object):
    def post(self, url, *args, **kwargs):
        """Always confirms verification as valid."""
        if url in ['https://ipnpb.paypal.com/cgi-bin/webscr',
                   'https://ipnpb.sandbox.paypal.com/cgi-bin/webscr']:
            return FakeResponse('VERIFIED')


class DonationsPayPalViewsTestCase(FlaskTestCase):
    def setUp(self):
        super(DonationsPayPalViewsTestCase, self).setUp()
        self.enterContext(patch.object(views, "requests", FakeRequests()))

    @patch("metabrainz.model.payment.send_receipt")
    def test_username_only_ipn_and_renewal(self, send_receipt):
        user = User.add(name="Zoë & +", password=None, unconfirmed_email="zoe@example.org")
        db.session.flush()
        data = {
            "first_name": "Private", "last_name": "Donor", "payer_email": "donor@example.org",
            "custom": user.name, "item_number": f"username-only-{user.id}",
            "receiver_email": current_app.config["PAYPAL_ACCOUNT_IDS"]["USD"],
            "business": "donations@metabrainz.org", "payment_status": "Completed",
            "mc_gross": "11", "mc_fee": "1", "mc_currency": "usd",
            "option_name2": "anonymous", "option_selection2": "yes",
            "option_name1": "contact", "option_selection1": "no",
        }
        with patch.object(views.requests, "post", return_value=FakeResponse("VERIFIED")) as verify:
            for txn in ("initial", "initial", "renewal"):
                body = urlencode(dict(data, txn_id=txn, txn_type="subscr_payment")).encode()
                self.assert200(self.client.post(url_for("payments_paypal.ipn"), data=body,
                                                content_type="application/x-www-form-urlencoded"))
                self.assertEqual(verify.call_args.kwargs["data"], b"cmd=_notify-validate&" + body)
        self.assertEqual(send_receipt.call_count, 2)
        self.assertEqual(send_receipt.call_args.kwargs["name"], "Private Donor")
        self.assertEqual(Payment.query.count(), 2)
        for payment in Payment.query.all():
            self.assertIs(payment.anonymous, True)
            self.assertIs(payment.show_username_only, True)
            self.assertIs(payment.can_contact, False)
            self.assertEqual(payment.editor_id, user.id)
        count, totals = Payment.get_biggest_donations()
        self.assertEqual(count, 1)
        self.assertEqual(totals[0].amount, 20)
        self.assertEqual(Payment.get_nag_days(user.name)[0], 0)

    def test_paypal_ipn_donation(self):
        ipn_data = {
            # This is not a complete list
            'first_name': 'Tester',
            'last_name': 'Testing',
            'custom': 'tester',  # MusicBrainz username
            'payer_email': 'test@example.org',
            'receiver_email': current_app.config['PAYPAL_ACCOUNT_IDS']['USD'],
            'business': 'donations@metabrainz.org',
            'address_street': '1 Главная улица',
            'address_city': 'Сан Хозе',
            'address_state': 'CA',
            'address_country': 'США',
            'address_zip': '95131',
            'mc_currency': 'usd',
            'mc_gross': '42.50',
            'mc_fee': '1',
            'txn_id': 'RANDOM-ID',
            'payment_status': 'Completed',

            # Additional variables:
            'option_name3': 'is_donation',
            'option_selection3': 'yes',
            'option_name1': 'anonymous',
            'option_selection1': 'yes',
            'option_name2': 'contact',
            'option_selection2': 'yes',
        }
        resp = self.client.post(
            url_for('payments_paypal.ipn'),
            headers=[('Content-Type', 'application/x-www-form-urlencoded')],
            data=ipn_data,
        )
        self.assert200(resp)

        # Donation should be in the DB now
        self.assertEqual(len(Payment.query.all()), 1)
        self.assertEqual(Payment.query.all()[0].transaction_id, 'RANDOM-ID')

    def test_paypal_ipn_payment(self):
        user = User.add(
            name='test_user',
            unconfirmed_email='test@example.org',
            password='testing',
        )
        supporter = Supporter.add(
            is_commercial=True,
            contact_name='Test User',
            data_usage_desc='Testing',
            user=user,
        )
        db.session.flush()
        ipn_data = {
            # This is not a complete list
            'first_name': 'Tester',
            'last_name': 'Testing',
            'custom': str(supporter.id),
            'payer_email': 'test@example.org',
            'receiver_email': current_app.config['PAYPAL_ACCOUNT_IDS']['USD'],
            'business': 'donations@metabrainz.org',
            'address_street': '1 Главная улица',
            'address_city': 'Сан Хозе',
            'address_state': 'CA',
            'address_country': 'США',
            'address_zip': '95131',
            'mc_currency': 'usd',
            'mc_gross': '42.50',
            'mc_fee': '1',
            'txn_id': 'RANDOM-ID',
            'payment_status': 'Completed',

            # Additional variables:
            'option_name3': 'is_donation',
            'option_selection3': 'no',
            'option_name4': 'invoice_number',
            'option_selection4': '42',
        }
        resp = self.client.post(
            url_for('payments_paypal.ipn'),
            headers=[('Content-Type', 'application/x-www-form-urlencoded')],
            data=ipn_data,
        )
        self.assert200(resp)

        # Payment should be in the DB now
        payments = Payment.query.all()
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0].transaction_id, 'RANDOM-ID')
        self.assertEqual(payments[0].invoice_number, 42)
        self.assertEqual(payments[0].supporter_id, supporter.id)

    def test_paypal_ipn_payment_with_invalid_custom(self):
        ipn_data = {
            'first_name': 'Tester',
            'last_name': 'Testing',
            'custom': 'not-an-int',
            'payer_email': 'test@example.org',
            'receiver_email': current_app.config['PAYPAL_ACCOUNT_IDS']['USD'],
            'business': 'donations@metabrainz.org',
            'mc_currency': 'usd',
            'mc_gross': '42.50',
            'mc_fee': '1',
            'txn_id': 'RANDOM-ID',
            'payment_status': 'Completed',

            'option_name2': 'is_donation',
            'option_selection2': 'no',
            'option_name3': 'invoice_number',
            'option_selection3': '42',
        }
        resp = self.client.post(
            url_for('payments_paypal.ipn'),
            headers=[('Content-Type', 'application/x-www-form-urlencoded')],
            data=ipn_data,
        )
        self.assert200(resp)

        payments = Payment.query.all()
        self.assertEqual(len(payments), 1)
        self.assertIsNone(payments[0].supporter_id)
        self.assertEqual(payments[0].invoice_number, 42)

    def test_paypal_ipn_old(self):
        ipn_data = {
            # This is not a complete set of values:
            'first_name': 'Tester',
            'last_name': 'Testing',
            'custom': 'tester',  # MusicBrainz username
            'payer_email': 'test@example.org',
            'receiver_email': current_app.config['PAYPAL_ACCOUNT_IDS']['USD'],
            'business': 'donations@metabrainz.org',
            'address_street': '1 Главная улица',
            'address_city': 'Сан Хозе',
            'address_state': 'CA',
            'address_country': 'США',
            'address_zip': '95131',
            'mc_currency': 'usd',
            'mc_gross': '42.50',
            'mc_fee': '1',
            'txn_id': 'RANDOM-ID',
            'payment_status': 'Completed',

            # Additional variables:
            'option_name1': 'anonymous',
            'option_selection1': 'yes',
            'option_name2': 'contact',
            'option_selection2': 'yes',
        }
        resp = self.client.post(
            url_for('payments_paypal.ipn'),
            headers=[('Content-Type', 'application/x-www-form-urlencoded')],
            data=ipn_data,
        )
        self.assert200(resp)

        # Donation should be in the DB now
        self.assertEqual(len(Payment.query.all()), 1)
        self.assertEqual(Payment.query.all()[0].transaction_id, 'RANDOM-ID')

    def test_paypal_ipn_without_address(self):
        ipn_data = {
            # This is not a complete set of values:
            'first_name': 'Tester',
            'last_name': 'Testing',
            'custom': 'tester',  # MusicBrainz username
            'payer_email': 'test@example.org',
            'receiver_email': current_app.config['PAYPAL_ACCOUNT_IDS']['USD'],
            'business': 'donations@metabrainz.org',
            'mc_currency': 'eur',
            'mc_gross': '42.50',
            'mc_fee': '1',
            'txn_id': 'RANDOM-ID',
            'payment_status': 'Completed',

            # Additional variables:
            'option_name1': 'anonymous',
            'option_selection1': 'yes',
            'option_name2': 'contact',
            'option_selection2': 'yes',
        }
        resp = self.client.post(
            url_for('payments_paypal.ipn'),
            headers=[('Content-Type', 'application/x-www-form-urlencoded')],
            data=ipn_data,
        )
        self.assert200(resp)

        # Donation should be in the DB now
        self.assertEqual(len(Payment.query.all()), 1)
        self.assertEqual(Payment.query.all()[0].transaction_id, 'RANDOM-ID')

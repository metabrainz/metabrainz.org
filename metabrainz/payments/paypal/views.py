from flask import Blueprint, request, current_app
from metabrainz.model.payment import Payment
import requests
import logging

payments_paypal_bp = Blueprint('payments_paypal', __name__)

# URLs from https://developer.paypal.com/docs/classic/ipn/integration-guide/IPNImplementation/
PAYPAL_URL_PRIMARY = 'https://ipnpb.paypal.com/cgi-bin/webscr'
PAYPAL_URL_SANDBOX = 'https://ipnpb.sandbox.paypal.com/cgi-bin/webscr'


@payments_paypal_bp.route('/ipn', methods=['POST'])
def ipn():
    """Endpoint that receives Instant Payment Notifications (IPNs) from PayPal.

    Options are identified by name. Username-only donations also carry the
    checked editor ID in item_number, including on subscription payments.

    Specifications are available at https://developer.paypal.com/docs/classic/ipn/integration-guide/IPNImplementation/.
    """
    # Verify the original bytes. Rebuilding from form.items() loses repeated
    # options and can turn characters in a username into extra parameters.
    paypal_url = PAYPAL_URL_PRIMARY if current_app.config['PAYMENT_PRODUCTION'] else PAYPAL_URL_SANDBOX
    verification_response = requests.post(
        paypal_url, data=b'cmd=_notify-validate&' + request.get_data(),
        headers={'Content-Type': 'application/x-www-form-urlencoded'},
    )

    # Some payment options don't return payment_status value.
    if 'payment_status' not in request.form:
        logging.warning('PayPal IPN: payment_status is missing', extra={
            "payment_production": current_app.config['PAYMENT_PRODUCTION'],
            "verification_response": verification_response.text,
        })
        return '', 200

    if verification_response.text == 'VERIFIED':
        Payment.process_paypal_ipn(request.form)
    else:
        logging.warning('Unverified PayPal IPN', extra={
            "payment_production": current_app.config['PAYMENT_PRODUCTION'],
            "verification_url": paypal_url,
            "verification_response": verification_response.text,
        })

    return '', 200

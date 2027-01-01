from flask import Blueprint, request, current_app, redirect, url_for, jsonify, render_template
from flask_login import current_user
from requests.exceptions import RequestException

from metabrainz.model import Payment
from metabrainz.model.payment import StripeChargeNotReadyError
from metabrainz.payments import lookup_editor_id
from metabrainz.payments.forms import DonationForm, PaymentForm
import stripe

payments_stripe_bp = Blueprint('payments_stripe', __name__)


@payments_stripe_bp.route("/", methods=["POST"])
def pay():
    """Payment page for Stripe.

    Stripe API reference for Python can be found at https://stripe.com/docs/api/python.
    """
    is_donation = request.args.get("donation") == "True"
    if is_donation:
        form = DonationForm()
    else:
        form = PaymentForm()

    if not form.validate():
        if is_donation and "csrf_token" not in form.errors and (form.visibility.errors or form.editor.errors):
            # A stale or ambiguous POST must not preselect the first submitted option.
            if form.visibility.errors:
                form.visibility.data = None
            form.anonymous.data = "yes"
            return render_template("payments/donate.html", form=form), 400
        return redirect(url_for("payments.error", is_donation=is_donation))

    is_recurring = form.recurring.data
    currency = form.currency.data
    if currency.lower() == "usd":
        api_key = current_app.config["STRIPE_KEYS"]["USD"]["SECRET"]
    else:
        api_key = current_app.config["STRIPE_KEYS"]["EUR"]["SECRET"]

    charge_metadata = {
        "is_donation": is_donation,
    }
    if is_donation:  # Using DonationForm
        charge_metadata["editor"] = form.editor.data
        charge_metadata["anonymous"] = form.visibility.data != "public"
        if form.visibility.data == "username":
            try:
                editor_id = lookup_editor_id(form.editor.data)
            except (RequestException, ValueError):
                current_app.logger.warning("MusicBrainz editor lookup failed before Stripe checkout")
                return render_template("payments/donate.html", form=form, editor_error="unavailable"), 503
            # A name may have changed owners since the browser's check.
            checked_ids = form.editor_id.raw_data
            if editor_id is None or (checked_ids and checked_ids != [str(editor_id)]):
                return render_template("payments/donate.html", form=form, editor_error="missing"), 400
            charge_metadata["show_username_only"] = True
            charge_metadata["editor_id"] = str(editor_id)
        charge_metadata["can_contact"] = form.can_contact.data
        description = "Donation to the MetaBrainz Foundation"
    else:  # Using PaymentForm
        if current_user.is_authenticated and current_user.supporter:
            charge_metadata["supporter_id"] = current_user.supporter.id
        else:
            current_app.logger.warning("Stripe: org payment POST with no authenticated user")
        if form.invoice_number.data:
            charge_metadata["invoice_number"] = form.invoice_number.data
        # Add invoice number to description only for non-recurring payments
        if is_recurring:
            description = "Payment to the MetaBrainz Foundation"
        elif form.invoice_number.data:
            description = f"Payment to the MetaBrainz Foundation for Invoice {form.invoice_number.data}"
        else:
            description = "Payment to the MetaBrainz Foundation"

    session_config = {
        "billing_address_collection": "required",
        "line_items": [
            {
                "price_data": {
                    "unit_amount": int(form.amount.data * 100),  # amount in cents
                    "currency": currency,
                    "product_data": {
                        "name": "Support the MetaBrainz Foundation",
                        "description": description
                    }
                },
                "quantity": 1
            }
        ],
        "payment_method_types": ["card"],
        "mode": "subscription",
        # stripe wants absolute urls so url_for doesn't suffice
        "success_url": f'{current_app.config["SERVER_BASE_URL"]}/payment/complete?is_donation={is_donation}',
        "cancel_url": f'{current_app.config["SERVER_BASE_URL"]}/payment/cancelled?is_donation={is_donation}',
    }

    if is_recurring:
        session_config["mode"] = "subscription"
        # configure monthly subscription
        session_config["line_items"][0]["price_data"]["recurring"] = {"interval": "month"}
        session_config["subscription_data"] = {"metadata": charge_metadata}
    else:
        session_config["mode"] = "payment"
        # submit_type and payment_intent_data are only allowed in payment mode
        session_config["submit_type"] = "donate" if is_donation else "pay"
        session_config["payment_intent_data"] = {
            "description": description,
            "metadata": charge_metadata
        }

    try:
        session = stripe.checkout.Session.create(**session_config, api_key=api_key)
        return redirect(session.url, code=303)
    except Exception as e:
        current_app.logger.error(e, exc_info=True)
        return redirect(url_for("payments.error", is_donation=is_donation))


@payments_stripe_bp.route("/webhook/<currency>/", methods=["POST"])
def webhook(currency):
    payload = request.data
    sig_header = request.headers.get("Stripe-Signature")

    if currency.lower() == "usd":
        webhook_secret = current_app.config["STRIPE_KEYS"]["USD"]["WEBHOOK_SECRET"]
    elif currency.lower() == "eur":
        webhook_secret = current_app.config["STRIPE_KEYS"]["EUR"]["WEBHOOK_SECRET"]
    else:
        return jsonify({"error": "invalid currency"}), 400

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
    except ValueError:
        current_app.logger.error("Invalid Stripe Payload", exc_info=True)
        return jsonify({"error": "invalid payload"}), 400
    except stripe.error.SignatureVerificationError:
        current_app.logger.error("Stripe signature error, possibly fake event", exc_info=True)
        return jsonify({"error": "invalid signature"}), 400

    # for one time payments, mode is payment, and we use the checkout.session.completed event to log charges
    # other option is mode = subscription i.e. recurring payments, for which payment_intent data is unavailable
    # in this webhook. hence, we use invoice.paid event instead which contains it.
    try:
        if event["type"] == "checkout.session.completed":
            session = event["data"]["object"]
            if session["mode"] == "payment":
                Payment.log_one_time_charge(currency, session)
        elif event["type"] == "invoice.paid":
            Payment.log_subscription_charge(currency, event["data"]["object"])
    except StripeChargeNotReadyError as e:
        # Stripe occasionally delivers the event before the charge has settled. Reject
        # the delivery so that Stripe redelivers it once the missing data is available.
        current_app.logger.warning("Stripe: event %s is not ready to be processed: %s", event["id"], e)
        return jsonify({"error": "charge not ready, please retry"}), 503

    return jsonify({"status": "ok"})

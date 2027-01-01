import re
from unittest.mock import patch

from brainzutils import cache
from flask import url_for
from flask_login import logout_user
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from metabrainz.model import db
from metabrainz.model.moderation_log import ModerationLog
from metabrainz.model.oauth.client import OAuth2Client, OAuth2ClientPrivilege
from metabrainz.model.old_username import OldUsername
from metabrainz.model.payment import Payment
from metabrainz.model.supporter import STATE_ACTIVE, STATE_CANCELLED, STATE_CLOSED, STATE_PENDING, STATE_PRE_REVENUE, Supporter
from metabrainz.model.token import Token
from metabrainz.model.token_log import TokenLog
from metabrainz.model.user import User
from metabrainz.model.webhook import EVENT_USER_UPDATED
from metabrainz.testing import FlaskTestCase


class AdminViewsTestCase(FlaskTestCase):
    def _login_admin(self):
        self.app.config['ADMINS'] = ['admin_user']
        self.temporary_login(self.admin_user)

    def test_index_unauthenticated(self):
        logout_user()
        self.assertStatus(self.client.get(url_for('main_admin.index')), 302)

    def setUp(self):
        super().setUp()
        self.app.config["ADMINS"] = ["admin_user"]

        self.admin_user = User.add(
            name="admin_user",
            unconfirmed_email="admin@metabrainz.org",
            password="adminpassword123"
        )
        db.session.commit()
        self.temporary_login(self.admin_user)

    def test_index_as_admin(self):
        self._login_admin()
        self.assert200(self.client.get(url_for('main_admin.index')))

    def _donation_edit_data(self, payment, response=None):
        url = url_for("payment_model.edit_view", id=payment.id)
        if response is None:
            response = self.client.get(url)
        self.assert200(response)
        form = self.get_context_variable("form")
        contact = "yes" if form.can_contact.object_data else "no"
        self.assertIn(f'name="original_can_contact" value="{contact}"', response.text)
        data = dict(csrf_token=form.csrf_token.current_token, first_name=payment.first_name,
                    last_name=payment.last_name, email=payment.email, amount=str(payment.amount),
                    payment_date=form.payment_date._value(), is_donation="y", editor_name=form.editor_name.data,
                    original_visibility=form.visibility.object_data, original_editor=form.editor_name.object_data or "",
                    original_can_contact=contact, visibility=form.visibility.data, memo="Edited memo")
        if form.can_contact.data:
            data["can_contact"] = "y"
        return url, data

    def _edit_donation(self, payment, **edits):
        url, data = self._donation_edit_data(payment)
        self.assertStatus(self.client.post(url, data={**data, **edits}), 302)
        db.session.refresh(payment)

    def test_payment_edit_rejects_ambiguous_visibility(self):
        payment = Payment(first_name="Private", last_name="Donor", email="test@example.org", amount=12,
                          is_donation=True, anonymous=True, show_username_only=True,
                          editor_id=self.admin_user.id, editor_name=self.admin_user.name)
        db.session.add(payment)
        db.session.commit()
        for choices in (["public", "anonymous"], ["anonymous", "public"], ["public", "public"], ["invalid"], []):
            with self.subTest(choices=choices):
                url, data = self._donation_edit_data(payment)
                data["visibility"] = choices
                response = self.client.post(url, data=data)
                self.assert200(response)
                field = self.get_context_variable("form").visibility
                self.assertTrue(field.errors)
                self.assertEqual(field.data, "username")
                db.session.refresh(payment)
                self.assertEqual(payment.visibility, "username")
                self.assertIsNone(payment.memo)
                for order in ("date", "amount"):
                    donors = self.client.get(url_for("payments.donors", order=order))
                    self.assertNotIn(b"Private Donor", donors.data)

    def _check_stale_memo_edit(self, visibility, can_contact):
        payment = Payment(first_name="Private", last_name="Donor", email="test@example.org", amount=12,
                          is_donation=True, anonymous=False, can_contact=True,
                          editor_name=self.admin_user.name, editor_id=self.admin_user.id)
        db.session.add(payment)
        db.session.commit()
        url, stale = self._donation_edit_data(payment)
        self._edit_donation(payment, visibility=visibility, can_contact="y" if can_contact else None, memo="First tab")

        response = self.client.post(url, data=stale)
        url, reviewed = self._donation_edit_data(payment, response)
        form = self.get_context_variable("form")
        self.assertTrue(form.visibility.errors)
        self.assertEqual(form.visibility.data, visibility)
        self.assertIs(form.can_contact.data, can_contact)
        self.assertIn(f'name="original_visibility" value="{visibility}"', response.text)
        db.session.refresh(payment)
        self.assertEqual((payment.visibility, payment.memo), (visibility, "First tab"))
        self.assertIs(payment.can_contact, can_contact)

        # Resubmit the preferences shown after the conflict with the pending memo.
        self.assertStatus(self.client.post(url, data=reviewed), 302)
        db.session.refresh(payment)
        self.assertEqual((payment.visibility, payment.memo), (visibility, "Edited memo"))
        self.assertIs(payment.can_contact, can_contact)

    def test_stale_memo_edit_cannot_reverse_a_privacy_change(self):
        self._check_stale_memo_edit("username", can_contact=True)
        logout_user()
        for order in ("date", "amount"):
            donors = self.client.get(url_for("payments.donors", order=order))
            self.assertIn(b"/user/admin_user", donors.data)
            self.assertNotIn(b"Private Donor", donors.data)

    def test_stale_memo_edit_cannot_restore_contact_consent(self):
        for visibility in ("public", "username"):
            with self.subTest(visibility=visibility):
                self._check_stale_memo_edit(visibility, can_contact=False)

    def test_stale_editor_cannot_replace_new_credit(self):
        payment = Payment(first_name="Private", last_name="Donor", email="test@example.org", amount=12,
                          is_donation=True, anonymous=True, show_username_only=True,
                          editor_name=self.admin_user.name, editor_id=self.admin_user.id)
        other = User.add(name="river", password=None, unconfirmed_email="river@example.org")
        db.session.add(payment)
        db.session.commit()
        url, stale = self._donation_edit_data(payment)
        self._edit_donation(payment, editor_name=other.name)
        self.assert200(self.client.post(url, data=stale))
        form = self.get_context_variable("form")
        self.assertTrue(form.visibility.errors)
        self.assertEqual(form.editor_name.data, other.name)
        db.session.refresh(payment)
        self.assertEqual(payment.editor_id, other.id)

    def test_payment_edit_rejects_old_anonymous_checkbox(self):
        payment = Payment(first_name="Public", last_name="Donor", email="test@example.org", amount=12,
                          is_donation=True, anonymous=False)
        db.session.add(payment)
        db.session.commit()
        url, data = self._donation_edit_data(payment)
        del data["visibility"]
        data["anonymous"] = "y"
        response = self.client.post(url, data=data)
        self.assert200(response)
        self.assertTrue(self.get_context_variable("form").visibility.errors)
        db.session.refresh(payment)
        self.assertIsNone(payment.memo)

    def test_payment_edit_preserves_donor_visibility(self):
        # Stripe stores the complete billing name in first_name.
        payment = Payment(first_name="Private Donor", last_name="", email="test@example.org", amount=12,
                          is_donation=True, anonymous=True, show_username_only=True, payment_method="stripe",
                          editor_id=self.admin_user.id, editor_name=self.admin_user.name)
        db.session.add(payment)
        db.session.commit()
        details = self.client.get(url_for("payment_model.details_view", id=payment.id))
        self.assertIn(b"Username only", details.data)
        self._edit_donation(payment)
        self.assertEqual(payment.memo, "Edited memo")
        self.assertEqual((payment.first_name, payment.last_name), ("Private Donor", ""))
        self.assertIs(payment.anonymous, True)
        self.assertIs(payment.show_username_only, True)
        self.assertEqual(payment.editor_id, self.admin_user.id)

        other = User.add(name="river", password=None, unconfirmed_email="river@example.org")
        db.session.commit()
        self._edit_donation(payment, editor_name=" river ")
        self.assertEqual(payment.editor_id, other.id)
        self.assertEqual(payment.editor_name, "river")
        self._edit_donation(payment, visibility="anonymous")
        self.assertIs(payment.anonymous, True)
        self.assertIs(payment.show_username_only, False)
        self._edit_donation(payment, visibility="username")
        self.assertIs(payment.anonymous, True)
        self.assertIs(payment.show_username_only, True)
        self._edit_donation(payment, visibility="public")
        self.assertIs(payment.anonymous, False)
        self.assertIs(payment.show_username_only, False)

        paypal = Payment(first_name="Other", last_name="Donor", email="test@example.org",
                         is_donation=True, amount=12, payment_method="paypal")
        db.session.add(paypal)
        db.session.commit()
        self.assert200(self.client.get(url_for("payment_model.edit_view", id=paypal.id)))
        self.assertTrue(self.get_context_variable("form").last_name.flags.required)

    def test_anonymizing_a_donation_keeps_reminder_credit_after_a_rename(self):
        donor = self.create_user()
        old_name = donor.name
        payment = Payment(first_name="Private", last_name="Donor", email="test@example.org", amount=12,
                          is_donation=True, anonymous=True, show_username_only=True,
                          editor_id=donor.id, editor_name=old_name)
        db.session.add(payment)
        db.session.commit()

        self.assertStatus(self._edit_username(donor, "brook"), 302)
        self.assertEqual(Payment.get_nag_days("brook")[0], 0)
        self._edit_donation(payment, visibility="anonymous")
        self.assertEqual(payment.visibility, "anonymous")
        self.assertEqual(payment.editor_id, donor.id)
        self.assertEqual(Payment.get_nag_days("brook")[0], 0)
        self.assertEqual(Payment.get_nag_days(old_name)[0], -1)

    def test_payment_edit_preserves_legacy_null_visibility(self):
        payment = Payment(first_name="Earlier", last_name="Donor", email="test@example.org", amount=10,
                          is_donation=True, anonymous=None, editor_name="")
        db.session.add(payment)
        db.session.commit()
        self._edit_donation(payment)
        self.assertEqual(payment.memo, "Edited memo")
        self.assertIsNone(payment.anonymous)
        self.assertIs(payment.show_username_only, False)

    def test_supportersview_index_unauthenticated(self):
        logout_user()
        self.assertStatus(self.client.get(url_for('supportersview.index')), 302)

    def tearDown(self):
        db.session.rollback()
        db.session.execute(delete(ModerationLog))
        # token_log references token, so it has to go first
        db.session.execute(delete(TokenLog))
        db.session.execute(delete(Token))
        db.session.execute(delete(Supporter))
        db.session.execute(delete(User))
        db.session.execute(delete(OldUsername))
        db.session.execute(delete(OAuth2Client))
        db.session.commit()
        cache._r.flushall()
        super().tearDown()

    def test_supportersview_index_as_admin(self):
        self._login_admin()
        self.assert200(self.client.get(url_for('supportersview.index')))

    def test_tokensview_index_unauthenticated(self):
        logout_user()
        self.assertStatus(self.client.get(url_for('tokensview.index')), 302)
    def _test_page_access(self, status_code):
        self.assertStatus(self.client.get(url_for("supporter_admin.index")), status_code)
        self.assertStatus(self.client.get(url_for("user_admin.index")), status_code)
        self.assertStatus(self.client.get(url_for("supportersview.index")), status_code)
        self.assertStatus(self.client.get(url_for("tokensview.index")), status_code)
        self.assertStatus(self.client.get(url_for("statsview.overview")), status_code)
        self.assertStatus(self.client.get(url_for("statsview.top_ips")), status_code)
        self.assertStatus(self.client.get(url_for("statsview.supporters")), status_code)

    def test_tokensview_index_as_admin(self):
        self._login_admin()
        self.assert200(self.client.get(url_for('tokensview.index')))

    def test_statsview_index_unauthenticated(self):
        logout_user()
        self.assertStatus(self.client.get(url_for('statsview.overview')), 302)
    def test_admin_access(self):
        self._test_page_access(200)

    def test_statsview_index_as_admin(self):
        self._login_admin()
        self.assert200(self.client.get(url_for('statsview.overview')))

    def test_statsview_top_ips_unauthenticated(self):
        logout_user()
        self.assertStatus(self.client.get(url_for('statsview.top_ips')), 302)
        self._test_page_access(302)

    def test_statsview_top_ips_as_admin(self):
        self._login_admin()
        self.assert200(self.client.get(url_for('statsview.top_ips')))

    def test_statsview_supporters_unauthenticated(self):
        logout_user()
        self.assertStatus(self.client.get(url_for('statsview.supporters')), 302)
        non_admin_user = self.create_user()
        self.temporary_login(non_admin_user)
        self._test_page_access(302)

    def test_statsview_supporters_as_admin(self):
        self._login_admin()
        self.assert200(self.client.get(url_for('statsview.supporters')))

    def test_commercialsupportersview_index_unauthenticated(self):
        logout_user()
        self.assertStatus(self.client.get(url_for('commercialsupportersview.index')), 302)

    def test_commercialsupportersview_index_as_admin(self):
        self._login_admin()
        self.assert200(self.client.get(url_for('commercialsupportersview.index')))

    def create_user(self):
        user = User.add(
            name="regular_user",
            unconfirmed_email="regular@example.com",
            password="password123"
        )
        db.session.commit()
        return user

    def create_supporter(self):
        user = self.create_user()
        supporter = Supporter.add(
            is_commercial=False,
            contact_name="Test Supporter",
            data_usage_desc="Test usage",
            org_desc="Test org",
            user=user
        )
        db.session.commit()
        return supporter

    def test_stats_pages_render_token_log_row_without_supporter(self):
        """ TokenLog.supporter_id is nullable, so the stats pages must not
        dereference the relationship without a guard.

        An admin who has no supporter row of their own generating a token for
        somebody else is exactly how a NULL lands there; the FK is also
        ON DELETE SET NULL, so deleting a supporter produces the same shape. """
        self._login_admin()
        supporter = self.create_supporter()
        Token.generate_token(supporter.id)

        record = TokenLog.query.one()
        self.assertIsNone(record.supporter_id)

        for endpoint in ("statsview.token_log", "statsview.overview"):
            with self.subTest(endpoint=endpoint):
                response = self.client.get(url_for(endpoint))
                self.assert200(response)
                self.assertIn("Deleted Supporter", response.get_data(as_text=True))

    def _create_search_supporter(self, username, email, org_name):
        user = User.add(
            name=username,
            unconfirmed_email=email,
            password="password123",
        )
        supporter = Supporter.add(
            is_commercial=False,
            contact_name=f"{org_name} contact",
            data_usage_desc="Test usage",
            org_name=org_name,
            user=user,
        )
        db.session.commit()
        return supporter

    def test_supporter_search_includes_exact_username_org_and_pending_email(self):
        exact = self._create_search_supporter(
            "exact-supporter",
            "pending@example.com",
            "Exact Organization",
        )
        partial = self._create_search_supporter(
            "exact-supporter-extra",
            "other@example.com",
            "Exact Organization Europe",
        )

        self.client.get(
            url_for("supportersview.index"),
            query_string={"search": "  exact organization  "},
        )
        supporters = self.get_context_variable("supporters")
        self.assertEqual([supporter.id for supporter in supporters], [exact.id, partial.id])

        self.client.get(
            url_for("supportersview.index"),
            query_string={"search": "EXACT-SUPPORTER"},
        )
        supporters = self.get_context_variable("supporters")
        self.assertEqual([supporter.id for supporter in supporters], [exact.id, partial.id])

        self.client.get(
            url_for("supportersview.index"),
            query_string={"search": "pending@example.com"},
        )
        supporters = self.get_context_variable("supporters")
        self.assertEqual([supporter.id for supporter in supporters], [exact.id])

    def test_user_search_includes_pending_email_and_ranks_exact_username_first(self):
        exact = User.add(
            name="exact-user",
            unconfirmed_email="pending-user@example.com",
            password="password123",
        )
        partial = User.add(
            name="exact-user-extra",
            unconfirmed_email="other-user@example.com",
            password="password123",
        )
        db.session.commit()

        self.client.get(
            url_for("users-admin.index_view"),
            query_string={"search": "EXACT-USER"},
        )
        users = self.get_context_variable("data")
        self.assertEqual([user.id for user in users], [exact.id, partial.id])

        self.client.get(
            url_for("users-admin.index_view"),
            query_string={"search": "pending-user@example.com"},
        )
        users = self.get_context_variable("data")
        self.assertEqual([user.id for user in users], [exact.id])

    def test_supporter_edit_shows_unconfirmed_email_with_verification_status(self):
        supporter = self.create_supporter()

        response = self.client.get(url_for("supportersview.edit", supporter_id=supporter.id))

        self.assert200(response)
        body = response.get_data(as_text=True)
        self.assertIn("regular@example.com", body)
        self.assertIn("Unverified", body)

    def test_supporter_edit_shows_confirmed_email_with_verification_status(self):
        supporter = self.create_supporter()
        supporter.user.email = "confirmed@example.com"
        supporter.user.unconfirmed_email = "pending@example.com"
        db.session.commit()

        response = self.client.get(url_for("supportersview.edit", supporter_id=supporter.id))

        self.assert200(response)
        body = response.get_data(as_text=True)
        self.assertIn("confirmed@example.com", body)
        self.assertIn("Verified", body)
        self.assertNotIn("Unverified", body)

    def test_supporter_edit_cannot_change_email(self):
        """ The address is changed from the supporter page, not from this form.

        Posting one anyway must be ignored rather than quietly applied, since
        the form carries no answer to whether it should count as confirmed. """
        supporter = self.create_supporter()
        response = self.client.get(url_for("supportersview.edit", supporter_id=supporter.id))
        self.assert200(response)
        form = self.get_context_variable("form")
        self.assertFalse(hasattr(form, "email"))

        response = self.client.post(
            url_for("supportersview.edit", supporter_id=supporter.id),
            data={
                "username": supporter.user.name,
                "email": "updated@example.com",
                "contact_name": supporter.contact_name,
                "state": supporter.state,
                "tier": "None",
                "amount_pledged": "0",
                "csrf_token": form.csrf_token.current_token,
            },
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        db.session.refresh(supporter.user)
        self.assertIsNone(supporter.user.email)
        self.assertEqual(supporter.user.unconfirmed_email, "regular@example.com")

    def test_supporter_pages_return_404_for_missing_supporter(self):
        for endpoint in ("supportersview.details", "supportersview.edit"):
            with self.subTest(endpoint=endpoint):
                response = self.client.get(url_for(endpoint, supporter_id=999999))
                self.assert404(response)

    def _change_supporter_type(self, supporter, target_type):
        response = self.client.get(url_for("supportersview.details", supporter_id=supporter.id))
        self.assert200(response)
        form = self.get_context_variable("change_supporter_type_form")
        return self.client.post(
            url_for("supportersview.change_type", supporter_id=supporter.id),
            data={
                "target_type": target_type,
                "csrf_token": form.csrf_token.current_token,
            },
            follow_redirects=False,
        )

    def test_admin_can_convert_supporter_between_commercial_types(self):
        supporter = self.create_supporter()
        original_state = supporter.state

        response = self.client.get(url_for("supportersview.details", supporter_id=supporter.id))
        self.assert200(response)
        self.assertIn("Convert to commercial", response.get_data(as_text=True))

        response = self._change_supporter_type(supporter, "commercial")

        self.assertEqual(response.status_code, 302)
        db.session.refresh(supporter)
        self.assertTrue(supporter.is_commercial)
        self.assertEqual(supporter.state, original_state)
        self.assertMessageFlashed(
            f"{supporter.user.name} has been converted to a commercial supporter.",
            "success",
        )

        response = self.client.get(url_for("supportersview.details", supporter_id=supporter.id))
        self.assert200(response)
        self.assertIn("Convert to non-commercial", response.get_data(as_text=True))

        response = self._change_supporter_type(supporter, "non-commercial")

        self.assertEqual(response.status_code, 302)
        db.session.refresh(supporter)
        self.assertFalse(supporter.is_commercial)
        self.assertEqual(supporter.state, original_state)
        self.assertMessageFlashed(
            f"{supporter.user.name} has been converted to a non-commercial supporter.",
            "success",
        )

    def test_old_username_page_can_be_searched(self):
        matching = OldUsername(username="Former Exact User")
        db.session.add_all([
            matching,
            OldUsername(username="Unrelated User"),
        ])
        db.session.commit()

        self.client.get(
            url_for("old-username-admin.index_view"),
            query_string={"search": "former exact"},
        )
        old_usernames = self.get_context_variable("data")
        self.assertEqual([old_username.id for old_username in old_usernames], [matching.id])

    def _edit_username(self, user, new_username, reason=None):
        response = self.client.get(url_for("users-admin.details_view", id=user.id))
        self.assertEqual(response.status_code, 200)
        form = self.get_context_variable("edit_username_form")
        data = {
            "username": new_username,
            "csrf_token": form.csrf_token.current_token,
        }
        if reason is not None:
            data["reason"] = reason
        return self.client.post(
            url_for("users-admin.edit_username", user_id=user.id),
            data=data,
            follow_redirects=False,
        )

    def _edit_supporter_username(self, supporter, new_username):
        supporter.user.email = supporter.user.unconfirmed_email
        supporter.user.unconfirmed_email = None
        db.session.commit()

        response = self.client.get(url_for("supportersview.edit", supporter_id=supporter.id))
        self.assertEqual(response.status_code, 200)
        form = self.get_context_variable("form")
        return self.client.post(
            url_for("supportersview.edit", supporter_id=supporter.id),
            data={
                "username": new_username,
                "contact_name": supporter.contact_name,
                "state": supporter.state,
                "tier": "None",
                "amount_pledged": "0",
                "csrf_token": form.csrf_token.current_token,
            },
            follow_redirects=False,
        )

    def test_admin_edit_username_rejects_different_case_of_existing_username(self):
        user = self.create_user()

        response = self._edit_username(user, "ADMIN_USER")

        self.assertEqual(response.status_code, 302)
        db.session.refresh(user)
        self.assertEqual(user.name, "regular_user")
        self.assertMessageFlashed("Username is already in use.", "error")

    def test_admin_edit_username_rejects_different_case_of_old_username(self):
        user = self.create_user()
        db.session.add(OldUsername(username="FormerUser"))
        db.session.commit()

        response = self._edit_username(user, "formeruser")

        self.assertEqual(response.status_code, 302)
        db.session.refresh(user)
        self.assertEqual(user.name, "regular_user")
        self.assertMessageFlashed("Username cannot be used.", "error")

    def test_admin_edit_username_treats_case_only_change_as_same_username(self):
        user = self.create_user()

        response = self._edit_username(user, "REGULAR_USER")

        self.assertEqual(response.status_code, 302)
        db.session.refresh(user)
        self.assertEqual(user.name, "regular_user")
        self.assertMessageFlashed("Username is already set to this value.", "error")

    def test_admin_edit_username_treats_exact_change_as_same_username(self):
        user = self.create_user()

        response = self._edit_username(user, "regular_user")

        self.assertEqual(response.status_code, 302)
        db.session.refresh(user)
        self.assertEqual(user.name, "regular_user")
        self.assertMessageFlashed("Username is already set to this value.", "error")
        self.assertIsNone(OldUsername.get("regular_user"))

    def test_admin_edit_username_logs_optional_reason(self):
        user = self.create_user()

        response = self._edit_username(
            user,
            " RenamedUser \t",
            reason="  Requested by the account owner.  ",
        )

        self.assertEqual(response.status_code, 302)
        db.session.refresh(user)
        self.assertEqual(user.name, "RenamedUser")
        log = ModerationLog.query.filter_by(
            user_id=user.id,
            action="edit_username",
        ).one()
        self.assertEqual(
            log.reason,
            "Username changed from 'regular_user' to 'RenamedUser'. "
            "Requested by the account owner.",
        )

    def test_admin_edit_username_keeps_existing_message_without_reason(self):
        user = self.create_user()

        response = self._edit_username(user, "RenamedUser")

        self.assertEqual(response.status_code, 302)
        log = ModerationLog.query.filter_by(
            user_id=user.id,
            action="edit_username",
        ).one()
        self.assertEqual(
            log.reason,
            "Username changed from 'regular_user' to 'RenamedUser'.",
        )

    def test_admin_supporter_edit_rejects_different_case_of_existing_username(self):
        supporter = self.create_supporter()

        response = self._edit_supporter_username(supporter, "ADMIN_USER")

        self.assertEqual(response.status_code, 200)
        form = self.get_context_variable("form")
        self.assertIn("Username is already in use.", form.username.errors)
        db.session.refresh(supporter.user)
        self.assertEqual(supporter.user.name, "regular_user")

    def test_admin_supporter_edit_rejects_different_case_of_old_username(self):
        supporter = self.create_supporter()
        db.session.add(OldUsername(username="FormerUser"))
        db.session.commit()

        response = self._edit_supporter_username(supporter, "formeruser")

        self.assertEqual(response.status_code, 200)
        form = self.get_context_variable("form")
        self.assertIn("Username cannot be used.", form.username.errors)
        db.session.refresh(supporter.user)
        self.assertEqual(supporter.user.name, "regular_user")

    def test_admin_supporter_edit_reserves_previous_username(self):
        supporter = self.create_supporter()

        response = self._edit_supporter_username(supporter, " RenamedUser \t")

        self.assertEqual(response.status_code, 302)
        db.session.refresh(supporter.user)
        self.assertEqual(supporter.user.name, "RenamedUser")
        self.assertIsNotNone(OldUsername.get("REGULAR_USER"))

    def test_admin_supporter_edit_handles_concurrent_username_conflict(self):
        supporter = self.create_supporter()

        with patch.object(Supporter, "update", side_effect=IntegrityError(None, None, None)):
            response = self._edit_supporter_username(supporter, "AvailableUser")

        self.assertEqual(response.status_code, 200)
        form = self.get_context_variable("form")
        self.assertIn("Username is already in use.", form.username.errors)
        db.session.refresh(supporter.user)
        self.assertEqual(supporter.user.name, "regular_user")
        self.assertIsNone(OldUsername.get("regular_user"))

    def test_admin_delete_user(self):
        """Test that admin can delete a regular (non-supporter) user."""
        regular_user = self.create_user()
        user_id = regular_user.id

        response = self.client.get(url_for("users-admin.details_view", id=user_id))
        self.assertEqual(response.status_code, 200)

        delete_form = self.get_context_variable("delete_user_form")

        response = self.client.post(
            url_for("users-admin.delete_user", user_id=user_id),
            data={
                "reason": "Test deletion of regular user",
                "confirm": "y",
                "csrf_token": delete_form.csrf_token.current_token,
            },
            follow_redirects=False
        )
        self.assertEqual(response.status_code, 302)

        db.session.expire_all()
        user = User.get(id=user_id)
        self.assertTrue(user.deleted)
        self.assertEqual(user.name, f"deleted-{user_id}")
        self.assertMessageFlashed("User has been deleted.", "success")

    def test_admin_delete_supporter(self):
        """Test that admin cannot delete a user who is a supporter through user portal and
         then test that supporter can be deleted from the supporter portal."""
        supporter = self.create_supporter()
        user_id = supporter.user.id
        supporter_id = supporter.id

        original_username = supporter.user.name

        response = self.client.get(url_for("users-admin.details_view", id=user_id))
        self.assertEqual(response.status_code, 200)

        delete_form = self.get_context_variable("delete_user_form")

        response = self.client.post(
            url_for("users-admin.delete_user", user_id=user_id),
            data={
                "reason": "Test deletion attempt",
                "confirm": "y",
                "csrf_token": delete_form.csrf_token.current_token,
            },
            follow_redirects=False
        )
        self.assertEqual(response.status_code, 302)

        db.session.expire_all()
        user = User.get(id=user_id)
        self.assertFalse(user.deleted)
        self.assertEqual(user.name, "regular_user")

        self.assertTrue(len(self.flashed_messages) > 0)
        message, category = self.flashed_messages[-1]
        self.assertEqual(category, "error")
        self.assertIn("supporter", message.lower())
        self.assertIn(str(supporter_id), message)

        response = self.client.get(url_for("supportersview.delete", supporter_id=supporter_id))
        self.assertEqual(response.status_code, 200)

        form = self.get_context_variable("form")

        response = self.client.post(
            url_for("supportersview.delete", supporter_id=supporter_id),
            data={
                "reason": "Test deletion via supporter portal",
                "confirm": "y",
                "csrf_token": form.csrf_token.current_token,
            },
            follow_redirects=False
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("supportersview", response.location)

        db.session.expire_all()
        supporter = Supporter.get(id=supporter_id)
        self.assertIsNone(supporter)

        user = User.get(id=user_id)
        self.assertTrue(user.deleted)
        self.assertEqual(user.name, f"deleted-{user_id}")

        old_username = OldUsername.query.filter_by(username=original_username).first()
        self.assertIsNotNone(old_username)

        self.assertMessageFlashed("Supporter has been deleted.", "success")

    def test_admin_supporter_delete_missing_confirmation(self):
        """Test that deletion fails without confirmation checkbox."""
        supporter = self.create_supporter()

        response = self.client.get(url_for("supportersview.delete", supporter_id=supporter.id))
        form = self.get_context_variable("form")

        response = self.client.post(
            url_for("supportersview.delete", supporter_id=supporter.id),
            data={
                "reason": "Test deletion",
                "csrf_token": form.csrf_token.current_token,
            },
            follow_redirects=False
        )
        self.assertEqual(response.status_code, 200)
        db.session.expire_all()
        supporter = Supporter.get(id=supporter.id)
        self.assertIsNotNone(supporter)

    def test_admin_supporter_delete_missing_reason(self):
        """Test that deletion fails without a reason."""
        supporter = self.create_supporter()

        response = self.client.get(url_for("supportersview.delete", supporter_id=supporter.id))
        form = self.get_context_variable("form")

        response = self.client.post(
            url_for("supportersview.delete", supporter_id=supporter.id),
            data={
                "confirm": "y",
                "csrf_token": form.csrf_token.current_token,
            },
            follow_redirects=False
        )
        self.assertEqual(response.status_code, 200)

        db.session.expire_all()
        supporter = Supporter.get(id=supporter.id)
        self.assertIsNotNone(supporter)

    def test_admin_supporter_delete_requires_auth(self):
        """Test that supporter deletion requires admin authentication."""
        self.client.get("/logout")

        supporter = self.create_supporter()

        response = self.client.get(url_for("supportersview.delete", supporter_id=supporter.id))
        self.assertEqual(response.status_code, 302)
        response = self.client.post(
            url_for("supportersview.delete", supporter_id=supporter.id),
            data={
                "reason": "Unauthorized attempt",
                "confirm": "y",
            }
        )
        self.assertEqual(response.status_code, 302)

        db.session.expire_all()
        supporter = Supporter.get(id=supporter.id)
        self.assertIsNotNone(supporter)

        non_admin_user = User.add(
            name="non_admin_user",
            unconfirmed_email="nonadmin@example.com",
            password="password123"
        )
        db.session.commit()
        self.temporary_login(non_admin_user)

        response = self.client.get(url_for("supportersview.delete", supporter_id=supporter.id))
        self.assertEqual(response.status_code, 302)

        db.session.expire_all()
        supporter = Supporter.get(id=supporter.id)
        self.assertIsNotNone(supporter)

    def _test_verify_email_helper(self, user_id):
        response = self.client.get(url_for("users-admin.details_view", id=user_id))
        self.assertEqual(response.status_code, 200)

        verify_email_form = self.get_context_variable("verify_email_form")

        response = self.client.post(
            url_for("users-admin.verify_user_email", user_id=user_id),
            data={"csrf_token": verify_email_form.csrf_token.current_token},
            follow_redirects=False
        )
        self.assertEqual(response.status_code, 302)

    def test_admin_verify_email(self):
        """ Test manual verification of user emails by admin. """
        user = self.create_user()
        user_id = user.id

        self.assertIsNone(user.email)
        self.assertEqual(user.unconfirmed_email, "regular@example.com")

        self._test_verify_email_helper(user_id)

        user = User.get(id=user_id)
        self.assertEqual(user.email, "regular@example.com")
        self.assertIsNone(user.unconfirmed_email)
        self.assertIsNotNone(user.email_confirmed_at)
        self.assertMessageFlashed(f"Email for {user.name} has been manually verified.", "success")

        # test verifying a new email works
        first_confirmed_at = user.email_confirmed_at
        user.unconfirmed_email = "new@example.com"
        db.session.commit()

        self._test_verify_email_helper(user_id)

        user = User.get(id=user_id)
        self.assertEqual(user.email, "new@example.com")
        self.assertIsNone(user.unconfirmed_email)
        self.assertGreater(user.email_confirmed_at, first_confirmed_at)
        self.assertMessageFlashed(f"Email for {user.name} has been manually verified.", "success")

        # test error if email is already verified
        self._test_verify_email_helper(user_id)

        user = User.get(id=user_id)
        self.assertEqual(user.email, "new@example.com")
        self.assertIsNone(user.unconfirmed_email)
        self.assertMessageFlashed("User's email is already verified", "error")

    def _change_email_from_user_page(self, user_id, email, confirmed=False, reason=None):
        self.assert200(self.client.get(url_for("users-admin.details_view", id=user_id)))
        form = self.get_context_variable("change_email_form")
        data = {"email": email, "csrf_token": form.csrf_token.current_token}
        if confirmed:
            data["confirmed"] = "y"
        if reason is not None:
            data["reason"] = reason
        return self.client.post(
            url_for("users-admin.change_email", user_id=user_id),
            data=data,
            follow_redirects=False,
        )

    def _change_email_from_supporter_page(self, supporter_id, email, confirmed=False):
        self.assert200(self.client.get(url_for("supportersview.details", supporter_id=supporter_id)))
        form = self.get_context_variable("change_email_form")
        data = {"email": email, "csrf_token": form.csrf_token.current_token}
        if confirmed:
            data["confirmed"] = "y"
        return self.client.post(
            url_for("supportersview.change_email", supporter_id=supporter_id),
            data=data,
            follow_redirects=False,
        )

    @patch("metabrainz.model.user.Webhook.create_delivery_for_event")
    def test_admin_change_email_confirmed(self, create_delivery):
        user = self.create_user()
        user.email = "old@example.com"
        user.unconfirmed_email = "stale@example.com"
        db.session.commit()
        user_id = user.id

        response = self._change_email_from_user_page(
            user_id,
            " NEW@EXAMPLE.COM \t",
            confirmed=True,
            reason="Owner asked over the phone.",
        )
        self.assertEqual(response.status_code, 302)

        user = User.get(id=user_id)
        self.assertEqual(user.email, "new@example.com")
        # the superseded pending address must go, or its verification link could
        # later overwrite the address that was just confirmed
        self.assertIsNone(user.unconfirmed_email)
        self.assertIsNotNone(user.email_confirmed_at)

        event, payload = create_delivery.call_args.args
        self.assertEqual(event, EVENT_USER_UPDATED)
        self.assertEqual(payload["old"], {"email": "old@example.com"})
        self.assertEqual(payload["new"], {"email": "new@example.com"})

        log = ModerationLog.query.filter_by(user_id=user_id, action="change_email").one()
        self.assertIn("new@example.com", log.reason)
        self.assertIn("confirmed", log.reason)
        self.assertIn("Owner asked over the phone.", log.reason)

    @patch("metabrainz.model.user.Webhook.create_delivery_for_event")
    def test_admin_change_email_unconfirmed_sends_verification(self, create_delivery):
        user = self.create_user()
        user.email = "old@example.com"
        db.session.commit()
        user_id = user.id

        response = self._change_email_from_user_page(user_id, "new@example.com")
        self.assertEqual(response.status_code, 302)

        user = User.get(id=user_id)
        # the confirmed address keeps working until the user follows the link
        self.assertEqual(user.email, "old@example.com")
        self.assertEqual(user.unconfirmed_email, "new@example.com")

        # nothing downstream has changed yet, so nothing is announced
        create_delivery.assert_not_called()

        # rendering the verification email is what puts this in the context
        self.assertIsNotNone(self.get_context_variable("verification_link"))
        # the admin variant, which says who made the change instead of naming an
        # IP address that would be the admin's rather than the user's
        self.assertTemplateUsed("email/user-email-address-verification-admin.txt")

        log = ModerationLog.query.filter_by(user_id=user_id, action="change_email").one()
        self.assertIn("pending verification", log.reason)

    def test_admin_change_email_warns_when_address_already_in_use(self):
        """ Two accounts may share an address; the admin is told, not stopped. """
        user = self.create_user()
        user_id = user.id

        response = self._change_email_from_user_page(user_id, "admin@metabrainz.org")

        self.assertEqual(response.status_code, 302)
        user = User.get(id=user_id)
        self.assertEqual(user.unconfirmed_email, "admin@metabrainz.org")
        self.assertMessageFlashed("admin@metabrainz.org is also used by admin_user.", "warning")

    def test_admin_email_in_use_lookup_reports_other_accounts(self):
        user = self.create_user()

        response = self.client.post(
            url_for("users-admin.email_in_use", user_id=user.id),
            json={"email": "ADMIN@metabrainz.org"},
        )

        self.assert200(response)
        self.assertEqual(
            response.json["accounts"],
            [{"name": "admin_user", "confirmed": False}],
        )

        # the account being edited is never reported against itself
        response = self.client.post(
            url_for("users-admin.email_in_use", user_id=user.id),
            json={"email": user.unconfirmed_email},
        )
        self.assert200(response)
        self.assertEqual(response.json["accounts"], [])

    @patch("metabrainz.model.user.Webhook.create_delivery_for_event")
    def test_supporter_change_email_matches_user_page(self, create_delivery):
        """ Both pages route through one implementation, so both must agree. """
        supporter = self.create_supporter()
        supporter.user.email = "old@example.com"
        db.session.commit()
        supporter_id, user_id = supporter.id, supporter.user.id

        response = self._change_email_from_supporter_page(
            supporter_id, "new@example.com", confirmed=True
        )
        self.assertEqual(response.status_code, 302)

        user = User.get(id=user_id)
        self.assertEqual(user.email, "new@example.com")
        self.assertIsNone(user.unconfirmed_email)
        self.assertIsNotNone(user.email_confirmed_at)

        event, payload = create_delivery.call_args.args
        self.assertEqual(event, EVENT_USER_UPDATED)
        self.assertEqual(payload["new"], {"email": "new@example.com"})

        self.assertEqual(
            ModerationLog.query.filter_by(user_id=user_id, action="change_email").count(), 1
        )

    @patch("metabrainz.model.user.Webhook.create_delivery_for_event")
    def test_admin_change_email_refuses_deleted_account(self, create_delivery):
        """ delete() scrubs the address; changing it would write PII back. """
        user = self.create_user()
        user_id = user.id
        user.delete()
        db.session.commit()

        response = self._change_email_from_user_page(user_id, "new@example.com")

        self.assertEqual(response.status_code, 302)
        user = User.get(id=user_id)
        self.assertIsNone(user.email)
        self.assertIsNone(user.unconfirmed_email)
        create_delivery.assert_not_called()
        self.assertMessageFlashed(
            "This account has been deleted, so its email cannot be changed.", "error"
        )

    def test_admin_change_email_warns_that_a_confirmed_duplicate_cannot_verify(self):
        """ users.verify_email rejects an address confirmed elsewhere, so the
        link sent by the unconfirmed path would be a dead end. """
        holder = self.create_user()
        holder.email = "shared@example.com"
        db.session.commit()

        supporter = self._create_search_supporter("other", "other@example.com", "Other Org")
        user_id = supporter.user.id

        response = self._change_email_from_user_page(user_id, "shared@example.com")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(User.get(id=user_id).unconfirmed_email, "shared@example.com")
        self.assertMessageFlashed("shared@example.com is also used by regular_user.", "warning")
        self.assertMessageFlashed(
            "shared@example.com is already confirmed on another account, so the verification "
            "link will not work. Tick 'Mark this address as confirmed' to set it anyway.",
            "error",
        )

    def test_confirmed_email_exists_matches_case_insensitively(self):
        """ Mailboxes are case insensitive; an exact match let a differently
        cased address past every duplicate guard. """
        user = self.create_user()
        user.email = "bob@example.com"
        db.session.commit()

        self.assertTrue(User.confirmed_email_exists("Bob@Example.com"))
        self.assertFalse(User.confirmed_email_exists("Bob@Example.com", exclude_user_id=user.id))

    def test_admin_change_email_rejects_invalid_address(self):
        user = self.create_user()
        user_id = user.id

        response = self._change_email_from_user_page(user_id, "not-an-email")

        self.assertEqual(response.status_code, 302)
        user = User.get(id=user_id)
        self.assertEqual(user.unconfirmed_email, "regular@example.com")
        self.assertMessageFlashed("This is not a valid email address", "error")

    def test_admin_reject_supporter_with_unconfirmed_email(self):
        """ Rejecting a supporter who has not confirmed their email notifies the unconfirmed address. """
        self._login_admin()
        supporter = self.create_supporter()
        supporter_id = supporter.id
        self.assertIsNone(supporter.user.email)

        with patch("metabrainz.model.supporter.send_mail") as send_mail:
            response = self.client.get(
                url_for("supportersview.reject"),
                query_string={"supporter_id": supporter_id},
            )

        self.assertStatus(response, 302)
        self.assertEqual(send_mail.call_args.kwargs["recipients"], ["regular@example.com"])

        supporter = Supporter.get(id=supporter_id)
        self.assertEqual(supporter.state, "rejected")

    def test_admin_reject_supporter_without_any_email(self):
        """ Rejecting a supporter who has no email address at all does not attempt to send mail. """
        self._login_admin()
        supporter = self.create_supporter()
        supporter_id = supporter.id
        supporter.user.unconfirmed_email = None
        db.session.commit()

        with patch("metabrainz.model.supporter.send_mail") as send_mail:
            response = self.client.get(
                url_for("supportersview.reject"),
                query_string={"supporter_id": supporter_id},
            )

        self.assertStatus(response, 302)
        send_mail.assert_not_called()

        supporter = Supporter.get(id=supporter_id)
        self.assertEqual(supporter.state, "rejected")

    def test_admin_approve_supporter_as_pre_revenue(self):
        """ Approving with pre_revenue puts the supporter in the pre-revenue state. """
        self._login_admin()
        supporter = self.create_supporter()
        supporter.set_state(STATE_PENDING)
        supporter_id = supporter.id

        with patch("metabrainz.model.supporter.send_mail"):
            response = self.client.get(
                url_for("supportersview.approve"),
                query_string={"supporter_id": supporter_id, "pre_revenue": True},
            )

        self.assertStatus(response, 302)
        self.assertEqual(Supporter.get(id=supporter_id).state, STATE_PRE_REVENUE)

    def test_admin_approve_supporter_without_flags_stays_active(self):
        """ A plain approval is unaffected by the pre-revenue branch. """
        self._login_admin()
        supporter = self.create_supporter()
        supporter.set_state(STATE_PENDING)
        supporter_id = supporter.id

        with patch("metabrainz.model.supporter.send_mail"):
            response = self.client.get(
                url_for("supportersview.approve"),
                query_string={"supporter_id": supporter_id},
            )

        self.assertStatus(response, 302)
        self.assertEqual(Supporter.get(id=supporter_id).state, STATE_ACTIVE)

    def test_supporters_list_can_be_filtered_by_pre_revenue(self):
        self._login_admin()
        supporter = self.create_supporter()
        supporter.set_state(STATE_PRE_REVENUE)

        response = self.client.get(
            url_for("supportersview.index"),
            query_string={"state": STATE_PRE_REVENUE},
        )
        self.assert200(response)
        self.assertIn(supporter.user.name, response.get_data(as_text=True))

    def test_pre_revenue_supporter_pages_render(self):
        self._login_admin()
        supporter = self.create_supporter()
        supporter.set_state(STATE_PRE_REVENUE)

        self.assert200(self.client.get(url_for("supportersview.details", supporter_id=supporter.id)))
        self.assert200(self.client.get(url_for("supportersview.edit", supporter_id=supporter.id)))
        self.assert200(self.client.get(url_for("supporter_admin.index")))

    def test_supporters_lists_can_be_filtered_by_former_states(self):
        self._login_admin()
        supporter = self.create_supporter()
        supporter.update(is_commercial=True, org_name="Former Org")

        for state, name in ((STATE_CANCELLED, "Cancelled"), (STATE_CLOSED, "Closed")):
            supporter.update(state=state)
            for endpoint in ("supportersview.index", "commercialsupportersview.index"):
                with self.subTest(state=state, endpoint=endpoint):
                    response = self.client.get(url_for(endpoint), query_string={"state": state})
                    self.assert200(response)
                    self.assertEqual(self.get_context_variable("supporters"), [supporter])
                    html = response.get_data(as_text=True)
                    self.assertIn(f'<span class="badge badge-danger">{name}</span>', html)
                    self.assertIn(f'<option value="{state}" selected>{name}</option>', html)

                    self.client.get(url_for(endpoint), query_string={"state": STATE_ACTIVE})
                    self.assertEqual(self.get_context_variable("supporters"), [])

    def test_supporters_lists_ignore_invalid_state_filter(self):
        self._login_admin()
        supporter = self.create_supporter()
        supporter.update(is_commercial=True, org_name="Some Org")

        for endpoint in ("supportersview.index", "commercialsupportersview.index"):
            with self.subTest(endpoint=endpoint):
                response = self.client.get(url_for(endpoint), query_string={"state": "bogus"})
                self.assert200(response)
                self.assertEqual(self.get_context_variable("supporters"), [supporter])

    def test_former_supporter_pages_render(self):
        self._login_admin()
        supporter = self.create_supporter()

        for state, name in ((STATE_CANCELLED, "Cancelled"), (STATE_CLOSED, "Closed")):
            with self.subTest(state=state):
                supporter.update(state=state)
                response = self.client.get(url_for("supportersview.details", supporter_id=supporter.id))
                self.assert200(response)
                html = response.get_data(as_text=True)
                self.assertIn(f'<span class="badge badge-danger">{name}</span>', html)
                self.assertIn(f"<code>{name}</code>", html)
                self.assert200(self.client.get(url_for("supportersview.edit", supporter_id=supporter.id)))

    def _edit_supporter_state(self, supporter, state):
        response = self.client.get(url_for("supportersview.edit", supporter_id=supporter.id))
        form = self.get_context_variable("form")
        return self.client.post(
            url_for("supportersview.edit", supporter_id=supporter.id),
            data={
                "username": supporter.user.name,
                "contact_name": supporter.contact_name,
                "state": state,
                "tier": "None",
                "amount_pledged": "0",
                "csrf_token": form.csrf_token.current_token,
            },
        )

    def test_edit_form_notifies_supporter_of_state_change(self):
        self._login_admin()
        supporter = self.create_supporter()

        with patch("metabrainz.model.supporter.send_mail") as send_mail:
            response = self._edit_supporter_state(supporter, STATE_CLOSED)

        self.assertStatus(response, 302)
        self.assertEqual(Supporter.get(id=supporter.id).state, STATE_CLOSED)
        send_mail.assert_called_once()
        self.assertEqual(send_mail.call_args.kwargs["recipients"], ["regular@example.com"])
        self.assertIn("CLOSED", send_mail.call_args.kwargs["text"])

    def test_edit_form_does_not_notify_without_state_change(self):
        self._login_admin()
        supporter = self.create_supporter()

        with patch("metabrainz.model.supporter.send_mail") as send_mail:
            response = self._edit_supporter_state(supporter, supporter.state)

        self.assertStatus(response, 302)
        send_mail.assert_not_called()

    def create_oauth_client(self, **overrides):
        client = OAuth2Client(
            client_id="test-client-id",
            client_secret="test-client-secret",
            owner_id=1,
            name="Test Application",
            description="A test application.",
            website="https://example.org",
            redirect_uris=["https://example.org/callback"],
            privileges=OAuth2ClientPrivilege.REMEMBER_ME.value,
            **overrides,
        )
        db.session.add(client)
        db.session.commit()
        return client

    def _oauth_client_edit_url(self, client):
        return url_for("oauth-clients-admin.edit_view", id=client.id)

    @staticmethod
    def _rendered_control(body, field_name):
        """ The tag name of the form control rendered for a field, or None.

        wtforms emits attributes in alphabetical order, so matching on the name
        attribute keeps this independent of where it lands in the tag. """
        match = re.search(rf'<(input|textarea|select)[^>]*\bname="{re.escape(field_name)}"', body)
        return match.group(1) if match else None

    def test_oauth_client_edit_page_renders_details(self):
        self._login_admin()
        client = self.create_oauth_client()

        response = self.client.get(self._oauth_client_edit_url(client))

        self.assert200(response)
        body = response.get_data(as_text=True)
        # assert on the rendered controls, not bare substrings: the field names also
        # occur in labels and CSS classes, so a column dropped from form_columns
        # would otherwise still look present. name and website must be single line
        # inputs - flask-admin renders Text columns as textareas unless overridden.
        self.assertEqual(self._rendered_control(body, "name"), "input")
        self.assertEqual(self._rendered_control(body, "website"), "input")
        self.assertEqual(self._rendered_control(body, "description"), "textarea")
        self.assertEqual(self._rendered_control(body, "redirect_uris"), "textarea")
        self.assertIn('id="privileges"', body)

    def test_oauth_client_edit_updates_details(self):
        self._login_admin()
        client = self.create_oauth_client()
        client_id = client.id

        self.assert200(self.client.get(self._oauth_client_edit_url(client)))
        form = self.get_context_variable("form")
        response = self.client.post(self._oauth_client_edit_url(client), data={
            "csrf_token": form.csrf_token.current_token,
            "name": "Renamed Application",
            "description": "An updated description.",
            "website": "https://renamed.example.org",
            "redirect_uris": "https://renamed.example.org/cb\nhttp://localhost:8080/cb",
            "privileges": [str(OAuth2ClientPrivilege.CLIENT_CREDENTIALS.value)],
        })

        self.assertStatus(response, 302)
        db.session.expire_all()
        updated = db.session.get(OAuth2Client, client_id)
        self.assertEqual(updated.name, "Renamed Application")
        self.assertEqual(updated.description, "An updated description.")
        self.assertEqual(updated.website, "https://renamed.example.org")
        self.assertEqual(
            updated.redirect_uris,
            ["https://renamed.example.org/cb", "http://localhost:8080/cb"],
        )
        self.assertEqual(updated.privileges, OAuth2ClientPrivilege.CLIENT_CREDENTIALS.value)
        # the client identity must survive an edit untouched
        self.assertEqual(updated.client_id, "test-client-id")
        self.assertEqual(updated.client_secret, "test-client-secret")
        self.assertEqual(updated.owner_id, 1)

    def test_oauth_client_edit_rejects_non_http_redirect_uri(self):
        self._login_admin()
        client = self.create_oauth_client()
        client_id = client.id

        self.assert200(self.client.get(self._oauth_client_edit_url(client)))
        form = self.get_context_variable("form")
        response = self.client.post(self._oauth_client_edit_url(client), data={
            "csrf_token": form.csrf_token.current_token,
            "name": "Test Application",
            "description": "A test application.",
            "website": "https://example.org",
            "redirect_uris": "javascript:alert(1)",
            "privileges": [],
        })

        self.assert200(response)
        db.session.expire_all()
        unchanged = db.session.get(OAuth2Client, client_id)
        self.assertEqual(unchanged.redirect_uris, ["https://example.org/callback"])

    def test_oauth_client_edit_rejects_empty_redirect_uris(self):
        self._login_admin()
        client = self.create_oauth_client()
        client_id = client.id

        for blank in ("   \n  ", ""):
            with self.subTest(redirect_uris=blank):
                self.assert200(self.client.get(self._oauth_client_edit_url(client)))
                form = self.get_context_variable("form")
                response = self.client.post(self._oauth_client_edit_url(client), data={
                    "csrf_token": form.csrf_token.current_token,
                    "name": "Test Application",
                    "description": "A test application.",
                    "website": "https://example.org",
                    "redirect_uris": blank,
                    "privileges": [],
                })

                self.assert200(response)
                # the specific message must survive the InputRequired that
                # flask-admin appends for this NOT NULL column
                self.assertIn(
                    "At least one authorization callback URL is required.",
                    response.get_data(as_text=True),
                )
                db.session.expire_all()
                unchanged = db.session.get(OAuth2Client, client_id)
                self.assertEqual(unchanged.redirect_uris, ["https://example.org/callback"])

    def test_oauth_client_edit_reports_every_invalid_redirect_uri(self):
        self._login_admin()
        client = self.create_oauth_client()

        self.assert200(self.client.get(self._oauth_client_edit_url(client)))
        form = self.get_context_variable("form")
        response = self.client.post(self._oauth_client_edit_url(client), data={
            "csrf_token": form.csrf_token.current_token,
            "name": "Test Application",
            "description": "A test application.",
            "website": "https://example.org",
            "redirect_uris": "ftp://one.example/cb\nhttps://ok.example/cb\nnot a url",
            "privileges": [],
        })

        self.assert200(response)
        # assert on the errors, not the body: the textarea echoes every submitted
        # line back, so matching the URIs there passes even if nothing was reported
        errors = self.get_context_variable("form").redirect_uris.errors
        self.assertEqual(errors, [
            "'ftp://one.example/cb' must use http or https.",
            "'not a url' is not a valid URL.",
        ])

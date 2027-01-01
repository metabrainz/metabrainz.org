from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import quote

from requests.exceptions import Timeout

from metabrainz.testing import FlaskTestCase
from metabrainz.model import db
from metabrainz.model.payment import Payment
from metabrainz.model.supporter import Supporter
from metabrainz.model.user import User
from flask import url_for


class PaymentsViewsTestCase(FlaskTestCase):

    def test_donate(self):
        self.assert200(self.client.get(url_for('payments.donate')))
        form = self.get_context_variable("form")
        self.assertTrue(form.visibility.flags.required)
        self.assertEqual([field.data for field in form.visibility], ["public", "username", "anonymous"])
        self.assertFalse(any(field.checked for field in form.visibility))

    def test_donate_prefills_trimmed_editor_query_param(self):
        self.assert200(self.client.get(url_for("payments.donate", editor=" tester \t")))

        form = self.get_context_variable("form")
        self.assertEqual(form.editor.data, "tester")

    def test_signed_in_donor_still_chooses_visibility(self):
        user = self._create_supporter().user
        self.temporary_login(user)
        self.assert200(self.client.get(url_for("payments.donate")))
        form = self.get_context_variable("form")
        self.assertEqual(form.editor.data, user.name)
        self.assertIsNone(form.visibility.data)
        self.assert200(self.client.get(url_for("payments.donate", editor="  other  ")))
        self.assertEqual(self.get_context_variable("form").editor.data, "other")

    @patch("metabrainz.payments.requests.get")
    def test_check_editor_trims_editor_query_param(self, mock_get):
        db.session.add(User(id=12, name="Tester", password=""))
        db.session.commit()
        mock_get.return_value.json.return_value = [{"name": "Tester", "id": 12}]

        response = self.client.get(url_for("payments.check_editor", q=" tester \t"))

        self.assert200(response)
        self.assertEqual(response.json, {"editor": "tester", "found": True, "editor_id": 12})
        mock_get.assert_called_once_with(
            self.app.config["MUSICBRAINZ_BASE_URL"] + "ws/js/editor/",
            params={"q": "Tester"}, timeout=5,
        )

    @patch("metabrainz.payments.requests.get")
    def test_check_editor_searches_registered_spelling_and_echoes_input(self, mock_get):
        # PostgreSQL accepts these variants, but Python and full-text search
        # handle the dotted I and the final sigma differently.
        for user_id, name, typed in [(21, "İpek", "ipek"), (22, "ΟΣ", "οσ")]:
            with self.subTest(name=name):
                db.session.add(User(id=user_id, name=name, password=""))
                db.session.commit()
                mock_get.return_value.json.return_value = [{"id": user_id, "name": name}]
                response = self.client.get(url_for("payments.check_editor", q=f" {typed} "))
                self.assertEqual(response.json, {"editor": typed, "found": True, "editor_id": user_id})
                self.assertEqual(mock_get.call_args.kwargs["params"], {"q": name})

    @patch("metabrainz.payments.requests.get")
    def test_check_editor_distinguishes_accounts_with_the_same_search_results(self, mock_get):
        # These names are distinct in both account indexes, but Python
        # lowercases the capital sigma at the end of a word to a final sigma.
        db.session.add_all([User(id=21, name="ΟΣ", password=""), User(id=22, name="ος", password="")])
        db.session.commit()
        mock_get.return_value.json.return_value = [{"id": 21, "name": "ΟΣ"}, {"id": 22, "name": "ος"}]
        for typed, user_id in [("οσ", 21), ("ος", 22)]:
            with self.subTest(typed=typed):
                response = self.client.get(url_for("payments.check_editor", q=typed))
                self.assertEqual(response.json, {"editor": typed, "found": True, "editor_id": user_id})

        # Two IDs for the same account spelling are still inconclusive.
        mock_get.return_value.json.return_value = [{"id": 21, "name": "ΟΣ"}, {"id": 22, "name": "οσ"}]
        self.assertStatus(self.client.get(url_for("payments.check_editor", q="ΟΣ")), 503)

    @patch("metabrainz.payments.requests.get")
    def test_check_editor_requires_a_complete_active_match(self, mock_get):
        db.session.add(User(id=3, name="Ríver & +", password=""))
        db.session.commit()
        self.assert400(self.client.get(url_for("payments.check_editor")))
        self.assertFalse(self.client.get(url_for("payments.check_editor", q=" \t")).json["found"])
        mock_get.assert_not_called()
        mock_get.return_value.json.return_value = [
            None, {"name": "riverbed", "id": 1}, {"name": "river", "id": 2, "deleted": True},
            {"name": "Ríver & +", "id": 3}, {"pages": 1, "current": 1},
        ]
        self.assertFalse(self.client.get(url_for("payments.check_editor", q="river")).json["found"])
        response = self.client.get(url_for("payments.check_editor", q="  ríver & + "))
        self.assertEqual(response.json, {"editor": "ríver & +", "found": True, "editor_id": 3})
        self.assertEqual(mock_get.call_args.kwargs["params"], {"q": "Ríver & +"})

    @patch("metabrainz.payments.requests.get")
    def test_check_editor_unavailable_is_distinct_from_missing(self, mock_get):
        invalid_ids = [[{"name": "river", "id": value}] for value in (None, "", 0, -1, True, "2")]
        ambiguous = [{"name": "river", "id": 12}, {"name": "River", "id": 13}]
        for result in [Timeout("private"), ValueError("private"), {"error": "private"}, ambiguous, *invalid_ids]:
            with self.subTest(result=result):
                mock_get.return_value.json.side_effect = [result]
                response = self.client.get(url_for("payments.check_editor", q="river"))
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("private", response.get_data(as_text=True))

    @patch("metabrainz.payments.requests.get")
    def test_check_editor_does_not_treat_an_incomplete_search_as_missing(self, mock_get):
        db.session.add(User(id=121, name="River", password=""))
        db.session.commit()
        mock_get.return_value.json.return_value = [
            *[{"name": f"river-{n}", "id": n + 1} for n in range(10)],
            {"current": 1, "pages": 2, "total": 11},
        ]
        response = self.client.get(url_for("payments.check_editor", q="river"))
        self.assertEqual(response.json, {"editor": "river", "found": True, "editor_id": 121})
        # Without an exact local match, a partial page is inconclusive.
        self.assertStatus(self.client.get(url_for("payments.check_editor", q="other")), 503)
        for result in ([None, {"error": "unavailable"}], [None, {"current": 1, "pages": 1}]):
            with self.subTest(result=result):
                mock_get.return_value.json.return_value = result
                self.assertStatus(self.client.get(url_for("payments.check_editor", q="river")), 503)

    @patch("metabrainz.payments.requests.get")
    def test_check_editor_rejects_a_conflicting_name_on_a_partial_page(self, mock_get):
        db.session.add(User(id=121, name="River", password=""))
        db.session.commit()
        match = {"name": "River", "id": 121}
        conflict = {"name": "River North", "id": 121}
        for hits in ([conflict], [match, conflict], [conflict, match]):
            with self.subTest(hits=hits):
                mock_get.return_value.json.return_value = [*hits, {"current": 1, "pages": 2}]
                self.assertStatus(self.client.get(url_for("payments.check_editor", q="river")), 503)

        mock_get.return_value.json.return_value = [match, {"name": "RIVER", "id": 121}, {"pages": 2}]
        response = self.client.get(url_for("payments.check_editor", q="river"))
        self.assertEqual(response.json, {"editor": "river", "found": True, "editor_id": 121})

    @patch("metabrainz.payments.requests.get")
    def test_check_editor_accepts_accounts_without_search_terms(self, mock_get):
        # Full-text autocomplete has no results for these valid usernames.
        mock_get.return_value.json.return_value = [{"current": 1, "pages": 1}]
        for editor_id, name in enumerate(("!!!", "++", "🎵🎵", "0", "²", "½", "<foo>"), start=41):
            with self.subTest(name=name):
                db.session.add(User(id=editor_id, name=name, password=""))
                db.session.commit()
                response = self.client.get(url_for("payments.check_editor", q=f" {name} "))
                self.assertEqual(response.json, {"editor": name, "found": True, "editor_id": editor_id})

        db.session.add(User(id=67, name="???", password="", deleted=True))
        db.session.commit()
        for name in ("???", "!!", "ordinary-miss"):
            self.assertFalse(self.client.get(url_for("payments.check_editor", q=name)).json["found"])
        mock_get.side_effect = Timeout()
        self.assertStatus(self.client.get(url_for("payments.check_editor", q="!!!")), 503)

    @patch("metabrainz.payments.requests.get")
    def test_check_editor_waits_for_the_same_local_account(self, mock_get):
        url = url_for("payments.check_editor", q="brook")
        mock_get.return_value.json.return_value = [{"id": 512, "name": "brook", "deleted": False}]
        self.assertStatus(self.client.get(url), 503)
        db.session.add(User(id=512, name="Brook", password=""))
        db.session.commit()
        self.assertEqual(self.client.get(url).json["editor_id"], 512)
        mock_get.return_value.json.return_value = [{"id": 713, "name": "Brook"}]
        self.assertStatus(self.client.get(url), 503)
        # A complete search and the local import disagree. Only a name
        # missing from both can be reported as a confirmed typo.
        mock_get.return_value.json.return_value = [{"current": 1, "pages": 1}]
        self.assertStatus(self.client.get(url), 503)
        self.assertFalse(self.client.get(url_for("payments.check_editor", q="other")).json["found"])

    def test_payment_selector_is_public(self):
        self.assert200(self.client.get(url_for('payments.payment_selector')))

    def test_payment_is_public(self):
        resp = self.client.get(url_for('payments.payment', currency='usd'))
        self.assert200(resp)
        self.assertNotIn(b'Organization:', resp.data)
        self.assertNotIn(b'Supporter level:', resp.data)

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

    def test_payment_selector_logged_in(self):
        supporter = self._create_supporter()
        self.temporary_login(supporter.user)
        self.assert200(self.client.get(url_for('payments.payment_selector')))

    def test_payment_logged_in(self):
        supporter = self._create_supporter(org_name='Test Org')
        self.temporary_login(supporter.user)
        resp = self.client.get(url_for('payments.payment', currency='usd'))
        self.assert200(resp)
        self.assertIn(b'Organization:', resp.data)
        self.assertIn(b'Test Org', resp.data)
        self.assert200(self.client.get(url_for('payments.payment', currency='eur')))

    def test_cancel_recurring(self):
        self.assert200(self.client.get(url_for('payments.cancel_recurring')))

    def test_donors(self):
        response = self.client.get(url_for('payments.donors'))
        self.assert200(response)


class DonorVisibilityTestCase(FlaskTestCase):
    @classmethod
    def create_app(cls):
        # Inspect the full public response without the toolbar's SQL parameters.
        with patch("metabrainz.CustomFlask.init_debug_toolbar"):
            return super().create_app()

    def test_legacy_donor_visibility(self):
        for name, anonymous in [("Public", False), ("Historical", None), ("Hidden", True)]:
            db.session.add(Payment(is_donation=True, first_name=name, last_name="Donor",
                                   anonymous=anonymous, email="private@example.org", amount=10))
        db.session.commit()

        dated = self.client.get(url_for("payments.donors")).get_data(as_text=True)
        self.assertIn("Public Donor", dated)
        self.assertIn("Historical Donor", dated)
        self.assertIn("(anonymous)", dated)
        self.assertNotIn("Hidden Donor", dated)
        totals = self.client.get(url_for("payments.donors", order="amount")).get_data(as_text=True)
        self.assertIn("Public Donor", totals)
        self.assertNotIn("Historical Donor", totals)
        self.assertNotIn("Hidden Donor", totals)
        self.assertNotIn("(anonymous)", totals)

    def _protected_gift(self, user, **overrides):
        values = dict(is_donation=True, anonymous=True, show_username_only=True,
                      first_name="PrivateFirst", last_name="PrivateLast", email="private@example.org",
                      editor_id=user.id, editor_name=user.name, amount=10, currency="usd",
                      payment_date=datetime(2026, 10, 1, tzinfo=timezone.utc))
        db.session.add(Payment(**{**values, **overrides}))

    def test_protected_donors_do_not_expose_billing_details(self):
        user = User.add(name="Ríver & +/?#東京", password=None, unconfirmed_email="river@example.org")
        db.session.flush()
        self._protected_gift(user)
        self._protected_gift(user, show_username_only=False, editor_name="secret-username")
        db.session.commit()

        for order in ("date", "amount"):
            response = self.client.get(url_for("payments.donors", order=order))
            body = response.get_data(as_text=True)
            self.assertEqual(body.count("Ríver &amp; +/?#東京"), 1)
            self.assertIn(f'/user/{quote(user.name, safe="")}"', body)
            for private in ("PrivateFirst", "PrivateLast", "private@example.org", "secret-username"):
                self.assertNotIn(private, body)
            for row in self.get_context_variable("donations"):
                self.assertIsNone(row.first_name)
                self.assertIsNone(row.last_name)
                self.assertFalse(hasattr(row, "email"))

    def test_dot_segments_are_shown_without_a_profile_link(self):
        for name in (".", "..", "...", "A/../B"):
            user = User(name=name, password="")
            db.session.add(user)
            db.session.flush()
            self._protected_gift(user)
        db.session.commit()

        for order in ("date", "amount"):
            body = self.client.get(url_for("payments.donors", order=order)).text
            self.assertRegex(body, r"<td>\s*\.\s*</td>")
            self.assertRegex(body, r"<td>\s*\.\.\s*</td>")
            self.assertIn('/user/..."', body)
            self.assertIn('/user/A%2F..%2FB"', body)

    def test_unresolved_accounts_have_no_link_or_total(self):
        user = User(name="river", password="")
        sentinel = User(id=0, name="placeholder", password="")
        db.session.add_all([user, sentinel])
        db.session.flush()
        self._protected_gift(user, editor_id=None)
        self._protected_gift(user, editor_name="")
        self._protected_gift(user, editor_name="another")
        self._protected_gift(sentinel)
        self._protected_gift(user)
        db.session.commit()
        self.assertEqual(Payment.get_biggest_donations()[0], 1)

        user.name = "renamed"
        db.session.commit()
        db.session.add(User(name="river", password=""))
        db.session.commit()
        self.assertEqual(Payment.get_biggest_donations(), (0, []))

        user.deleted = True
        self._protected_gift(user)
        db.session.commit()
        self.assertEqual(Payment.get_biggest_donations(), (0, []))
        body = self.client.get(url_for("payments.donors")).get_data(as_text=True)
        self.assertEqual(body.count("(anonymous)"), 6)
        self.assertNotIn(self.app.config["MUSICBRAINZ_BASE_URL"] + "user/", body)
        for name in ("river", "renamed", "another", "placeholder", "PrivateFirst", "PrivateLast"):
            self.assertNotIn(name, body)

    def test_username_only_reminder_credit_follows_the_account_after_a_rename(self):
        user = User(name="river", password="")
        db.session.add(user)
        db.session.flush()
        self._protected_gift(user, payment_date=datetime.now(timezone.utc))
        db.session.commit()
        self.assertEqual(Payment.get_nag_days("River")[0], 0)
        user.name = "brook"
        db.session.commit()
        db.session.add(User(name="river", password=""))
        db.session.commit()
        self.assertEqual(Payment.get_nag_days("river")[0], -1)
        self.assertEqual(Payment.get_nag_days("Brook")[0], 0)
        self.assertEqual(Payment.get_biggest_donations(), (0, []))

    def test_only_legacy_gifts_can_use_a_name_without_an_account_for_reminders(self):
        user = User(name="river", password="")
        db.session.add(user)
        db.session.flush()
        self._protected_gift(user, editor_id=None)
        self._protected_gift(user, editor_id=None, editor_name="brook", show_username_only=False,
                             payment_date=datetime.now(timezone.utc))
        db.session.commit()
        self.assertEqual(Payment.get_nag_days("River")[0], -1)
        self.assertEqual(Payment.get_nag_days("Brook")[0], 0)

    def test_username_totals_split_currencies_and_paginate_after_grouping(self):
        users = [User(name=f"donor-{i}", password="") for i in range(30)]
        db.session.add_all(users)
        db.session.flush()
        for user in users:
            self._protected_gift(user)
        self._protected_gift(users[0], amount=4, currency="eur")
        self._protected_gift(users[0], amount=6, currency="eur", first_name="Changed")
        self._protected_gift(users[1], show_username_only=False, amount=500)
        db.session.commit()

        response = self.client.get(url_for("payments.donors", order="amount"))
        self.assert200(response)
        self.assertContext("last_page", 2)
        first = self.get_context_variable("donations")
        self.assertEqual(len(first), 30)
        self.assertEqual(first[0].currency, "eur")
        self.assertEqual(first[0].amount, 10)
        self.assert200(self.client.get(url_for("payments.donors", order="amount", page=2)))
        second = self.get_context_variable("donations")
        self.assertEqual(len(second), 1)
        self.assertEqual({(row.editor_name, row.currency) for row in first + second},
                         {(user.name, "usd") for user in users} | {(users[0].name, "eur")})
        self.assertRedirects(self.client.get(url_for("payments.donors", order="amount", page=3)),
                             url_for("payments.donors", order="amount", page=2))

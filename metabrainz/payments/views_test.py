from unittest.mock import patch

from requests.exceptions import (
    ConnectionError as RequestsConnectionError,
    HTTPError,
    Timeout,
)

from metabrainz.testing import FlaskTestCase
from metabrainz.model import db
from metabrainz.model.supporter import Supporter
from metabrainz.model.user import User
from flask import url_for


class PaymentsViewsTestCase(FlaskTestCase):

    def test_donate(self):
        self.assert200(self.client.get(url_for('payments.donate')))

    def test_donate_prefills_trimmed_editor_query_param(self):
        self.assert200(self.client.get(url_for("payments.donate", editor=" tester \t")))

        form = self.get_context_variable("form")
        self.assertEqual(form.editor.data, "tester")

    @patch("metabrainz.payments.views.requests.get")
    def test_check_editor_trims_editor_query_param(self, mock_get):
        mock_get.return_value.json.return_value = [{"name": "tester"}]

        response = self.client.get(url_for("payments.check_editor", q=" tester \t"))

        self.assert200(response)
        self.assertEqual(response.json, {"editor": "tester", "found": True})
        mock_get.assert_called_once_with(
            self.app.config["MUSICBRAINZ_BASE_URL"] + "ws/js/editor/",
            params={"q": "tester"},
            timeout=5,
        )

    @patch("metabrainz.payments.views.requests.get")
    def test_check_editor_passes_query_as_params(self, mock_get):
        for username in ("a&b", "x#y", "c+d", "ñandú"):
            with self.subTest(username=username):
                mock_get.reset_mock()
                mock_get.return_value.json.return_value = [{"name": username}]

                response = self.client.get(url_for("payments.check_editor", q=username))

                self.assert200(response)
                self.assertEqual(response.json, {"editor": username, "found": True})
                mock_get.assert_called_once_with(
                    self.app.config["MUSICBRAINZ_BASE_URL"] + "ws/js/editor/",
                    params={"q": username},
                    timeout=5,
                )

    @patch("metabrainz.payments.views.requests.get")
    def test_check_editor_is_case_insensitive(self, mock_get):
        for query, returned in (("tester", "Tester"), ("TESTER", "tester")):
            with self.subTest(query=query, returned=returned):
                mock_get.return_value.json.return_value = [{"name": returned}]

                response = self.client.get(url_for("payments.check_editor", q=query))

                self.assert200(response)
                self.assertEqual(response.json, {"editor": query, "found": True})

    @patch("metabrainz.payments.views.requests.get")
    def test_check_editor_not_found_and_partial_match(self, mock_get):
        mock_get.return_value.json.return_value = [
            {"name": "tester"},
            {"pages": 1, "current": 1},
        ]

        response = self.client.get(url_for("payments.check_editor", q="test"))

        self.assert200(response)
        self.assertEqual(response.json, {"editor": "test", "found": False})

    @patch("metabrainz.payments.views.requests.get")
    def test_check_editor_skips_items_without_valid_name(self, mock_get):
        mock_get.return_value.json.return_value = [
            {"pages": 1, "current": 1},
            {"name": None},
            {"name": 123},
            "unexpected",
            {"name": "tester"},
        ]

        response = self.client.get(url_for("payments.check_editor", q="tester"))

        self.assert200(response)
        self.assertEqual(response.json, {"editor": "tester", "found": True})

    @patch("metabrainz.payments.views.requests.get")
    def test_check_editor_blank_query_skips_lookup(self, mock_get):
        response = self.client.get(url_for("payments.check_editor", q="   \t "))

        self.assert200(response)
        self.assertEqual(response.json, {"editor": "", "found": False})
        mock_get.assert_not_called()

    def test_check_editor_missing_query(self):
        response = self.client.get(url_for("payments.check_editor"))

        self.assert400(response)
        self.assertEqual(response.json, {"error": "Editor not specified."})

    @patch("metabrainz.payments.views.requests.get")
    def test_check_editor_network_error_returns_503(self, mock_get):
        for exc in (
            RequestsConnectionError("network down"),
            Timeout("timed out"),
        ):
            with self.subTest(exc=type(exc).__name__):
                mock_get.reset_mock()
                mock_get.side_effect = exc

                response = self.client.get(url_for("payments.check_editor", q="tester"))

                self.assertStatus(response, 503)
                self.assertEqual(response.json, {"error": "MusicBrainz is unavailable."})

    @patch("metabrainz.payments.views.requests.get")
    def test_check_editor_http_error_returns_503(self, mock_get):
        mock_get.return_value.raise_for_status.side_effect = HTTPError("upstream error")

        response = self.client.get(url_for("payments.check_editor", q="tester"))

        self.assertStatus(response, 503)
        self.assertEqual(response.json, {"error": "MusicBrainz is unavailable."})

    @patch("metabrainz.payments.views.requests.get")
    def test_check_editor_invalid_json_returns_503(self, mock_get):
        mock_get.return_value.json.side_effect = ValueError("not json")

        response = self.client.get(url_for("payments.check_editor", q="tester"))

        self.assertStatus(response, 503)
        self.assertEqual(response.json, {"error": "MusicBrainz is unavailable."})

    @patch("metabrainz.payments.views.requests.get")
    def test_check_editor_non_list_json_returns_503(self, mock_get):
        mock_get.return_value.json.return_value = {"error": "bad request"}

        response = self.client.get(url_for("payments.check_editor", q="tester"))

        self.assertStatus(response, 503)
        self.assertEqual(response.json, {"error": "MusicBrainz is unavailable."})

    def test_donate_renders_inline_editor_feedback(self):
        response = self.client.get(url_for("payments.donate"))
        body = response.get_data(as_text=True)

        self.assert200(response)
        self.assertIn('id="input-editor-help"', body)
        self.assertIn('aria-live="polite"', body)
        self.assertIn('aria-describedby="input-editor-help"', body)
        self.assertIn('id="input-editor-icon"', body)
        self.assertIn(f'data-check-url="{url_for("payments.check_editor")}"', body)
        self.assertIn(
            "Enter your MusicBrainz username to have Picard/MusicBrainz stop nagging you",
            body,
        )
        self.assertNotIn('data-toggle="tooltip"', body)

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

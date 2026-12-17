from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from brainzutils import cache
from sqlalchemy import delete

from metabrainz.api.views.users import USERS_READ_SCOPE
from metabrainz.model import db, OAuth2AccessToken, OAuth2Client, OAuth2Scope
from metabrainz.model.oauth.client import OAuth2ClientPrivilege
from metabrainz.model.old_username import OldUsername
from metabrainz.oauth.tests import OAuthTestCase


class UsersReadAPITestCase(OAuthTestCase):

    def setUp(self):
        super().setUp()
        self.user1.email = "user1@example.com"
        self.user1.email_confirmed_at = datetime(2024, 3, 1, 12, 0, tzinfo=timezone.utc)
        self.user2.unconfirmed_email = "user2@example.com"
        db.session.commit()

        self.application = self.create_oauth_app(privileges=[OAuth2ClientPrivilege.CLIENT_CREDENTIALS])
        self.oauth_client = db.session.query(OAuth2Client) \
            .filter_by(client_id=self.application["client_id"]).one()

    def tearDown(self):
        cache._r.flushall()
        db.session.rollback()
        db.session.execute(delete(OldUsername))
        db.session.commit()
        super().tearDown()

    def request_token(self, scope):
        return self.client.post("/oauth2/token", data={
            "client_id": self.application["client_id"],
            "client_secret": self.application["client_secret"],
            "grant_type": "client_credentials",
            "scope": scope,
        })

    def client_token(self):
        self.grant_scopes(self.application, USERS_READ_SCOPE)
        response = self.request_token(USERS_READ_SCOPE)
        self.assert200(response)
        return response.json["access_token"]

    def token(self, value, scopes=(USERS_READ_SCOPE,), **kwargs):
        token = OAuth2AccessToken(
            client_id=self.oauth_client.id, access_token=value, expires_in=3600,
            issued_at=datetime.now(timezone.utc),
            scopes=db.session.query(OAuth2Scope).filter(OAuth2Scope.name.in_(scopes)).all(),
            **kwargs,
        )
        db.session.add(token)
        db.session.commit()
        return token

    def get_user(self, user_id, token):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return self.client.get(f"/api/users/{user_id}", headers=headers)

    def test_scope_ships_restricted(self):
        scope = db.session.query(OAuth2Scope).filter_by(name=USERS_READ_SCOPE).one()
        self.assertTrue(scope.restricted)

        response = self.request_token(USERS_READ_SCOPE)
        self.assert400(response)
        self.assertEqual(response.json["error"], "invalid_scope")
        self.assertIn(
            f"not allowed to request the following scopes: {USERS_READ_SCOPE}",
            response.json["error_description"],
        )

    def test_confirmed_email(self):
        response = self.get_user(self.user1.id, self.client_token())
        self.assert200(response)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json, {
            "user_id": self.user1.id,
            "username": "test-user-1",
            "email": "user1@example.com",
            "email_confirmed_at": "2024-03-01T12:00:00+00:00",
            "member_since": self.user1.member_since.isoformat(),
        })

    def test_unconfirmed_email(self):
        response = self.get_user(self.user2.id, self.client_token())
        self.assert200(response)
        self.assertEqual(response.json["username"], "test-user-2")
        self.assertIsNone(response.json["email"])
        self.assertIsNone(response.json["email_confirmed_at"])

    def test_user_token_is_forbidden(self):
        self.token("user-token", user_id=self.user2.id)
        response = self.get_user(self.user1.id, "user-token")
        self.assert403(response)
        self.assertEqual(response.json["error"], "insufficient_scope")

    def test_token_without_scope_is_forbidden(self):
        self.token("profile-token", scopes=("profile",))
        response = self.get_user(self.user1.id, "profile-token")
        self.assert403(response)
        self.assertEqual(response.json["error"], "insufficient_scope")

    def test_invalid_tokens(self):
        self.token("revoked", revoked=True)
        expired = self.token("expired")
        expired.issued_at = datetime.now(timezone.utc) - timedelta(hours=2)
        db.session.commit()

        for header in (None, "unknown", "revoked", "expired", "malformed token"):
            with self.subTest(token=header):
                response = self.get_user(self.user1.id, header)
                self.assert401(response)
                self.assertEqual(response.json, {"error": "invalid_token"})
                self.assertIn("Bearer", response.headers["WWW-Authenticate"])

    def test_unknown_and_deleted_users(self):
        token = self.client_token()
        self.user1.delete()
        db.session.commit()

        for user_id in (self.user1.id, self.user2.id + 1000):
            with self.subTest(user_id=user_id):
                response = self.get_user(user_id, token)
                self.assert404(response)
                self.assertEqual(response.json, {"error": "user_not_found"})

    def test_rate_limited_per_client(self):
        token = self.client_token()
        with patch.dict(self.app.config, USERS_READ_RATE_LIMIT_PER_CLIENT=1):
            self.assert200(self.get_user(self.user1.id, token))
            response = self.get_user(self.user1.id, token)
            self.assertEqual(response.status_code, 429)
            self.assertIn("Retry-After", response.headers)

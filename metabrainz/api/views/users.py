from flask import Blueprint, current_app, g, jsonify

from metabrainz.decorators import nocache
from metabrainz.model.user import User
from metabrainz.oauth.bearer import require_bearer_token
from metabrainz.rate_limit import rate_limit

api_users_bp = Blueprint("api_users", __name__)

USERS_READ_SCOPE = "metabrainz:users:read"


def _users_read_rate_limit_policy():
    g.access_token = require_bearer_token()
    return (
        f"client:{g.access_token.client_id}",
        current_app.config.get("USERS_READ_RATE_LIMIT_PER_CLIENT", 600),
    )


def _insufficient_scope(description):
    return jsonify({"error": "insufficient_scope", "error_description": description}), 403, {
        "WWW-Authenticate": f'Bearer error="insufficient_scope", scope="{USERS_READ_SCOPE}"',
    }


@api_users_bp.route("/<int:user_id>")
@nocache
@rate_limit("users_read", _users_read_rate_limit_policy)
def get_user(user_id):
    token = g.access_token
    if token.user_id is not None:
        return _insufficient_scope("Only application tokens issued by the client credentials grant may read users.")
    if USERS_READ_SCOPE not in token.get_scope():
        return _insufficient_scope(f"The access token does not have the '{USERS_READ_SCOPE}' scope.")

    user = User.get(id=user_id)
    if user is None or user.deleted:
        return jsonify({"error": "user_not_found"}), 404

    confirmed = user.is_email_confirmed()
    return jsonify({
        "user_id": user.id,
        "username": user.name,
        "email": user.email,
        "email_confirmed_at": user.email_confirmed_at.isoformat()
        if confirmed and user.email_confirmed_at else None,
        "member_since": user.member_since.isoformat() if user.member_since else None,
    })

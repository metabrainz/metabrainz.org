from flask import abort, jsonify, make_response, request

from metabrainz.model import db, OAuth2AccessToken


def require_bearer_token():
    parts = request.headers.get("Authorization", "").split()
    token = None
    if len(parts) == 2 and parts[0].lower() == "bearer":
        token = db.session.query(OAuth2AccessToken).filter_by(access_token=parts[1]).first()
    if token is None or token.is_expired() or token.is_revoked():
        abort(make_response(jsonify({"error": "invalid_token"}), 401, {
            "WWW-Authenticate": 'Bearer error="invalid_token"',
        }))
    return token

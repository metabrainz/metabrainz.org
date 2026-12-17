BEGIN;

INSERT INTO oauth.scope (name, description, restricted)
    VALUES ('metabrainz:users:read', 'Read any user''s account details.', TRUE);

COMMIT;

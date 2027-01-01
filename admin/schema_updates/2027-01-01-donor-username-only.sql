BEGIN;

-- Keep both protected choices anonymous to readers that predate this column.
ALTER TABLE payment
    ADD COLUMN show_username_only BOOLEAN NOT NULL DEFAULT FALSE,
    ADD CONSTRAINT payment_username_only_check CHECK (
        NOT show_username_only OR (is_donation IS TRUE AND anonymous IS TRUE)
    );

COMMIT;

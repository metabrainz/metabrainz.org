-- Allows us to set an email as un-verified when the emails bounce
ALTER TABLE "user" ADD COLUMN email_bounced_at TIMESTAMP WITH TIME ZONE;
-- Add moderation action for marking an email as unverified
ALTER TYPE moderation_action_type ADD VALUE 'unverify_email';

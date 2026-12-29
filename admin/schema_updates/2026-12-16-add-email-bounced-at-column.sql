-- Allows us to set an email as un-verified when the emails bounce
ALTER TABLE "user" ADD COLUMN email_bounced_at TIMESTAMP WITH TIME ZONE;
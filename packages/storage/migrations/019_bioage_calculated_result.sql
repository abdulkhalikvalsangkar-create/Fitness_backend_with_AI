-- Record the biological-age model's own result against the week whose
-- stored inputs produced it, so "what was my biological age that week" is
-- a read of this table, not something only ever returned once in an API
-- response and then lost.

ALTER TABLE bioage_weekly_input
  ADD COLUMN IF NOT EXISTS calculated_bio_age DECIMAL(5,1) NULL AFTER sleep_hours;

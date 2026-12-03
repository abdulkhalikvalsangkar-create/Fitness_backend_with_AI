-- Who said it, on the chat history itself, and thumbs up / down on replies.

ALTER TABLE conversation_turn ADD COLUMN IF NOT EXISTS user_name VARCHAR(191) NULL;

-- Chats saved before this column existed get the name the user has now.
UPDATE conversation_turn t
  JOIN user_profile p ON p.user_id = t.user_id
   SET t.user_name = p.display_name
 WHERE t.user_name IS NULL;

-- One rating per assistant reply. Question and answer are copied at the time of
-- rating so the row can be read on its own.
CREATE TABLE IF NOT EXISTS chat_feedback (
  turn_id     VARCHAR(64)   NOT NULL,
  user_id     VARCHAR(64)   NOT NULL,
  user_name   VARCHAR(191)  NULL,
  question    MEDIUMTEXT    NULL,
  answer      MEDIUMTEXT    NULL,
  rating      VARCHAR(8)    NOT NULL,   -- up | down
  reason_code VARCHAR(32)   NULL,
  reason      VARCHAR(1000) NULL,
  created_at  DATETIME(3)   NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  updated_at  DATETIME(3)   NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (turn_id),
  KEY ix_feedback_user (user_id),
  KEY ix_feedback_rating (rating, updated_at),
  CONSTRAINT fk_feedback_user FOREIGN KEY (user_id) REFERENCES app_user (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Last.fm usernames are case-insensitive, but rows created before the app
-- lowercased its input kept their capitals, so lookups could not find them.
-- merges each set of case variants into one lowercase account, then adds the
-- check that keeps it that way. apply by hand, command in README.md. safe to
-- re-run.
BEGIN;

-- an hourly sync writing mid-merge could add rows to an account being deleted
LOCK TABLE users, scrobbles, recommendations, artist_feedback
    IN SHARE ROW EXCLUSIVE MODE;

-- keep the variant that is already lowercase, else the oldest
CREATE TEMP TABLE username_merge ON COMMIT DROP AS
SELECT id AS old_id,
       first_value(id) OVER (
           PARTITION BY lower(lastfm_username)
           ORDER BY (lastfm_username = lower(lastfm_username)) DESC, id
       ) AS keep_id
FROM users;
DELETE FROM username_merge WHERE old_id = keep_id;

INSERT INTO scrobbles (user_id, artist_name, track_name, album_name, listened_at)
SELECT m.keep_id, s.artist_name, s.track_name, s.album_name, s.listened_at
FROM scrobbles s JOIN username_merge m ON m.old_id = s.user_id
ON CONFLICT (user_id, track_name, listened_at) DO NOTHING;

-- the kept account's own verdict wins
INSERT INTO artist_feedback (user_id, artist_name, verdict, expanded_at)
SELECT m.keep_id, f.artist_name, f.verdict, f.expanded_at
FROM artist_feedback f JOIN username_merge m ON m.old_id = f.user_id
ORDER BY f.user_id
ON CONFLICT (user_id, lower(artist_name)) DO NOTHING;

-- the older mark, so the next sync re-reads any stretch only one variant had.
-- LEAST skips nulls, so a variant that never finished a sync does not count.
UPDATE users u
SET last_synced_at = LEAST(u.last_synced_at, d.oldest)
FROM (
    SELECT m.keep_id, MIN(o.last_synced_at) AS oldest
    FROM username_merge m JOIN users o ON o.id = m.old_id
    GROUP BY m.keep_id
) d
WHERE u.id = d.keep_id;

-- recommendations are a cache the hourly pass rebuilds, so they are not moved
DELETE FROM recommendations WHERE user_id IN (SELECT old_id FROM username_merge);
DELETE FROM artist_feedback WHERE user_id IN (SELECT old_id FROM username_merge);
DELETE FROM scrobbles       WHERE user_id IN (SELECT old_id FROM username_merge);
DELETE FROM users           WHERE id      IN (SELECT old_id FROM username_merge);

UPDATE users SET lastfm_username = lower(lastfm_username)
WHERE lastfm_username <> lower(lastfm_username);

ALTER TABLE users DROP CONSTRAINT IF EXISTS users_lastfm_username_lowercase;
ALTER TABLE users ADD CONSTRAINT users_lastfm_username_lowercase
    CHECK (lastfm_username = lower(lastfm_username));

COMMIT;

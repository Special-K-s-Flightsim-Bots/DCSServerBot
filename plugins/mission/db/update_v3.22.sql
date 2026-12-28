-- Remove ghost history rows: an archive row whose ban is still live in bans
-- (same ucid, banned_at and server).
DELETE FROM bans_hist h
 WHERE EXISTS (
   SELECT 1 FROM bans b
    WHERE b.ucid = h.ucid
      AND b.banned_at = h.banned_at
      AND COALESCE(b.server_name, '') = COALESCE(h.server_name, '')
 );

CREATE OR REPLACE FUNCTION bans_hist_change()
RETURNS trigger
AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.banned_at = NEW.banned_at
       AND NEW.banned_until > (NOW() AT TIME ZONE 'utc') THEN
        RETURN NEW;
    END IF;
    INSERT INTO bans_hist(ucid, banned_by, reason, banned_at, banned_until, auto_unban, server_name)
    SELECT OLD.ucid, OLD.banned_by, OLD.reason, OLD.banned_at, (NOW() AT TIME ZONE 'utc'), (OLD.banned_until < (now() AT TIME ZONE 'utc')), OLD.server_name
	ON CONFLICT DO NOTHING;
    RETURN NEW;
END;
$$ LANGUAGE 'plpgsql';

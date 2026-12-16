-- T40: a `format: long` release is a YouTube video of over 180 and up to 900 seconds;
-- every other reel stays 3-90 seconds. project_items_check2 is 0021's duration check.
ALTER TABLE project_items
    ADD COLUMN long_format boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT project_items_long_format_check CHECK (NOT long_format OR kind = 'reel'),
    DROP CONSTRAINT project_items_check2,
    ADD CONSTRAINT project_items_duration_check CHECK (
        kind <> 'reel' OR (
            duration IS NOT NULL AND CASE
                WHEN long_format THEN duration > 180 AND duration <= 900
                ELSE duration BETWEEN 3 AND 90
            END
        )
    );

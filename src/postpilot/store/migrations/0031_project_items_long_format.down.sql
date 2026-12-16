-- Fails while a long video is stored: 0021's duration check takes 3-90 seconds only.
ALTER TABLE project_items
    DROP CONSTRAINT project_items_duration_check,
    DROP CONSTRAINT project_items_long_format_check,
    ADD CONSTRAINT project_items_check2 CHECK (
        kind <> 'reel' OR (duration IS NOT NULL AND duration BETWEEN 3 AND 90)
    ),
    DROP COLUMN long_format;

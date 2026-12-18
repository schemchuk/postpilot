-- T43: a reel's English caption and title for the lang "en" accounts (ADR 028
-- amendment 2026-12-18). An English-only release keeps post_de empty.
ALTER TABLE project_items
    ADD COLUMN post_en text,
    ADD COLUMN title_en text;

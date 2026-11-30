ALTER TABLE tiktok_settings ADD COLUMN channel text NOT NULL DEFAULT 'tiktok';
ALTER TABLE tiktok_settings DROP CONSTRAINT tiktok_settings_pkey;
ALTER TABLE tiktok_settings ADD PRIMARY KEY (item_id, channel);

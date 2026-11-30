DELETE FROM tiktok_settings WHERE channel <> 'tiktok';
ALTER TABLE tiktok_settings DROP CONSTRAINT tiktok_settings_pkey;
ALTER TABLE tiktok_settings DROP COLUMN channel;
ALTER TABLE tiktok_settings ADD PRIMARY KEY (item_id);

-- Add AntiFraud attempt status (`С первой попытки` / `Повтор` / `Нет ответа` / `Не тип number`)
-- and per-server-role reply delay columns (`Dev AF`, `Prod AF`, `Parking`) to `block_smg_cdr.cdr_details`.

ALTER TABLE block_smg_cdr.cdr_details
    ADD COLUMN IF NOT EXISTS antifraud_attempt_status TEXT,
    ADD COLUMN IF NOT EXISTS af_delay_dev TEXT,
    ADD COLUMN IF NOT EXISTS af_delay_prod TEXT,
    ADD COLUMN IF NOT EXISTS af_delay_parking TEXT;

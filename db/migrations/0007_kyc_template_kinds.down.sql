DELETE FROM dd_templates WHERE kind IN ('wolfsberg_kyc','big4_kyc');
ALTER TABLE dd_templates DROP CONSTRAINT IF EXISTS dd_templates_kind_check;
ALTER TABLE dd_templates ADD CONSTRAINT dd_templates_kind_check
    CHECK (kind IN ('sac_ipo','cicpa_1323','kyb_ubo','generic_dd','custom'));

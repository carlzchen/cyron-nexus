-- Wolfsberg 与四大事务所结构的 KYC 报告模板（用户在导出时可选）。
ALTER TABLE dd_templates DROP CONSTRAINT IF EXISTS dd_templates_kind_check;
ALTER TABLE dd_templates ADD CONSTRAINT dd_templates_kind_check
    CHECK (kind IN ('sac_ipo','cicpa_1323','kyb_ubo','generic_dd','wolfsberg_kyc','big4_kyc','custom'));

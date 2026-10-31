-- 精选层/北交所招股书标题是「公开发行说明书」，早期采集把它归成了 other，规则因此缺少股东/客户/供应商事实。
UPDATE documents
SET doc_type = CASE
        WHEN title LIKE '%注册稿%' THEN 'prospectus_registration'
        WHEN title LIKE '%上会稿%' OR title LIKE '%审议稿%' THEN 'prospectus_hearing'
        ELSE 'prospectus_filing'
    END,
    updated_at = now()
WHERE doc_type = 'other'
  AND title LIKE '%公开发行说明书%';

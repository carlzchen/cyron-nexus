UPDATE documents
SET doc_type = 'other', updated_at = now()
WHERE doc_type IN ('prospectus_filing', 'prospectus_hearing', 'prospectus_registration')
  AND title LIKE '%公开发行说明书%';

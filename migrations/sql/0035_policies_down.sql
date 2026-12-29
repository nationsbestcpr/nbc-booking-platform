DELETE FROM policy_versions WHERE version = '2026-12' AND kind IN ('booking_terms', 'instructor_course_terms', 'refund_transfer_rules')
  AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.terms_version_id = policy_versions.id);

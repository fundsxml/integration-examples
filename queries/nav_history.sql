-- NAV per share of one share class: as known today vs. as known at an earlier point in time.
-- Rows are never overwritten; a correction (AMEND) only sets replaced_by_delivery_id.
--   psql -v isin=ATXMPLF03032 -v as_of='2025-11-04 12:00' -f queries/nav_history.sql
\if :{?isin} \else \set isin ATXMPLF03032 \endif
\if :{?as_of} \else \set as_of now() \endif

\echo 'As known today'
SELECT p.nav_date, p.value, p.currency, d.unique_document_id AS delivered_by
FROM price p
JOIN share_class s ON s.share_class_id = p.share_class_id
JOIN delivery d    ON d.delivery_id = p.delivery_id
WHERE s.isin = :'isin' AND p.replaced_by_delivery_id IS NULL
ORDER BY p.nav_date DESC
LIMIT 3;

\echo 'As known at' :'as_of'
SELECT p.nav_date, p.value, p.currency, d.unique_document_id AS delivered_by,
       r.unique_document_id AS replaced_by
FROM price p
JOIN share_class s   ON s.share_class_id = p.share_class_id
JOIN delivery d      ON d.delivery_id = p.delivery_id
LEFT JOIN delivery r ON r.delivery_id = p.replaced_by_delivery_id
WHERE s.isin = :'isin'
  AND d.received_at <= :'as_of'::timestamptz                       -- already delivered then
  AND (r.delivery_id IS NULL OR r.received_at > :'as_of'::timestamptz)  -- and not yet replaced
ORDER BY p.nav_date DESC
LIMIT 3;

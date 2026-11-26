-- Deliveries overview: who sent what for which date, and how far it got.
SELECT d.delivery_id AS id, d.data_supplier AS partner, d.unique_document_id, d.data_operation AS op,
       d.related_document_id AS related, d.content_date, d.status,
       to_char(d.received_at, 'YYYY-MM-DD HH24:MI:SS') AS received
FROM delivery d
ORDER BY d.received_at;

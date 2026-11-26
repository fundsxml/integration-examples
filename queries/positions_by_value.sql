-- Current positions of one fund, largest first.
--   psql -v fund='Multi Asset' -f queries/positions_by_value.sql
\if :{?fund} \else \set fund 'Multi Asset' \endif
SELECT a.name, a.asset_type,
       coalesce(isin.value, '-')   AS isin,
       pos.position_type,
       pos.quantity,
       pos.total_value, pos.currency,
       pos.percentage              AS "weight %"
FROM fund f
JOIN portfolio p  ON p.fund_id = f.fund_id AND p.replaced_by_delivery_id IS NULL
JOIN position pos ON pos.portfolio_id = p.portfolio_id
JOIN asset a      ON a.asset_id = pos.asset_id
LEFT JOIN asset_identifier isin ON isin.asset_id = a.asset_id AND isin.scheme = 'ISIN'
WHERE f.name ILIKE '%' || :'fund' || '%' OR f.lei = :'fund'
ORDER BY pos.total_value DESC
LIMIT 10;

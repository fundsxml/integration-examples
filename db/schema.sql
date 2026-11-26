-- FundsXML integration example: a small, layered PostgreSQL model.
--
-- Layers:  delivery (landing, one row per received file)
--          -> fund / share_class / asset (master data, our own keys)
--          -> price / nav / portfolio / position (time series, versioned by delivery)
--
-- Versioning rule: rows are never updated in place. A newer delivery for the same
-- key, or an AMEND/DELETE of the original document, sets replaced_by_delivery_id.
-- "Current" = replaced_by_delivery_id IS NULL; history stays queryable.

CREATE TABLE delivery (
    delivery_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    unique_document_id  text NOT NULL UNIQUE,          -- ControlData/UniqueDocumentID: our idempotency key
    data_supplier       text NOT NULL,                 -- ControlData/DataSupplier/Short
    content_date        date NOT NULL,
    generated_at        timestamptz,                   -- ControlData/DocumentGenerated
    data_operation      text NOT NULL DEFAULT 'INITIAL' CHECK (data_operation IN ('INITIAL', 'AMEND', 'DELETE')),
    related_document_id text,                          -- the document an AMEND/DELETE refers to
    status              text NOT NULL DEFAULT 'loaded' CHECK (status IN ('loaded', 'checked', 'released')),
    file_name           text NOT NULL,
    received_at         timestamptz NOT NULL DEFAULT now(),
    raw                 xml                            -- the original file, for audit and re-processing
);
COMMENT ON TABLE delivery IS 'Landing layer: one row per received FundsXML file. unique_document_id makes loading idempotent.';

CREATE TABLE fund (
    fund_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    lei              text UNIQUE,                      -- natural key used to recognise the fund again
    name             text NOT NULL,
    currency         char(3) NOT NULL,
    parent_fund_id   bigint REFERENCES fund,           -- umbrella of a subfund (NULL for single funds)
    single_fund_flag boolean NOT NULL
);
COMMENT ON TABLE fund IS 'Fund master data with our own surrogate key; parent_fund_id models umbrella/subfund.';

CREATE TABLE share_class (
    share_class_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fund_id        bigint NOT NULL REFERENCES fund,
    isin           char(12) NOT NULL UNIQUE,
    name           text NOT NULL,
    currency       char(3) NOT NULL
);
COMMENT ON TABLE share_class IS 'Share classes of a fund, recognised by ISIN.';

CREATE TABLE price (
    price_id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    share_class_id          bigint NOT NULL REFERENCES share_class,
    nav_date                date NOT NULL,
    price_type              text NOT NULL,             -- PriceNature: OFFICIAL / ESTIMATED / TECHNICAL
    value                   numeric NOT NULL,          -- NavPrice
    currency                char(3) NOT NULL,
    delivery_id             bigint NOT NULL REFERENCES delivery,
    replaced_by_delivery_id bigint REFERENCES delivery
);
COMMENT ON TABLE price IS 'NAV per share. Versioned: a row is replaced, never overwritten.';
CREATE UNIQUE INDEX price_current ON price (share_class_id, nav_date, price_type) WHERE replaced_by_delivery_id IS NULL;

CREATE TABLE nav (
    nav_id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fund_id                 bigint NOT NULL REFERENCES fund,
    share_class_id          bigint REFERENCES share_class,  -- NULL = fund level
    nav_date                date NOT NULL,
    nature                  text NOT NULL,             -- TotalAssetNature
    amount                  numeric NOT NULL,          -- TotalNetAssetValue: an amount is never stored without its currency
    currency                char(3) NOT NULL,
    shares_outstanding      numeric,
    delivery_id             bigint NOT NULL REFERENCES delivery,
    replaced_by_delivery_id bigint REFERENCES delivery
);
COMMENT ON TABLE nav IS 'Total net assets per fund or share class and date; one row per currency reported.';
CREATE UNIQUE INDEX nav_current ON nav (fund_id, share_class_id, nav_date, currency) NULLS NOT DISTINCT
    WHERE replaced_by_delivery_id IS NULL;

CREATE TABLE asset (
    asset_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name       text NOT NULL,
    asset_type text NOT NULL,                          -- FundsXML AssetType code: EQ, BO, SC, OP, FU, AC, ...
    currency   char(3) NOT NULL,
    country    char(2),
    details    xml                                     -- AssetDetails as delivered (option, future, bond terms, ...)
);
COMMENT ON TABLE asset IS 'Securities and other instruments, with our own key. Found again via asset_identifier.';
COMMENT ON COLUMN asset.details IS 'The instrument-specific AssetDetails block, kept as XML instead of shredded: '
    'dozens of instrument types with their own fields, read as a whole and written back unchanged by the export.';

CREATE TABLE asset_identifier (
    asset_id bigint NOT NULL REFERENCES asset,
    scheme   text NOT NULL,                            -- ISIN, WKN, SEDOL, CUSIP, SUPPLIER (supplier/type/file id)
    value    text NOT NULL,
    PRIMARY KEY (asset_id, scheme),
    UNIQUE (scheme, value)
);
COMMENT ON TABLE asset_identifier IS 'All known identifiers of an asset. UNIQUE(scheme, value) makes every identifier point to one asset.';

CREATE TABLE portfolio (
    portfolio_id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fund_id                 bigint NOT NULL REFERENCES fund,
    nav_date                date NOT NULL,
    delivery_id             bigint NOT NULL REFERENCES delivery,
    replaced_by_delivery_id bigint REFERENCES delivery
);
COMMENT ON TABLE portfolio IS 'One holdings snapshot of a fund per date and delivery; positions hang off it.';
CREATE UNIQUE INDEX portfolio_current ON portfolio (fund_id, nav_date) WHERE replaced_by_delivery_id IS NULL;

CREATE TABLE position (
    portfolio_id  bigint NOT NULL REFERENCES portfolio,
    asset_id      bigint NOT NULL REFERENCES asset,
    position_type text NOT NULL,                       -- the Position child element: Equity, Bond, Future, ...
    total_value   numeric NOT NULL,                    -- TotalValue/Amount
    currency      char(3) NOT NULL,                    -- its ccy attribute
    percentage    numeric,                             -- TotalPercentage
    quantity      numeric                              -- Units / Nominal / Shares / Contracts
);
COMMENT ON TABLE position IS 'Holdings of a portfolio, resolved to our assets. Inherits the version of its portfolio.';
CREATE INDEX position_portfolio ON position (portfolio_id);

CREATE UNLOGGED TABLE position_staging (
    delivery_id    bigint NOT NULL,
    portfolio_id   bigint NOT NULL,
    file_unique_id text NOT NULL,                      -- Position/UniqueID: only valid inside this one file
    position_type  text NOT NULL,
    total_value    numeric NOT NULL,
    currency       char(3) NOT NULL,
    percentage     numeric,
    quantity       numeric
);
COMMENT ON TABLE position_staging IS 'Positions arrive before AssetMasterData in the file, so they wait here until the assets are known. Unlogged: throwaway rows.';

-- Reconciliation: positions must add up to the fund's net assets, weights to 100 %.
CREATE VIEW portfolio_reconciliation AS
SELECT p.portfolio_id, p.delivery_id, f.name AS fund, p.nav_date, f.currency,
       sum(pos.total_value) FILTER (WHERE pos.currency = f.currency) AS sum_positions,
       n.amount                                                      AS total_net_assets,
       sum(pos.percentage)                                           AS sum_weights,
       count(*)                                                      AS positions,
       coalesce(abs(sum(pos.total_value) FILTER (WHERE pos.currency = f.currency) - n.amount) <= 1.00
                AND abs(sum(pos.percentage) - 100) <= 0.05, false)   AS ok  -- tolerance: rounding per position
FROM portfolio p
JOIN fund f       ON f.fund_id = p.fund_id
JOIN position pos ON pos.portfolio_id = p.portfolio_id
LEFT JOIN nav n   ON n.fund_id = p.fund_id AND n.share_class_id IS NULL AND n.nav_date = p.nav_date
                 AND n.currency = f.currency AND n.replaced_by_delivery_id IS NULL
WHERE p.replaced_by_delivery_id IS NULL
GROUP BY p.portfolio_id, p.delivery_id, f.name, p.nav_date, f.currency, n.amount;
COMMENT ON VIEW portfolio_reconciliation IS 'Sum of positions vs. total net assets and sum of weights, per current portfolio.';

# FundsXML integration examples

A small reference implementation for the **"FundsXML in production"** training films: load FundsXML files into
a database, check them, and write FundsXML again — idempotent, versioned, validated.

**This is an example, not a product.** The code is short on purpose (a few hundred lines of Python and SQL),
and the comments explain *why* rather than *what*. Take the ideas, not the code.

- Films: <https://fundsxml.github.io/videos/>
- Sample data: [fundsxml/examples](https://github.com/fundsxml/examples) (`FundsXML_Files/4.2.9/realistic/`)
- Schema: [FundsXML 4.2.9 release](https://github.com/fundsxml/schema/releases/tag/4.2.9)

## Architecture

```mermaid
flowchart LR
    A[Source files<br/>FundsXML 4.2.9] --> B[Landing<br/>delivery + raw XML]
    B --> C[Loader<br/>check · validate · register<br/>stream · link · reconcile]
    C --> D[(PostgreSQL<br/>master data: fund · share_class · asset<br/>time series: price · nav · portfolio · position)]
    D --> E[Export<br/>streamed, schema order]
    E --> F[Validate<br/>XSD 1.1]
    F --> G[Deliver]
```

| Path | What it shows |
|---|---|
| `db/schema.sql` | Layered model with our own keys; every amount with its currency; rows replaced, never overwritten |
| `loader/load.py` | `check → validate → register → stream → link → reconcile → status`, one transaction per file, one log line per step |
| `export/export.py` | A FundsXML file for one fund and date, written with `lxml.etree.xmlfile` in strict schema order; `--amend` writes a correction |
| `queries/*.sql` | Positions by value, NAV as known today vs. as known at a date, deliveries overview, reconciliation |
| `tools/xsd11/` | XSD 1.1 validation with Xerces-J 2.12.2 (jars from Maven Central, checked by SHA-1) |

### Design decisions

- **Idempotent.** `ControlData/UniqueDocumentID` is unique in `delivery`. A file seen before is skipped, so
  loading the same directory twice is harmless.
- **Versioned.** `price`, `nav` and `portfolio` rows carry the delivery that brought them and the one that
  replaced them (`replaced_by_delivery_id`). The latest delivery for the same key wins; an `AMEND` or
  `DELETE` takes back everything its related document delivered. History stays queryable
  (`queries/nav_history.sql`).
- **Our own keys.** A FundsXML `UniqueID` is only valid inside one file. Positions are resolved to assets
  by ISIN (or WKN, SEDOL, CUSIP); an asset without any identifier gets the key
  *data supplier / asset type / file ID*. The export passes that key on as
  `<OtherID FreeType="SUPPLIER">`, so a correction finds the same asset again.
- **Flat memory.** The loader streams with `lxml.etree.iterparse` and clears every element after use;
  positions wait in `position_staging` because `AssetMasterData` comes after the portfolio in the file.
  The export streams with `lxml.etree.xmlfile` and server-side cursors.
- **Reconciled.** A delivery is `checked` only when the positions add up to the fund's net assets and the
  weights to 100 % (view `portfolio_reconciliation`); `--release` then releases it.
- **XSD 1.1.** The FundsXML 4.2.x schema declares XSD 1.1 (`vc:minVersion="1.1"`); `xmllint` and lxml
  only implement XSD 1.0, so validation runs [Xerces-J 2.12.2 (XSD 1.1 build)](tools/xsd11/validate.sh).

## Quick start

Requirements: Docker, Python 3.11+, Java 17+ (only for validation), `psql` (optional, for the queries).

```bash
docker compose up -d --wait                  # PostgreSQL 16 with db/schema.sql; POSTGRES_PORT=5433 to change the port
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# the schema (for validation) and the sample files
mkdir -p schemas/4.2.9 examples
curl -sSLfo schemas/4.2.9/FundsXML.xsd https://github.com/fundsxml/schema/releases/download/4.2.9/FundsXML.xsd
curl -sSLfo schemas/4.2.9/xmldsig-core-schema.xsd https://github.com/fundsxml/schema/releases/download/4.2.9/xmldsig-core-schema.xsd
for f in Global-Equity-Fund Euro-Bond-Fund Multi-Asset-Derivatives-Fund Fund-of-Funds; do
  curl -sSLfo examples/${f}_2025-10.xml \
    https://raw.githubusercontent.com/fundsxml/examples/main/FundsXML_Files/4.2.9/realistic/${f}_2025-10.xml
done
# (or point the loader at a local clone: python loader/load.py ~/fundsxml-examples/FundsXML_Files/4.2.9/realistic)

export FUNDSXML_XSD=schemas/4.2.9/FundsXML.xsd    # without it, validation is skipped with a warning
python loader/load.py --release examples/        # load
python loader/load.py examples/                  # again: every file is skipped

python export/export.py --fund "Multi Asset" --date 2025-10-31 --out out/multi-asset.xml
tools/xsd11/validate.sh "$FUNDSXML_XSD" out/multi-asset.xml

# a correction of the original delivery
python export/export.py --fund "Multi Asset" --date 2025-10-31 \
  --amend EXAMPLE-MULTI-ASSET-DERIVATIVES-FUND-2025-10 --out out/multi-asset-amend.xml
python loader/load.py --release out/multi-asset-amend.xml

export PGHOST=localhost PGUSER=fundsxml PGPASSWORD=fundsxml PGDATABASE=fundsxml
psql -f queries/deliveries.sql
psql -v fund='Multi Asset' -f queries/positions_by_value.sql
psql -v isin=ATXMPLF03032 -v as_of='2026-01-01 12:00' -f queries/nav_history.sql
psql -f queries/reconciliation.sql

docker compose down -v                           # stop and remove the database
```

The database connection comes from `DATABASE_URL`
(default `postgresql://fundsxml:fundsxml@localhost:5432/fundsxml`, harmless local defaults).
[CI](.github/workflows/ci.yml) runs exactly these steps against a PostgreSQL service container.

## What it deliberately leaves out

- **Most of the content.** Only funds, share classes, NAV prices, total net assets, the fund's direct
  positions and the asset master data (name, type, currency, country, identifiers) are loaded. Transactions,
  earnings, look-through (`PositionsDecomposed`), static data, breakdowns, regulatory reportings and
  `AssetDetails` are skipped — the export therefore writes a reduced file, not a copy of the input.
- **Umbrella funds.** The model has `fund.parent_fund_id`, but the loader only reads `SingleFund`
  (`Subfunds` work the same way and would double the code).
- **Partner management** (who may send what), a release workflow with four-eyes approval, alerting,
  retries, scheduling, an error queue and storing large originals outside the database.
- **Visibility by status.** Data of a delivery is current as soon as it is loaded; a real system would
  show consumers only `released` deliveries (and keep a failed reconciliation out of their view).
- **Fund master data history.** Names and currencies of funds, share classes and assets are overwritten
  by the latest file; only the time series are versioned.
- **Performance tuning.** Batched inserts are enough for files of this size; for millions of positions use
  `COPY` into the staging table.

## License

[Apache-2.0](LICENSE). The sample files are synthetic; no identifier belongs to a real company, fund or
security.

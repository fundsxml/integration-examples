"""Load FundsXML 4.2.x files into PostgreSQL.

An example, not a product: it shows the steps a production loader needs in as little code
as possible.  Per file:  check -> validate -> register -> stream -> link -> reconcile -> status

    python loader/load.py [--xsd schemas/4.2.9/FundsXML.xsd] [--release] FILE_OR_DIR...
"""
import argparse
import logging
import os
import subprocess
import sys
from pathlib import Path

import psycopg
from lxml import etree

DSN = os.environ.get("DATABASE_URL", "postgresql://fundsxml:fundsxml@localhost:5432/fundsxml")
VALIDATOR = Path(__file__).resolve().parent.parent / "tools" / "xsd11" / "validate.sh"
log = logging.getLogger("load")

# The one child of <Position> that says what it is (a choice in the schema) ...
POSITION_TYPES = {"Equity", "Bond", "ShareClass", "Warrant", "Certificate", "Option", "Future",
                  "FXForward", "Swap", "Repo", "FixedTimeDeposit", "CallMoney", "Account", "Fee",
                  "RealEstate", "REIT", "Loan", "Right", "Commodity", "PrivateEquity", "CommercialPaper"}
# ... and where it keeps the quantity: <Equity><Units>, <Bond><Nominal>, <Future><Contracts>, ...
QUANTITY_TAGS = ("Units", "Nominal", "Shares", "Contracts")
# Identifier elements we keep, and the scheme we store them under.
ID_SCHEMES = {"ISIN": "ISIN", "GermanWKN": "WKN", "SEDOL": "SEDOL", "CUSIP": "CUSIP",
              "OtherID[@FreeType='SUPPLIER']": "SUPPLIER"}  # our key for assets without ISIN, see export

# Big blocks this example does not load; dropped as soon as their end tag is read.
SKIPPED = {"FundStaticData", "SingleFundStaticData", "Transactions", "Earnings", "PositionsDecomposed",
           "BreakDowns", "RiskCodes", "RegulatoryReportings", "CountrySpecificData"}


class Rejected(Exception):
    """The file must not be loaded; the message says why."""


# ------------------------------------------------------------------ check / validate

def read_control_data(path):
    """Read only ControlData, the first lines of the file, not the whole file."""
    for _, elem in etree.iterparse(str(path), events=("end",), tag="ControlData"):
        if elem.getparent().tag != "FundsXML4":
            raise Rejected("root element is not FundsXML4")
        return {
            "unique_document_id": elem.findtext("UniqueDocumentID"),
            "generated_at": elem.findtext("DocumentGenerated"),
            "content_date": elem.findtext("ContentDate"),
            "version": elem.findtext("Version") or "",
            "data_supplier": elem.findtext("DataSupplier/Short"),
            "data_operation": elem.findtext("DataOperation") or "INITIAL",
            "related_document_id": elem.findtext("RelatedDocumentIDs/RelatedDocumentID"),
        }
    raise Rejected("no ControlData")


def validate(path, xsd):
    """XSD 1.1 validation runs as a separate (Java) process: lxml only implements XSD 1.0."""
    if not xsd:
        log.warning("validate   skipped: no --xsd given (FundsXML needs an XSD 1.1 validator)")
        return
    result = subprocess.run([str(VALIDATOR), xsd, str(path)], capture_output=True, text=True)
    if result.returncode != 0:
        raise Rejected("schema validation failed:\n" + result.stdout + result.stderr)
    log.info("validate   ok: valid against %s (XSD 1.1)", xsd)


# ------------------------------------------------------------------ register

def register_delivery(cur, path, ctl):
    """Idempotency: a UniqueDocumentID we already have is skipped, never loaded twice."""
    cur.execute("SELECT status FROM delivery WHERE unique_document_id = %s", (ctl["unique_document_id"],))
    if row := cur.fetchone():
        return None, row[0]
    cur.execute(
        """INSERT INTO delivery (unique_document_id, data_supplier, content_date, generated_at,
                                 data_operation, related_document_id, file_name, raw)
           VALUES (%s, %s, %s, %s, %s, %s, %s, XMLPARSE(DOCUMENT %s)) RETURNING delivery_id""",
        (ctl["unique_document_id"], ctl["data_supplier"], ctl["content_date"], ctl["generated_at"],
         ctl["data_operation"], ctl["related_document_id"], path.name, path.read_text(encoding="utf-8")))
    return cur.fetchone()[0], None


def replace_related(cur, delivery_id, ctl):
    """AMEND and DELETE take back everything the related document delivered. History is kept."""
    cur.execute("SELECT delivery_id FROM delivery WHERE unique_document_id = %s", (ctl["related_document_id"],))
    related = cur.fetchone()
    if related is None:
        raise Rejected(f"{ctl['data_operation']} refers to unknown document {ctl['related_document_id']}")
    replaced = {}
    for table in ("price", "nav", "portfolio"):
        cur.execute(f"UPDATE {table} SET replaced_by_delivery_id = %s "
                    "WHERE delivery_id = %s AND replaced_by_delivery_id IS NULL", (delivery_id, related[0]))
        replaced[table] = cur.rowcount
    log.info("register   %s of %s: rows marked replaced %s",
             ctl["data_operation"], ctl["related_document_id"], replaced)


def supersede(cur, table, delivery_id, **key):
    """Latest delivery wins: a current row with the same key is marked replaced, not overwritten."""
    where = " AND ".join(f"{col} IS NOT DISTINCT FROM %s" for col in key)
    cur.execute(f"UPDATE {table} SET replaced_by_delivery_id = %s "
                f"WHERE {where} AND replaced_by_delivery_id IS NULL", (delivery_id, *key.values()))


# ------------------------------------------------------------------ stream

class FileLoader:
    """Writes the parts of one file to the database while lxml streams through it."""

    def __init__(self, cur, delivery_id, supplier):
        self.cur, self.delivery_id, self.supplier = cur, delivery_id, supplier
        self.fund_id = self.portfolio_id = None
        self.staged = []
        self.counts = dict.fromkeys(("funds", "share classes", "prices", "positions", "assets"), 0)
        # FundsXML UniqueIDs are only valid inside one file: this table maps them to our asset_id.
        cur.execute("CREATE TEMP TABLE file_asset (file_unique_id text PRIMARY KEY, asset_id bigint) "
                    "ON COMMIT DROP")
        fund = "FundsXML4/Funds/Fund"
        self.handlers = {
            f"{fund}/SingleFundFlag": self.fund,  # Identifiers, Names, Currency are complete here
            f"{fund}/FundDynamicData/TotalAssetValues/TotalAssetValue": self.fund_nav,
            f"{fund}/FundDynamicData/Portfolios/Portfolio/NavDate": self.portfolio,
            f"{fund}/FundDynamicData/Portfolios/Portfolio/Positions/Position": self.position,
            f"{fund}/SingleFund/ShareClasses/ShareClass": self.share_class,
            "FundsXML4/AssetMasterData/Asset": self.asset,
        }

    def stream(self, path):
        """One pass, flat memory: handle an element at its end tag, then throw it away."""
        stack = []
        for event, elem in etree.iterparse(str(path), events=("start", "end")):
            if event == "start":
                stack.append(elem.tag)
                continue
            handler = self.handlers.get("/".join(stack))
            stack.pop()
            if handler:
                handler(elem)
                elem.clear()                        # free the subtree ...
                while elem.getprevious() is not None:
                    del elem.getparent()[0]         # ... and the siblings we are done with
            elif elem.tag in SKIPPED:
                elem.clear()
        self.flush()

    def fund(self, elem):
        f = elem.getparent()
        self.cur.execute(
            """INSERT INTO fund (lei, name, currency, single_fund_flag) VALUES (%s, %s, %s, %s)
               ON CONFLICT (lei) DO UPDATE SET name = EXCLUDED.name, currency = EXCLUDED.currency
               RETURNING fund_id""",
            (f.findtext("Identifiers/LEI"), f.findtext("Names/OfficialName"), f.findtext("Currency"),
             f.findtext("SingleFundFlag") == "true"))
        self.fund_id = self.cur.fetchone()[0]
        self.counts["funds"] += 1

    def fund_nav(self, tav):
        self.nav(tav, share_class_id=None)

    def nav(self, tav, share_class_id):
        """One row per currency: a hedged class reports its net assets in two currencies."""
        for amount in tav.iterfind("TotalNetAssetValue/Amount"):
            key = dict(fund_id=self.fund_id, share_class_id=share_class_id,
                       nav_date=tav.findtext("NavDate"), currency=amount.get("ccy"))
            supersede(self.cur, "nav", self.delivery_id, **key)
            self.cur.execute(
                """INSERT INTO nav (fund_id, share_class_id, nav_date, currency, nature, amount,
                                    shares_outstanding, delivery_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (*key.values(), tav.findtext("TotalAssetNature"), amount.text,
                 tav.findtext("SharesOutstanding"), self.delivery_id))

    def portfolio(self, nav_date):
        supersede(self.cur, "portfolio", self.delivery_id, fund_id=self.fund_id, nav_date=nav_date.text)
        self.cur.execute("INSERT INTO portfolio (fund_id, nav_date, delivery_id) VALUES (%s, %s, %s) "
                         "RETURNING portfolio_id", (self.fund_id, nav_date.text, self.delivery_id))
        self.portfolio_id = self.cur.fetchone()[0]

    def position(self, pos):
        """Positions come before AssetMasterData in the file: stage them, link them at the end."""
        amount = pos.find("TotalValue/Amount")
        detail = next(child for child in pos if child.tag in POSITION_TYPES)
        quantity = next((detail.findtext(t) for t in QUANTITY_TAGS if detail.find(t) is not None), None)
        self.staged.append((self.delivery_id, self.portfolio_id, pos.findtext("UniqueID"), detail.tag,
                            amount.text, amount.get("ccy"), pos.findtext("TotalPercentage"), quantity))
        if len(self.staged) >= 1000:
            self.flush()

    def flush(self):
        self.cur.executemany(
            """INSERT INTO position_staging (delivery_id, portfolio_id, file_unique_id, position_type,
                                             total_value, currency, percentage, quantity)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""", self.staged)
        self.counts["positions"] += len(self.staged)
        self.staged.clear()

    def share_class(self, sc):
        self.cur.execute(
            """INSERT INTO share_class (fund_id, isin, name, currency) VALUES (%s, %s, %s, %s)
               ON CONFLICT (isin) DO UPDATE SET name = EXCLUDED.name RETURNING share_class_id""",
            (self.fund_id, sc.findtext("Identifiers/ISIN"), sc.findtext("Names/OfficialName"),
             sc.findtext("Currency")))
        share_class_id = self.cur.fetchone()[0]
        for p in sc.iterfind("Prices/Price"):
            key = dict(share_class_id=share_class_id, nav_date=p.findtext("NavDate"),
                       price_type=p.findtext("PriceNature"))
            supersede(self.cur, "price", self.delivery_id, **key)
            self.cur.execute("INSERT INTO price (share_class_id, nav_date, price_type, value, currency, "
                             "delivery_id) VALUES (%s, %s, %s, %s, %s, %s)",
                             (*key.values(), p.findtext("NavPrice"), p.findtext("PriceCurrency"), self.delivery_id))
            self.counts["prices"] += 1
        for tav in sc.iterfind("TotalAssetValues/TotalAssetValue"):
            self.nav(tav, share_class_id)
        self.counts["share classes"] += 1

    def asset(self, a):
        asset_id = resolve_asset(self.cur, a, self.supplier)
        self.cur.execute("INSERT INTO file_asset VALUES (%s, %s)", (a.findtext("UniqueID"), asset_id))
        self.counts["assets"] += 1


def asset_keys(asset, supplier):
    """Identifiers first. Without any, the file's own UniqueID is all we have; it only means
    something together with who sent it, so the key becomes supplier/asset type/ID."""
    keys = [(scheme, asset.findtext(f"Identifiers/{tag}")) for tag, scheme in ID_SCHEMES.items()]
    keys = [(scheme, value) for scheme, value in keys if value]
    if not keys:
        keys.append(("SUPPLIER", f"{supplier}/{asset.findtext('AssetType')}/{asset.findtext('UniqueID')}"))
    return keys


def resolve_asset(cur, asset, supplier):
    """Find the asset by any of its identifiers, or create it. Returns our asset_id."""
    keys = asset_keys(asset, supplier)
    cur.execute("SELECT asset_id FROM asset_identifier "
                "WHERE (scheme, value) IN (SELECT * FROM unnest(%s::text[], %s::text[]))",
                ([s for s, _ in keys], [v for _, v in keys]))
    details = asset.find("AssetDetails")
    details = etree.tostring(details, encoding="unicode") if details is not None else None
    if row := cur.fetchone():
        asset_id = row[0]
        if details is not None:   # the latest delivery's terms win (e.g. a corrected strike)
            cur.execute("UPDATE asset SET details = %s::xml WHERE asset_id = %s", (details, asset_id))
    else:
        cur.execute("INSERT INTO asset (name, asset_type, currency, country, details) "
                    "VALUES (%s, %s, %s, %s, %s::xml) RETURNING asset_id",
                    (asset.findtext("Name"), asset.findtext("AssetType"),
                     asset.findtext("Currency"), asset.findtext("Country"), details))
        asset_id = cur.fetchone()[0]
    cur.executemany("INSERT INTO asset_identifier VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                    [(asset_id, s, v) for s, v in keys])
    return asset_id


# ------------------------------------------------------------------ link / reconcile

def link_positions(cur, delivery_id):
    """Turn staged positions into real ones by joining the file's IDs to our assets."""
    cur.execute("""INSERT INTO position (portfolio_id, asset_id, position_type, total_value, currency,
                                         percentage, quantity)
                   SELECT s.portfolio_id, fa.asset_id, s.position_type, s.total_value, s.currency,
                          s.percentage, s.quantity
                   FROM position_staging s JOIN file_asset fa USING (file_unique_id)
                   WHERE s.delivery_id = %s""", (delivery_id,))
    linked = cur.rowcount
    cur.execute("DELETE FROM position_staging WHERE delivery_id = %s", (delivery_id,))
    if cur.rowcount != linked:
        raise Rejected(f"{cur.rowcount - linked} positions reference no asset in AssetMasterData")
    return linked


def reconcile(cur, delivery_id):
    cur.execute("SELECT fund, nav_date, currency, sum_positions, total_net_assets, sum_weights, ok "
                "FROM portfolio_reconciliation WHERE delivery_id = %s", (delivery_id,))
    rows = cur.fetchall()
    for fund, nav_date, ccy, total, tna, weights, ok in rows:
        log.log(logging.INFO if ok else logging.WARNING,
                "reconcile  %s %s: positions %s vs net assets %s %s, weights %s %% -> %s",
                fund, nav_date, total, tna, ccy, weights, "ok" if ok else "MISMATCH")
    return all(ok for *_, ok in rows)


# ------------------------------------------------------------------ one file

def load_file(conn, path, xsd, release):
    log.info("file       %s", path.name)
    ctl = read_control_data(path)
    log.info("check      %s, %s, content date %s, from %s",
             ctl["unique_document_id"], ctl["data_operation"], ctl["content_date"], ctl["data_supplier"])
    if not ctl["version"].startswith("4."):
        raise Rejected(f"unsupported FundsXML version {ctl['version']!r}")
    validate(path, xsd)
    with conn.transaction(), conn.cursor() as cur:   # one transaction per file: all or nothing
        delivery_id, status = register_delivery(cur, path, ctl)
        if delivery_id is None:
            log.info("register   skipped: already loaded (status %s)", status)
            return
        log.info("register   delivery %d", delivery_id)
        if ctl["data_operation"] in ("AMEND", "DELETE"):
            replace_related(cur, delivery_id, ctl)
        if ctl["data_operation"] != "DELETE":           # a DELETE brings no new data
            loader = FileLoader(cur, delivery_id, ctl["data_supplier"])
            loader.stream(path)
            log.info("stream     %s", ", ".join(f"{n} {k}" for k, n in loader.counts.items()))
            log.info("link       %d positions linked to assets", link_positions(cur, delivery_id))
        status = ("released" if release else "checked") if reconcile(cur, delivery_id) else "loaded"
        cur.execute("UPDATE delivery SET status = %s WHERE delivery_id = %s", (status, delivery_id))
        log.info("status     %s", status)


def files(args):
    for arg in map(Path, args):
        yield from sorted(arg.glob("*.xml")) if arg.is_dir() else [arg]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+", help="FundsXML files or directories with *.xml")
    ap.add_argument("--xsd", default=os.environ.get("FUNDSXML_XSD"), help="schema for XSD 1.1 validation")
    ap.add_argument("--release", action="store_true", help="release deliveries that pass reconciliation")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    failed = 0
    with psycopg.connect(DSN, autocommit=True) as conn:
        for path in files(args.paths):
            try:
                load_file(conn, path, args.xsd, args.release)
            except Rejected as e:
                log.error("rejected   %s: %s", path.name, e)
                failed += 1
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

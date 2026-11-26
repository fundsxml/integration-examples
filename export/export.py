"""Write a FundsXML 4.2.9 file for one fund and date from the database.

The file is streamed with lxml's incremental writer (etree.xmlfile): the outer structure
is opened and closed in schema order, each record (share class, position, asset) is built
as a small element and written at once, so memory stays flat however big the portfolio.

    python export/export.py --fund "Multi Asset" --date 2025-10-31 [--amend DOCUMENT_ID] [--out FILE]
"""
import argparse
import os
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal

import psycopg
from psycopg.rows import dict_row
from lxml import etree

DSN = os.environ.get("DATABASE_URL", "postgresql://fundsxml:fundsxml@localhost:5432/fundsxml")
SCHEMA_URL = "https://github.com/fundsxml/schema/releases/download/4.2.9/FundsXML.xsd"
XSI = "http://www.w3.org/2001/XMLSchema-instance"
# Who we are when we send the file (ControlData/DataSupplier).
SUPPLIER = {"SystemCountry": "AT", "Short": "EXAMPLE-HUB", "Name": "Example Fund Data Hub", "Type": "Data Hub"}
# Where each position type keeps its quantity (types not listed have none).
QUANTITY_TAG = {"Equity": "Units", "Warrant": "Units", "Certificate": "Units", "REIT": "Units", "Right": "Units",
                "Bond": "Nominal", "CommercialPaper": "Nominal", "ShareClass": "Shares",
                "Option": "Contracts", "Future": "Contracts"}


def text(value):
    """Numbers with a dot and no thousands separators, dates as ISO 8601."""
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return format(value, "f")
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def el(tag, *content, keep=False, **attrib):
    """Build an element from text or child elements. Empty elements are dropped (None),
    so a missing value never turns into an empty tag - unless keep=True."""
    children = [c for c in content if isinstance(c, etree._Element)]
    value = next((text(c) for c in content if c is not None and not isinstance(c, etree._Element)), None)
    if not children and value is None and not keep:
        return None
    e = etree.Element(tag, {k: v for k, v in attrib.items() if v is not None})
    e.text = value
    e.extend(children)
    return e


def amount(tag, value, ccy):
    return el(tag, el("Amount", value, ccy=ccy))


@contextmanager
def block(xf, tag, attrib=None, **kwargs):
    """An open container in the stream (xf.element) with line breaks, to keep the file readable."""
    with xf.element(tag, attrib or {}, **kwargs):
        xf.write("\n")
        yield
    xf.write("\n")


def put(xf, *elements):
    """Write finished elements to the stream; dropped (None) ones are skipped."""
    for e in elements:
        if e is not None:
            xf.write(e, pretty_print=True)


# ------------------------------------------------------------------ templates (schema order)

def control_data(doc_id, content_date, amend_of):
    return el("ControlData",
              el("UniqueDocumentID", doc_id),
              el("DocumentGenerated", datetime.now(timezone.utc).replace(microsecond=0)),
              el("Version", "4.2.9"),
              el("ContentDate", content_date),
              el("DataSupplier", *(el(k, v) for k, v in SUPPLIER.items())),
              el("DataOperation", "AMEND" if amend_of else "INITIAL"),
              el("RelatedDocumentIDs", el("RelatedDocumentID", amend_of)),
              el("Language", "en"))


def total_asset_value(navs, fund_ccy, sc_ccy=None):
    """One amount per currency; with more than one, flag which is the class's and the fund's."""
    if not navs:
        return None
    flags = len(navs) > 1

    def flag(ccy, which):
        return "true" if flags and ccy == which else None

    return el("TotalAssetValues", el("TotalAssetValue",
              el("NavDate", navs[0]["nav_date"]),
              el("TotalAssetNature", navs[0]["nature"]),
              el("TotalNetAssetValue", *(el("Amount", n["amount"], ccy=n["currency"],
                                            isShareClassCcy=flag(n["currency"], sc_ccy),
                                            isFundCcy=flag(n["currency"], fund_ccy)) for n in navs)),
              el("SharesOutstanding", navs[0]["shares_outstanding"])))


def share_class(sc, price, navs, fund_ccy, action):
    return el("ShareClass",
              el("Identifiers", el("ISIN", sc["isin"])),
              el("Names", el("OfficialName", sc["name"])),
              el("Currency", sc["currency"]),
              el("Prices", price and el("Price",
                 el("ActionCode", action),
                 el("NavDate", price["nav_date"]),
                 el("PriceCurrency", price["currency"]),
                 el("PriceNature", price["price_type"]),
                 el("NavPrice", price["value"]))),
              total_asset_value(navs, fund_ccy, sc["currency"]))


def position(p):
    quantity = el(QUANTITY_TAG[p["position_type"]], p["quantity"]) if p["position_type"] in QUANTITY_TAG else None
    return el("Position",
              el("UniqueID", f"A{p['asset_id']}"),      # our key; must only be unique in this file
              el("Identifiers", el("ISIN", p["isin"])),
              el("Currency", p["asset_currency"]),
              amount("TotalValue", p["total_value"], p["currency"]),
              el("TotalPercentage", p["percentage"]),
              el(p["position_type"], quantity, keep=True))  # e.g. <Fee/>: the type is required, even empty


def asset(a):
    return el("Asset",
              el("UniqueID", f"A{a['asset_id']}"),
              el("Identifiers", el("ISIN", a["ISIN"]), el("CUSIP", a["CUSIP"]),
                 el("GermanWKN", a["WKN"]), el("SEDOL", a["SEDOL"]),
                 el("OtherID", a["SUPPLIER"], FreeType="SUPPLIER")),  # lets an AMEND find the same asset
              el("Currency", a["currency"]),
              el("Country", a["country"]),
              el("Name", a["name"]),
              el("AssetType", a["asset_type"]),
              asset_details(a["details"]))


def asset_details(details):
    """AssetDetails as stored by the loader (an XML column): written back as it came, with the
    option's or future's underlyings, a bond's coupon and maturity, and so on."""
    if not details:
        return None
    e = etree.fromstring(details)
    for node in e.iter():   # drop the delivering file's indentation; put() indents anew
        if node.text is not None and not node.text.strip():
            node.text = None
        node.tail = None
    return e


# ------------------------------------------------------------------ queries

def query(conn, sql, *params):
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(sql, params).fetchall()


def stream(conn, sql, *params):
    """Server-side cursor: rows arrive in batches, not all at once."""
    with conn.cursor(name="export", row_factory=dict_row) as cur:
        cur.execute(sql, params)
        yield from cur


def find_fund(conn, name_or_lei):
    funds = query(conn, "SELECT * FROM fund WHERE lei = %s OR name ILIKE '%%' || %s || '%%'", name_or_lei, name_or_lei)
    if len(funds) != 1:
        sys.exit(f"--fund {name_or_lei!r} matches {len(funds)} funds, need exactly one")
    return funds[0]


CURRENT_NAV = """SELECT * FROM nav WHERE fund_id = %s AND share_class_id IS NOT DISTINCT FROM %s
                 AND replaced_by_delivery_id IS NULL
                 AND nav_date = (SELECT max(nav_date) FROM nav WHERE fund_id = %s
                                 AND share_class_id IS NOT DISTINCT FROM %s AND nav_date <= %s
                                 AND replaced_by_delivery_id IS NULL)
                 ORDER BY currency <> %s, currency"""
LATEST_PRICE = """SELECT * FROM price WHERE share_class_id = %s AND nav_date <= %s
                  AND replaced_by_delivery_id IS NULL ORDER BY nav_date DESC, price_type LIMIT 1"""
POSITIONS = """SELECT pos.*, a.currency AS asset_currency,
                      (SELECT value FROM asset_identifier WHERE asset_id = a.asset_id AND scheme = 'ISIN') AS isin
               FROM portfolio p JOIN position pos USING (portfolio_id) JOIN asset a USING (asset_id)
               WHERE p.portfolio_id = %s ORDER BY pos.total_value DESC"""
ASSETS = """SELECT a.*, ids.* FROM asset a
            CROSS JOIN LATERAL (SELECT max(value) FILTER (WHERE scheme = 'ISIN') AS "ISIN",
                                       max(value) FILTER (WHERE scheme = 'CUSIP') AS "CUSIP",
                                       max(value) FILTER (WHERE scheme = 'WKN') AS "WKN",
                                       max(value) FILTER (WHERE scheme = 'SEDOL') AS "SEDOL",
                                       max(value) FILTER (WHERE scheme = 'SUPPLIER') AS "SUPPLIER"
                                FROM asset_identifier WHERE asset_id = a.asset_id) ids
            WHERE a.asset_id IN (SELECT asset_id FROM position WHERE portfolio_id = %s)
            ORDER BY a.asset_id"""


# ------------------------------------------------------------------ the file

def export(conn, out, fund_name, date, amend_of):
    fund = find_fund(conn, fund_name)
    fid, ccy = fund["fund_id"], fund["currency"]
    portfolio = query(conn, "SELECT portfolio_id FROM portfolio WHERE fund_id = %s AND nav_date = %s "
                            "AND replaced_by_delivery_id IS NULL", fid, date)
    if not portfolio:
        sys.exit(f"no current portfolio for {fund['name']} on {date}")
    pid = portfolio[0]["portfolio_id"]
    doc_id = f"{SUPPLIER['Short']}-{uuid.uuid4()}"          # new for every run, also for an AMEND

    with etree.xmlfile(out, encoding="UTF-8") as xf:
        xf.write_declaration()
        with xf.element("FundsXML4", {f"{{{XSI}}}noNamespaceSchemaLocation": SCHEMA_URL}, nsmap={"xsi": XSI}):
            xf.write("\n")
            put(xf, control_data(doc_id, date, amend_of))
            with block(xf, "Funds"), block(xf, "Fund"):
                put(xf, el("Identifiers", el("LEI", fund["lei"])), el("Names", el("OfficialName", fund["name"])),
                    el("Currency", ccy), el("SingleFundFlag", "true"))
                with block(xf, "FundDynamicData"):
                    put(xf, total_asset_value(query(conn, CURRENT_NAV, fid, None, fid, None, date, ccy), ccy))
                    with block(xf, "Portfolios"), block(xf, "Portfolio"):
                        put(xf, el("NavDate", date))
                        with block(xf, "Positions"):
                            for p in stream(conn, POSITIONS, pid):
                                put(xf, position(p))
                with block(xf, "SingleFund"), block(xf, "ShareClasses"):
                    for sc in query(conn, "SELECT * FROM share_class WHERE fund_id = %s ORDER BY isin", fid):
                        price = next(iter(query(conn, LATEST_PRICE, sc["share_class_id"], date)), None)
                        navs = query(conn, CURRENT_NAV, fid, sc["share_class_id"], fid, sc["share_class_id"],
                                     date, sc["currency"])
                        put(xf, share_class(sc, price, navs, ccy, "M" if amend_of else "C"))
            with block(xf, "AssetMasterData"):
                for a in stream(conn, ASSETS, pid):
                    put(xf, asset(a))
    return doc_id


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fund", required=True, help="LEI or part of the fund name")
    ap.add_argument("--date", required=True, help="NAV date, YYYY-MM-DD")
    ap.add_argument("--amend", metavar="DOCUMENT_ID", help="write a correction (AMEND) of this document")
    ap.add_argument("--out", help="output file (default: out/<document id>.xml)")
    args = ap.parse_args()
    with psycopg.connect(DSN) as conn:
        tmp = args.out or "out/export.tmp.xml"
        os.makedirs(os.path.dirname(tmp) or ".", exist_ok=True)
        doc_id = export(conn, tmp, args.fund, args.date, args.amend)
        out = args.out or f"out/{doc_id}.xml"
        os.replace(tmp, out)
    print(f"{out}: {doc_id}")


if __name__ == "__main__":
    main()

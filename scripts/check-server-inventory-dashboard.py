#!/usr/bin/env python3
"""Check the 'Server Inventory' dashboard against a real mr-server-management database, as Grafana would query it.

Reads kubernetes/grafana/dashboard-server-inventory-configmap.yml (or --dashboard PATH) and checks:
  - the ConfigMap holds exactly one dashboard JSON that parses, uid server-inventory-overview;
  - every panel and every target uses the datasource uid `server-inventory` (no Prometheus / mixed panels);
  - every panel SQL reads views of the `reporting` schema only (FROM / JOIN targets), no Grafana macros;
  - every panel SQL runs as the read-only role msm_grafana (current_user is checked, the session must be
    read-only) and returns at least one row (--allow-empty TITLE to exempt a panel).
Connection from the libpq environment only (PGHOST, PGPORT, PGDATABASE, PGUSER=msm_grafana, PGPASSWORD or
PGPASSFILE) - never on the command line; point it at a TEST database (mr-server-management migrations + its
synthetic dataset), never at the cluster. Needs psycopg 3.
Prints one line per panel (title, rows) and exits 1 on any failure.
"""

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT = ROOT / "kubernetes" / "grafana" / "dashboard-server-inventory-configmap.yml"
DS_UID = "server-inventory"
SOURCE_RE = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z_][A-Za-z0-9_.\"]*)", re.I)


def load(path: Path) -> dict:
    cm = yaml.safe_load(path.read_text(encoding="utf-8"))
    (body,) = cm["data"].values()
    return json.loads(body)


def panels_of(dash: dict) -> list[dict]:
    out = []
    for p in dash.get("panels", []):
        if p.get("type") == "row":
            out.extend(p.get("panels", []))
        else:
            out.append(p)
    return out


def static_errors(dash: dict) -> list[str]:
    errors = []
    if dash.get("uid") != "server-inventory-overview":
        errors.append("dashboard uid must be server-inventory-overview")
    for p in panels_of(dash):
        title = p.get("title", "?")
        if (p.get("datasource") or {}).get("uid") != DS_UID:
            errors.append(f"{title}: panel datasource uid is not {DS_UID}")
        targets = p.get("targets") or []
        if not targets:
            errors.append(f"{title}: no query")
        for t in targets:
            if (t.get("datasource") or {}).get("uid") != DS_UID:
                errors.append(f"{title}: target datasource uid is not {DS_UID}")
            sql = t.get("rawSql") or ""
            if not sql.strip() or t.get("rawQuery") is not True or t.get("editorMode") != "code":
                errors.append(f"{title}: raw SQL (code editor) expected")
            if "$__" in sql:
                errors.append(f"{title}: Grafana macros are not used (the SQL must run as written)")
            sources = SOURCE_RE.findall(sql)
            if not sources or any(not s.lower().startswith("reporting.") for s in sources):
                errors.append(f"{title}: reads outside the reporting schema: {sources}")
    return errors


def run(dash: dict, allow_empty: set[str]) -> list[str]:
    try:
        import psycopg  # noqa: PLC0415
    except ImportError:
        return ["psycopg 3 is required to run the panel SQL"]
    errors = []
    with psycopg.connect("", autocommit=True) as conn:  # libpq environment only
        who, ro = conn.execute("SELECT current_user, current_setting('default_transaction_read_only')").fetchone()
        print(f"connected as {who} (default_transaction_read_only={ro})")
        if who != "msm_grafana" or ro != "on":
            return [f"must run as msm_grafana with default_transaction_read_only on, got {who}/{ro}"]
        for p in panels_of(dash):
            for t in p["targets"]:
                try:
                    rows = conn.execute(t["rawSql"]).fetchall()
                except psycopg.Error as exc:
                    errors.append(f"{p['title']}: {type(exc).__name__}: {str(exc).splitlines()[0]}")
                    continue
                print(f"  {len(rows):4d} row(s)  {p['title']} [{t['refId']}]")
                if not rows and p["title"] not in allow_empty:
                    errors.append(f"{p['title']}: no rows on the dataset")
    return errors


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dashboard", type=Path, default=DEFAULT)
    ap.add_argument("--static-only", action="store_true", help="JSON + datasource + SQL source checks only")
    ap.add_argument("--allow-empty", action="append", default=[], metavar="TITLE")
    args = ap.parse_args(argv)
    try:
        dash = load(args.dashboard)
    except (OSError, ValueError, KeyError, yaml.YAMLError) as exc:
        print(f"FAIL cannot read the dashboard: {exc}")
        return 1
    errors = static_errors(dash)
    print(f"{len(panels_of(dash))} panels, datasource uid {DS_UID}")
    if not errors and not args.static_only:
        errors = run(dash, set(args.allow_empty))
    for e in errors:
        print(f"FAIL {e}")
    print("server-inventory dashboard: " + ("OK" if not errors else f"{len(errors)} failure(s)"))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

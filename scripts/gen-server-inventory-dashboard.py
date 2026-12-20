#!/usr/bin/env python3
"""Generate the 'Server Inventory' Grafana dashboard ConfigMap (mr-do-observer, D10 / P2-D9 of mr-server-management).

Layout (P2-D9, "friendly"): a top row of stat tiles, ONE main 'Hosts' table (group, role, IP, OS, CPU, RAM, disk,
lock, gaps per host), and collapsed detail rows (disks & partitions, gaps, lock audit, backups, LLM servers,
groups). Every panel queries the PostgreSQL datasource uid `server-inventory` (read-only role msm_grafana) and reads
views of the `reporting` schema only; no Grafana macros, so each SQL runs as written
(scripts/check-server-inventory-dashboard.py runs them against a test database). The OS column needs
mr-server-management migration 0007 (view reporting.os).
Usage: scripts/gen-server-inventory-dashboard.py > kubernetes/grafana/dashboard-server-inventory-configmap.yml
"""

import json
import sys

DS = {"type": "grafana-postgresql-datasource", "uid": "server-inventory"}
_id = [0]


def nid():
    _id[0] += 1
    return _id[0]


def target(sql):
    return {"datasource": DS, "refId": "A", "format": "table", "rawQuery": True, "editorMode": "code",
            "rawSql": " ".join(sql.split())}


def steps(*pairs):
    """Threshold steps: (colour, from-value) pairs; the first one starts at -infinity."""
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for c, v in pairs]}


def value_map(mapping):
    """Value mapping: value -> (display text or None, colour)."""
    return {"type": "value", "options": {
        v: ({"text": t} if t else {}) | {"color": c, "index": i} for i, (v, (t, c)) in enumerate(mapping.items())}}


def stat(title, x, w, sql, desc, thresholds, unit="none", mappings=None, decimals=0, no_value=None, text=False):
    defaults = {"unit": unit, "decimals": decimals, "color": {"mode": "thresholds"}, "thresholds": thresholds,
                "mappings": mappings or []}
    if no_value:
        defaults["noValue"] = no_value
    return {
        "type": "stat", "title": title, "id": nid(), "description": desc, "datasource": DS,
        "gridPos": {"h": 4, "w": w, "x": x, "y": 0},
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {"reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": "/.*/" if text else ""},
                    "orientation": "auto", "textMode": "value", "colorMode": "background", "graphMode": "none",
                    "justifyMode": "center", "wideLayout": True, "showPercentChange": False},
        "targets": [target(sql)],
    }


def table(title, x, y, w, h, sql, desc, overrides=()):
    return {
        "type": "table", "title": title, "id": nid(), "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}, "filterable": True,
                                                "inspect": True},
                                     "noValue": "-", "mappings": [], "thresholds": steps(("text", None))},
                        "overrides": list(overrides)},
        "options": {"showHeader": True, "cellHeight": "sm",
                    "footer": {"show": False, "reducer": ["sum"], "fields": ""}},
        "targets": [target(sql)],
    }


def field(name, **props):
    """Override for column NAME; keyword names use '__' for '.' (custom__width -> custom.width)."""
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": k.replace("__", "."), "value": v} for k, v in props.items()]}


def coloured(name, mappings, **props):
    return field(name, custom__cellOptions={"type": "color-text"}, mappings=mappings, **props)


def row(title, y, children, desc=""):
    return {"type": "row", "title": title, "id": nid(), "collapsed": True, "description": desc,
            "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": children}


UNLOCKED_RED = {"type": "regex", "options": {"pattern": "^UNLOCKED.*", "result": {"color": "red", "index": 1}}}
# NULL = no successful run yet: 'never' on red (without it Grafana colours NULL with the first, green, threshold step)
NEVER_RED = {"type": "special", "options": {"match": "null", "result": {"text": "never", "color": "red", "index": 0}}}
BACKUP_STATUS = value_map({"ok": ("OK", "green"), "failed": ("FAILED", "red"), "running": ("RUNNING", "blue"),
                           "none": ("no backup yet", "text")})

# ------------------------------------------------------------------------------------------- top row: stat tiles
tiles = [
    stat("Host count", 0, 4, "SELECT count(*) AS hosts FROM reporting.hosts",
         "Number of hosts in the inventory.", steps(("blue", None))),
    stat("Locked", 4, 4, "SELECT count(*) FILTER (WHERE state = 'LOCKED') AS locked FROM reporting.lock_state",
         "Hosts that are LOCKED (a host without a lock row counts as LOCKED).", steps(("green", None))),
    stat("Unlocked", 8, 4, "SELECT count(*) FILTER (WHERE state <> 'LOCKED') AS unlocked FROM reporting.lock_state",
         "Hosts unlocked for a task right now (red when any). The task is in the Lock column of the Hosts table.",
         steps(("green", None), ("red", 1))),
    stat("Hosts with gaps", 12, 4, "SELECT count(DISTINCT host) AS hosts FROM reporting.gaps",
         "Hosts with at least one required fact missing; see the Gaps row.", steps(("green", None), ("orange", 1))),
    stat("Last backup age", 16, 4,
         """SELECT round((date_part('epoch', now() - max(coalesce(finished_at, started_at))) / 3600)::numeric, 1)
                   AS hours
            FROM reporting.backup_runs WHERE status = 'ok'""",
         "Hours since the newest successful weekly pg_dump (Sunday 03:30 UTC; green < 170 h, orange < 338 h, "
         "red otherwise; 'never' in red when no run has succeeded yet).",
         steps(("green", None), ("orange", 170), ("red", 338)), unit="h", decimals=1, mappings=[NEVER_RED],
         no_value="never"),
    stat("Last backup status", 20, 4,
         """SELECT coalesce((SELECT status FROM reporting.backup_runs ORDER BY started_at DESC LIMIT 1), 'none')
                   AS status""",
         "Status of the newest backup run (OK / FAILED / RUNNING); details in the Backups row.",
         steps(("text", None)), mappings=[BACKUP_STATUS], text=True),
]

# ------------------------------------------------------------------------------------------- main table: Hosts
# CPU: the vendor text without (R)/(TM)/'CPU'/'@ x GHz'/'with Radeon Graphics' + ' · <cores>C/<threads>T' when known.
CPU_NOISE = r"\((R|TM|r|tm)\)|\mCPU\M|@ *[0-9.]+ *GHz|\s+(with|w/) Radeon[ A-Za-z0-9]*Graphics"
HOSTS_SQL = rf"""
SELECT h.name AS "Host", h.group_name AS "Group", h.role AS "Role", h.primary_ip AS "IP",
       nullif(concat_ws(' ', o.os_name, o.os_version), '') AS "OS",
       nullif(concat_ws(' · ',
                        nullif(btrim(regexp_replace(
                            regexp_replace(hw.cpu, '{CPU_NOISE}', '', 'g'),
                            '\s+', ' ', 'g')), ''),
                        nullif(concat_ws('/', hw.cpu_cores || 'C', hw.cpu_threads || 'T'), '')), '') AS "CPU",
       hw.memory_mb::bigint * 1048576 AS "RAM",
       hw.disks AS "Disk",
       CASE WHEN l.state = 'LOCKED' THEN 'LOCKED' ELSE concat_ws(' · ', l.state, l.unlocked_for) END AS "Lock",
       (SELECT count(*) FROM reporting.gaps g WHERE g.host = h.name) AS "Gaps"
FROM reporting.hosts h
LEFT JOIN reporting.os o ON o.host = h.name
LEFT JOIN reporting.hardware hw ON hw.host = h.name
LEFT JOIN reporting.lock_state l ON l.host = h.name
ORDER BY h.group_name, h.name
"""
hosts = table(
    "Hosts", 0, 4, 24, 12, HOSTS_SQL,
    "One row per host. OS = name and version; CPU = model, physical cores (C) / threads (T); RAM = measured memory; "
    "Disk = physical disks grouped by size (decimal units, '?' = size unknown); Lock = LOCKED, or UNLOCKED with the "
    "task; Gaps = number of required facts still missing (green 0, orange 1-2, red 3+). '-' = not known.",
    # fixed widths for the short columns (895 px); CPU and Lock share the rest (>= 165 px each in the ~1230 px table of
    # a 1366 px laptop; long cells: hover / inspect shows the full text)
    [field("Host", custom__width=140),
     field("Group", custom__width=85),
     field("Role", custom__width=175),
     field("IP", custom__width=110),
     field("OS", custom__width=110),
     field("RAM", unit="bytes", decimals=1, custom__width=80),
     field("Disk", custom__width=135),
     coloured("Lock", [value_map({"LOCKED": (None, "green")}), UNLOCKED_RED]),
     field("Gaps", custom__cellOptions={"type": "color-text"}, color={"mode": "thresholds"},
           thresholds=steps(("green", None), ("orange", 1), ("red", 3)), custom__width=60)])

# ------------------------------------------------------------------------------------------- collapsed detail rows
GAP_LABEL = """CASE fact WHEN 'hardware.cpu' THEN 'CPU' WHEN 'hardware.memory_mb' THEN 'RAM'
                         WHEN 'os.os_name' THEN 'OS name' WHEN 'os.os_version' THEN 'OS version'
                         WHEN 'os.kernel' THEN 'kernel' WHEN 'interface.mac' THEN 'MAC address'
                         WHEN 'disk>=1' THEN 'disks' WHEN 'storage>=1' THEN 'partitions'
                         WHEN 'storage.size_bytes' THEN 'partition size' ELSE fact END"""

detail = [
    ("Disks & partitions", "Physical disks and mounted partitions per host.", [
        (table("Disks", 0, 0, 12, 9,
               """SELECT host AS "Host", name AS "Device", model AS "Model", kind AS "Kind", size AS "Size",
                         source AS "Source"
                  FROM reporting.disks ORDER BY group_name, host, ord""",
               "Physical disks (size in decimal units, '?' = unknown). Source: survey = measured on the host, "
               "notes = owner notes.",
               [field("Kind", custom__width=70), field("Size", custom__width=90), field("Source", custom__width=80)])),
        (table("Partitions", 12, 0, 12, 9,
               """SELECT host AS "Host", mount AS "Mount", fs AS "FS", size_bytes AS "Size", source AS "Source"
                  FROM reporting.storage WHERE mount IS NULL OR mount NOT LIKE '/sys/%'
                  ORDER BY group_name, host, ord, mount""",
               "Mounted partitions (decimal units; /sys/* pseudo mounts hidden). Source as for disks.",
               [field("FS", custom__width=80), field("Size", unit="decbytes", custom__width=90),
                field("Source", custom__width=80)])),
    ]),
    ("Gaps", "Required facts that are still missing.", [
        (table("Missing facts", 0, 0, 24, 8,
               f"""SELECT host AS "Host", string_agg({GAP_LABEL}, ', ' ORDER BY fact) AS "Missing"
                   FROM reporting.gaps GROUP BY host ORDER BY count(*) DESC, host""",
               "Per host, the required facts of its type that nobody has recorded yet (most gaps first).",
               [field("Host", custom__width=220)])),
    ]),
    ("Lock audit", "Lock journal.", [
        (table("Lock changes (newest 50)", 0, 0, 24, 10,
               """SELECT ts_text AS "Time", host_text AS "Host", action AS "Action", by_user AS "By", task AS "Task"
                  FROM reporting.lock_audit_recent ORDER BY seq DESC LIMIT 50""",
               "Newest unlock / relock / import rows of the lock journal.")),
    ]),
    ("Backups", "Weekly pg_dump runs.", [
        (table("Backup runs (newest 10)", 0, 0, 24, 8,
               """SELECT started_at AS "Started", status AS "Status", size_bytes AS "Size", message AS "Message"
                  FROM reporting.backup_runs ORDER BY started_at DESC LIMIT 10""",
               "Newest runs of the weekly pg_dump CronJob.",
               [coloured("Status", [BACKUP_STATUS]), field("Size", unit="bytes", decimals=1),
                field("Started", unit="dateTimeAsLocal")])),
    ]),
    ("LLM servers", "LLM server records.", [
        (table("LLM server records", 0, 0, 24, 6,
               """SELECT host AS "Host", model AS "Model", context_length AS "Context", endpoint AS "Endpoint",
                         CASE llm_active WHEN true THEN 'yes' WHEN false THEN 'no' END AS "Active"
                  FROM reporting.llm_servers ORDER BY host, record_name""",
               "Model, context window (tokens), endpoint and whether the LLM workload is active.",
               [field("Context", unit="locale", decimals=0, custom__width=100),
                coloured("Active", [value_map({"yes": (None, "green"), "no": (None, "text")})], custom__width=80)])),
    ]),
    ("Groups", "Host groups.", [
        (table("Host groups", 0, 0, 24, 7,
               """SELECT name AS "Group", usage_rule AS "Usage rule", host_count AS "Hosts"
                  FROM reporting.groups ORDER BY sort_order, name""",
               "Groups with their usage rule and number of hosts.",
               [field("Hosts", custom__width=80)])),
    ]),
]

panels = tiles + [hosts]
y = hosts["gridPos"]["y"] + hosts["gridPos"]["h"]
for title, desc, children in detail:
    for c in children:
        c["gridPos"]["y"] = y + 1
    panels.append(row(title, y, children, desc))
    y += 1

dashboard = {
    "annotations": {"list": []},
    "description": "Server inventory of the mr home lab (mr-server-management): host counts, lock and backup state, "
                   "one table with every host (group, role, IP, OS, CPU, RAM, disk, lock, gaps) and collapsed "
                   "details. Read-only datasource server-inventory (msm_grafana). "
                   "Source: ElTabaco/mr-do-observer scripts/gen-server-inventory-dashboard.py",
    "editable": False, "graphTooltip": 0, "id": None, "links": [], "liveNow": False,
    "panels": panels, "refresh": "1m", "schemaVersion": 39, "tags": ["inventory", "mr-server-management"],
    "templating": {"list": []}, "time": {"from": "now-24h", "to": "now"}, "timepicker": {},
    "timezone": "browser", "title": "Server Inventory", "uid": "server-inventory-overview", "version": 1,
}

body = json.dumps(dashboard, indent=2, ensure_ascii=False)
out = ["apiVersion: v1", "kind: ConfigMap", "metadata:", "  name: grafana-dashboard-server-inventory",
       "  namespace: monitoring", "  labels:", "    app: grafana", "data:", "  server-inventory.json: |"]
out += ["    " + line for line in body.splitlines()]
sys.stdout.write("\n".join(out) + "\n")

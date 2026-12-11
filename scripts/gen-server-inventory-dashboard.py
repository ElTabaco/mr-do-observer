#!/usr/bin/env python3
"""Generate the 'Server Inventory' Grafana dashboard ConfigMap (mr-do-observer, D10 of mr-server-management).

Every panel queries the PostgreSQL datasource uid `server-inventory` (read-only role msm_grafana) and reads views
of the `reporting` schema only; no Grafana macros, so each SQL runs as written
(scripts/check-server-inventory-dashboard.py runs them against a test database).
Usage: scripts/gen-server-inventory-dashboard.py > kubernetes/grafana/dashboard-server-inventory-configmap.yml
"""

import json
import sys

DS = {"type": "grafana-postgresql-datasource", "uid": "server-inventory"}
panels = []
_id = [0]


def nid():
    _id[0] += 1
    return _id[0]


def target(sql):
    return {"datasource": DS, "refId": "A", "format": "table", "rawQuery": True, "editorMode": "code",
            "rawSql": " ".join(sql.split())}


def table(title, x, y, w, h, sql, desc="", overrides=None, sort=None):
    options = {"showHeader": True, "cellHeight": "sm", "footer": {"show": False, "reducer": ["sum"], "fields": ""}}
    if sort:
        options["sortBy"] = [{"displayName": sort, "desc": False}]
    panels.append({
        "type": "table", "title": title, "id": nid(), "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}, "filterable": True},
                                     "mappings": [], "thresholds": {"mode": "absolute",
                                                                     "steps": [{"color": "text", "value": None}]}},
                        "overrides": overrides or []},
        "options": options, "targets": [target(sql)],
    })


def bars(title, x, y, w, h, sql, desc=""):
    panels.append({
        "type": "bargauge", "title": title, "id": nid(), "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "fieldConfig": {"defaults": {"min": 0, "decimals": 0, "color": {"mode": "fixed", "fixedColor": "blue"},
                                     "thresholds": {"mode": "absolute", "steps": [{"color": "blue", "value": None}]}},
                        "overrides": []},
        "options": {"orientation": "horizontal", "displayMode": "basic", "showUnfilled": True, "valueMode": "color",
                    "reduceOptions": {"calcs": [], "fields": "", "values": True}},
        "targets": [target(sql)],
    })


def color_text(field, mapping):
    """Override: colour-coded text cells for FIELD (value -> colour)."""
    return {"matcher": {"id": "byName", "options": field}, "properties": [
        {"id": "custom.cellOptions", "value": {"type": "color-text"}},
        {"id": "mappings", "value": [{"type": "value", "options": {
            v: {"color": c, "index": i} for i, (v, c) in enumerate(mapping.items())}}]}]}


LOCK_COLORS = color_text("lock_state", {"LOCKED": "green", "UNLOCKED": "red"})
STATE_COLORS = color_text("state", {"LOCKED": "green", "UNLOCKED": "red"})

bars("Hosts per group", 0, 0, 8, 8,
     """SELECT group_name, count(*) AS hosts FROM reporting.hosts GROUP BY group_name ORDER BY group_name""",
     "Number of hosts in each group.")
table("Lock state", 8, 0, 8, 8,
      """SELECT host, state, unlocked_for, unlocked_at_text AS unlocked_at, lock_seq
         FROM reporting.lock_state ORDER BY state DESC, host""",
      "Current lock state per host (a host without a lock row counts as LOCKED).", [STATE_COLORS])
table("Last backup", 16, 0, 8, 8,
      """SELECT started_at, finished_at, status, file_name, size_bytes, message
         FROM reporting.backup_runs ORDER BY started_at DESC LIMIT 5""",
      "Newest runs of the nightly pg_dump CronJob (newest first).",
      [color_text("status", {"ok": "green", "failed": "red"}),
       {"matcher": {"id": "byName", "options": "size_bytes"}, "properties": [{"id": "unit", "value": "bytes"}]}])
table("Hosts", 0, 8, 24, 10,
      """SELECT name, group_name, entity_type, role, status, primary_ip, array_to_string(aliases, ', ') AS aliases,
                lock_state, purpose_restriction, is_container_host, updated_at
         FROM reporting.hosts ORDER BY group_name, name""",
      "Every host with group, type, role, primary IP, aliases and lock state.", [LOCK_COLORS])
table("Groups and usage rules", 0, 18, 12, 9,
      """SELECT name, CASE WHEN coalesce(hard_restriction, '') <> '' THEN 'HARD' ELSE '' END AS hard,
                hard_restriction, usage_rule, description, host_count
         FROM reporting.groups ORDER BY sort_order, name""",
      "Groups with their usage rule; HARD = the group has a hard restriction (text in hard_restriction).", [color_text("hard", {"HARD": "red"})])
table("Gaps per host", 12, 18, 12, 9,
      """SELECT host, entity_type, count(*) AS missing, string_agg(fact, ', ' ORDER BY fact) AS facts
         FROM reporting.gaps GROUP BY host, entity_type ORDER BY missing DESC, host""",
      "Required facts of the host's entity type that are still missing.")
table("Services and endpoints", 0, 27, 24, 8,
      """SELECT name, kind, host, namespace, argo_app, endpoint_url, lb_ip, port, protocol, status
         FROM reporting.services ORDER BY name""",
      "Services with host, Argo CD app, endpoint, LoadBalancer IP and port.")
table("LLM servers", 0, 35, 24, 8,
      """SELECT host, record_name, model, quantization, backend, context_length, endpoint, state, llm_active,
                workload_lock
         FROM reporting.llm_servers ORDER BY host, record_name""",
      "LLM server records per host.")
table("Recent lock audit", 0, 43, 12, 10,
      """SELECT seq, ts_text AS ts, action, host_text AS host, by_user, task, previous_state, source
         FROM reporting.lock_audit_recent ORDER BY seq DESC LIMIT 50""",
      "Newest lock journal rows (unlock / relock / import).")
table("Recent events", 12, 43, 12, 10,
      """SELECT at, host, kind, action, task, source FROM reporting.events_recent ORDER BY id DESC LIMIT 50""",
      "Newest host events.")
# Hardware (P2-D8, needs mr-server-management migration 0006): ram and disks are the view's text (sizes.py SQL copy);
# a partition size uses the same decimal rule as a disk size (reporting.disks.size), '?' = no size, '-' = nothing known.
table("Hardware", 0, 53, 24, 9,
      """SELECT h.host, h.group_name, h.entity_type, coalesce(h.ram, '-') AS ram, coalesce(h.disks, '-') AS disks,
                coalesce((SELECT string_agg(coalesce(s.mount, '?') || ' ' || CASE
                              WHEN s.size_bytes IS NULL THEN '?'
                              WHEN s.size_bytes < 1000000000 THEN ((s.size_bytes + 500000) / 1000000)::text || ' MB'
                              WHEN (s.size_bytes + 500000000) / 1000000000 < 1000
                                  THEN ((s.size_bytes + 500000000) / 1000000000)::text || ' GB'
                              WHEN (s.size_bytes + 50000000000) / 100000000000 % 10 = 0
                                  THEN ((s.size_bytes + 50000000000) / 100000000000 / 10)::text || ' TB'
                              ELSE ((s.size_bytes + 50000000000) / 100000000000 / 10)::text || '.'
                                   || ((s.size_bytes + 50000000000) / 100000000000 % 10)::text || ' TB' END,
                              ', ' ORDER BY s.ord, s.mount)
                          FROM reporting.storage s WHERE s.host = h.host), '-') AS partitions,
                coalesce(nullif(concat_ws('; ', 'RAM ' || h.ram_source, 'disks ' || h.disk_source,
                                          'partitions ' || h.storage_source), ''), '-') AS source
         FROM reporting.hardware h ORDER BY h.group_name, h.host""",
      "RAM per host (MiB below 1 GiB, else GiB with one decimal; measured MemTotal), physical disks grouped by size "
      "(decimal units, e.g. '2x 4 TB + 500 GB'; '?' = size unknown), partitions (mount and size, decimal units) and "
      "where each value comes from (survey = measured on the host, notes = owner notes). '-' = nothing known.")

dashboard = {
    "annotations": {"list": []},
    "description": "Server inventory of the mr home lab (mr-server-management): hosts, groups, lock state, "
                   "services, LLM servers, backups, gaps, hardware (RAM, disks, partitions). "
                   "Read-only datasource server-inventory (msm_grafana). "
                   "Source: ElTabaco/mr-do-observer scripts/gen-server-inventory-dashboard.py",
    "editable": False, "graphTooltip": 0, "id": None, "links": [], "liveNow": False,
    "panels": panels, "refresh": "5m", "schemaVersion": 39, "tags": ["inventory", "mr-server-management"],
    "templating": {"list": []}, "time": {"from": "now-24h", "to": "now"}, "timepicker": {},
    "timezone": "browser", "title": "Server Inventory", "uid": "server-inventory-overview", "version": 1,
}

body = json.dumps(dashboard, indent=2, ensure_ascii=False)
out = ["apiVersion: v1", "kind: ConfigMap", "metadata:", "  name: grafana-dashboard-server-inventory",
       "  namespace: monitoring", "  labels:", "    app: grafana", "data:", "  server-inventory.json: |"]
out += ["    " + line for line in body.splitlines()]
sys.stdout.write("\n".join(out) + "\n")

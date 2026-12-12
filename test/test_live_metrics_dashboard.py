"""Automated tests for the non-replacing live-metrics Grafana Scenes v2 dashboard.

Verifies:
1. Generator determinism and JSON/YAML structural parity.
2. Grafana 13 / Scenes v2 schema conformance and unique non-colliding metadata slug.
3. 24-column GridLayout bijection, bounds, and zero panel overlap.
4. 100% coverage of all `analyzer_*` metrics defined in `orchestrator/metrics/metrics.go`
   with zero unknown metric references and proper histogram `_bucket` usage.
5. PromQL/MetricsQL bracket/brace/paren balance and key operational queries.
6. Live verification against `http://localhost:2112/metrics` when reachable.
7. Existing dashboard (`dashboards/flac_analyzer_dashboard.yaml`) remains unreplaced.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

from dashboards.generate_live_metrics_v2_dashboard import (
    DASHBOARD_SLUG,
    DEFAULT_JSON_NAME,
    DEFAULT_YAML_NAME,
    build_live_metrics_dashboard,
    write_dashboard_files,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DASHBOARDS_DIR = REPO_ROOT / "dashboards"
GENERATED_JSON = DASHBOARDS_DIR / DEFAULT_JSON_NAME
GENERATED_YAML = DASHBOARDS_DIR / DEFAULT_YAML_NAME
EXISTING_YAML = DASHBOARDS_DIR / "flac_analyzer_dashboard.yaml"
METRICS_GO = REPO_ROOT / "orchestrator" / "metrics" / "metrics.go"
LIVE_METRICS_URL = "http://localhost:2112/metrics"
VM_QUERY_URL = os.environ.get("VM_ADDR", "http://docker.tigris-tailor.ts.net:8428").rstrip("/") + "/api/v1/query"

METRIC_TOKEN_RE = re.compile(r"\b((?:analyzer|process|go)_[a-zA-Z0-9_]+)\b")


def parse_metrics_go(path: Path) -> dict[str, str]:
    """Return {metric_name: kind} ('gauge' | 'counter' | 'histogram') from metrics.go."""
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(
        r'prometheus\.(Gauge|Counter|Histogram)Opts\{[^}]*?Name:\s*"(analyzer_[^"]+)"',
        re.DOTALL,
    )
    return {name: kind.lower() for kind, name in pattern.findall(text)}


def normalize_metric_name(token: str, known_types: dict[str, str]) -> str:
    for suffix in ("_bucket", "_sum", "_count"):
        if token.endswith(suffix):
            base = token[: -len(suffix)]
            if base in known_types:
                return base
    return token


def iter_vm_queries(dashboard: dict) -> list[tuple[str, str, str]]:
    """Yield (panel_key, ref_id, expr) for every VictoriaMetrics panel query."""
    results: list[tuple[str, str, str]] = []
    for key, elem in dashboard["spec"]["elements"].items():
        for pq in elem["spec"]["data"]["spec"]["queries"]:
            query = pq["spec"]["query"]
            if query["group"] == "victoriametrics-metrics-datasource":
                results.append((key, pq["spec"]["refId"], query["spec"]["expr"]))
    return results


def check_balanced(expr: str) -> bool:
    pairs = {")": "(", "}": "{", "]": "["}
    stack: list[str] = []
    in_quotes = False
    escaped = False
    for ch in expr:
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if in_quotes:
            continue
        if ch in "({[":
            stack.append(ch)
        elif ch in ")}]":
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
    return not in_quotes and not stack


class TestLiveMetricsDashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dashboard = build_live_metrics_dashboard()
        cls.defined_metrics = parse_metrics_go(METRICS_GO)

    def test_generated_files_exist_and_match_builder(self) -> None:
        self.assertTrue(GENERATED_JSON.is_file(), f"Missing {GENERATED_JSON}")
        self.assertTrue(GENERATED_YAML.is_file(), f"Missing {GENERATED_YAML}")

        json_doc = json.loads(GENERATED_JSON.read_text(encoding="utf-8"))
        yaml_doc = yaml.safe_load(GENERATED_YAML.read_text(encoding="utf-8"))

        self.assertEqual(json_doc, self.dashboard)
        self.assertEqual(yaml_doc, self.dashboard)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_json, tmp_yaml = write_dashboard_files(Path(tmp))
            self.assertEqual(
                tmp_json.read_text(encoding="utf-8"),
                GENERATED_JSON.read_text(encoding="utf-8"),
            )
            self.assertEqual(
                tmp_yaml.read_text(encoding="utf-8"),
                GENERATED_YAML.read_text(encoding="utf-8"),
            )

    def test_existing_dashboard_not_replaced(self) -> None:
        self.assertTrue(EXISTING_YAML.is_file())
        existing = yaml.safe_load(EXISTING_YAML.read_text(encoding="utf-8"))
        self.assertEqual(existing["metadata"]["name"], "lefl76b")
        self.assertNotEqual(existing["metadata"]["name"], self.dashboard["metadata"]["name"])

    def test_scenes_v2_schema_structure(self) -> None:
        doc = self.dashboard
        self.assertEqual(doc["apiVersion"], "dashboard.grafana.app/v2")
        self.assertEqual(doc["kind"], "Dashboard")
        self.assertEqual(doc["metadata"]["name"], DASHBOARD_SLUG)

        spec = doc["spec"]
        for required_key in (
            "annotations",
            "cursorSync",
            "description",
            "editable",
            "elements",
            "layout",
            "links",
            "liveNow",
            "preload",
            "tags",
            "timeSettings",
            "title",
            "variables",
        ):
            self.assertIn(required_key, spec)

        var_names = {v["spec"]["name"]: v["spec"]["pluginId"] for v in spec["variables"]}
        self.assertEqual(var_names.get("db_victoriametrics"), "victoriametrics-metrics-datasource")
        self.assertEqual(var_names.get("db_loki"), "loki")

        seen_panel_ids: set[int] = set()
        for key, elem in spec["elements"].items():
            self.assertEqual(elem["kind"], "Panel", f"{key} must have kind=Panel")
            pspec = elem["spec"]
            pid = pspec["id"]
            self.assertNotIn(pid, seen_panel_ids, f"Duplicate panel id {pid}")
            seen_panel_ids.add(pid)
            self.assertTrue(pspec["title"], f"{key} missing title")

            queries = pspec["data"]["spec"]["queries"]
            self.assertGreater(len(queries), 0, f"{key} has no queries")
            ref_ids: set[str] = set()
            for pq in queries:
                ref_id = pq["spec"]["refId"]
                self.assertNotIn(ref_id, ref_ids, f"Duplicate refId {ref_id} in {key}")
                ref_ids.add(ref_id)
                expr = pq["spec"]["query"]["spec"]["expr"]
                self.assertTrue(expr.strip(), f"Empty expr in {key}:{ref_id}")
                self.assertTrue(check_balanced(expr), f"Unbalanced syntax in {key}:{ref_id}: {expr}")

    def test_grid_layout_bijection_bounds_and_no_overlap(self) -> None:
        spec = self.dashboard["spec"]
        self.assertEqual(spec["layout"]["kind"], "GridLayout")
        items = spec["layout"]["spec"]["items"]
        element_keys = set(spec["elements"].keys())

        referenced_keys: set[str] = set()
        occupied_cells: dict[tuple[int, int], str] = {}

        for item in items:
            self.assertEqual(item["kind"], "GridLayoutItem")
            ispec = item["spec"]
            name = ispec["element"]["name"]
            self.assertNotIn(name, referenced_keys, f"Duplicate layout item for {name}")
            referenced_keys.add(name)

            x, y, w, h = ispec["x"], ispec["y"], ispec["width"], ispec["height"]
            self.assertGreaterEqual(x, 0, f"{name} x < 0")
            self.assertGreaterEqual(y, 0, f"{name} y < 0")
            self.assertGreater(w, 0, f"{name} width <= 0")
            self.assertGreater(h, 0, f"{name} height <= 0")
            self.assertLessEqual(x + w, 24, f"{name} exceeds 24 columns (x={x}, w={w})")

            for gx in range(x, x + w):
                for gy in range(y, y + h):
                    if (gx, gy) in occupied_cells:
                        self.fail(
                            f"Grid overlap at ({gx}, {gy}) between {occupied_cells[(gx, gy)]} and {name}"
                        )
                    occupied_cells[(gx, gy)] = name

        self.assertEqual(referenced_keys, element_keys)

    def test_full_coverage_of_metrics_go(self) -> None:
        self.assertGreaterEqual(len(self.defined_metrics), 50)

        referenced_analyzer: set[str] = set()
        for panel_key, ref_id, expr in iter_vm_queries(self.dashboard):
            for token in METRIC_TOKEN_RE.findall(expr):
                if not token.startswith("analyzer_"):
                    continue
                base = normalize_metric_name(token, self.defined_metrics)
                self.assertIn(
                    base,
                    self.defined_metrics,
                    f"Unknown analyzer metric {token!r} in {panel_key}:{ref_id}",
                )
                if token.endswith("_bucket"):
                    self.assertEqual(
                        self.defined_metrics[base],
                        "histogram",
                        f"_bucket used on non-histogram {base} in {panel_key}:{ref_id}",
                    )
                referenced_analyzer.add(base)

        missing = sorted(set(self.defined_metrics.keys()) - referenced_analyzer)
        self.assertEqual(missing, [], f"Uncovered analyzer metrics: {missing}")

    def test_operational_workarounds_and_stage_coverage(self) -> None:
        p4_exprs = [
            pq["spec"]["query"]["spec"]["expr"]
            for pq in self.dashboard["spec"]["elements"]["panel-4"]["spec"]["data"]["spec"]["queries"]
        ]
        self.assertTrue(
            any("analyzer_eta_seconds" in e and "analyzer_avg_task_duration_seconds" in e for e in p4_exprs),
            "panel-4 should include ETA-derived remaining queue estimate",
        )
        self.assertTrue(
            any(e.strip() == "analyzer_queue_length" for e in p4_exprs),
            "panel-4 should also display raw analyzer_queue_length",
        )

        # Stage panels must not hardcode a regex excluding daemon_extract
        for key in ("panel-20", "panel-52"):
            for pq in self.dashboard["spec"]["elements"][key]["spec"]["data"]["spec"]["queries"]:
                expr = pq["spec"]["query"]["spec"]["expr"]
                self.assertNotIn("stage=~", expr, f"{key} should not hardcode stage allowlist")

    def test_live_metrics_endpoint_compatibility(self) -> None:
        try:
            with urllib.request.urlopen(LIVE_METRICS_URL, timeout=3) as resp:
                raw = resp.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            self.skipTest(f"Live metrics endpoint {LIVE_METRICS_URL} unavailable: {exc}")

        live_types: dict[str, str] = {}
        live_series: set[str] = set()
        live_values: dict[str, float] = {}
        for line in raw.splitlines():
            m_type = re.match(r"^# TYPE (\S+)\s+(\S+)", line)
            if m_type:
                live_types[m_type.group(1)] = m_type.group(2)
                continue
            if line and not line.startswith("#"):
                m_val = re.match(r"^([a-zA-Z0-9_:]+)(\{[^}]*\})?\s+([0-9eE.+\-]+|NaN|\+Inf|-Inf)$", line)
                if m_val:
                    metric_name = m_val.group(1)
                    live_series.add(metric_name)
                    if not m_val.group(2):
                        try:
                            live_values[metric_name] = float(m_val.group(3))
                        except ValueError:
                            pass

        # Verify every metric referenced by the dashboard is live on :2112/metrics
        for panel_key, ref_id, expr in iter_vm_queries(self.dashboard):
            for token in METRIC_TOKEN_RE.findall(expr):
                base = normalize_metric_name(token, live_types)
                self.assertIn(
                    base,
                    live_types,
                    f"Metric {token!r} (base {base!r}) in {panel_key}:{ref_id} not live at {LIVE_METRICS_URL}",
                )
                if token.endswith("_bucket"):
                    self.assertEqual(live_types[base], "histogram")
                    self.assertIn(token, live_series, f"Live histogram bucket {token!r} not emitted")

        # Verify every live analyzer_* metric is covered by the dashboard
        live_analyzer = {m for m in live_types if m.startswith("analyzer_")}
        dashboard_analyzer = {
            normalize_metric_name(tok, live_types)
            for _, _, expr in iter_vm_queries(self.dashboard)
            for tok in METRIC_TOKEN_RE.findall(expr)
            if tok.startswith("analyzer_")
        }
        self.assertEqual(
            sorted(live_analyzer - dashboard_analyzer),
            [],
            "Live analyzer_* metrics missing from dashboard",
        )

        # Verify ETA-derived queue estimate produces a sensible finite non-negative integer
        eta = live_values.get("analyzer_eta_seconds", 0.0)
        avg_task = live_values.get("analyzer_avg_task_duration_seconds", 0.0)
        est_queue = round(eta / max(avg_task, 0.001))
        self.assertGreaterEqual(est_queue, 0)

    def test_victoriametrics_query_parser_validation(self) -> None:
        probe_url = VM_QUERY_URL + "?" + urllib.parse.urlencode({"query": "1"})
        try:
            with urllib.request.urlopen(probe_url, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            self.skipTest(f"VictoriaMetrics query endpoint {VM_QUERY_URL} unavailable: {exc}")

        for panel_key, ref_id, expr in iter_vm_queries(self.dashboard):
            url = VM_QUERY_URL + "?" + urllib.parse.urlencode({"query": expr})
            with urllib.request.urlopen(url, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(
                body.get("status"),
                "success",
                f"VictoriaMetrics rejected {panel_key}:{ref_id} ({expr!r}): {body}",
            )


if __name__ == "__main__":
    unittest.main()

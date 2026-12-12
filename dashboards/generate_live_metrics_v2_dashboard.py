"""Generate a non-replacing Grafana 13 / Scenes v2 dashboard covering all live
metrics currently exposed by the FLAC Analyzer Orchestrator (:2112/metrics).

Design goals:
- Pure builder (`build_live_metrics_dashboard`) separated from file I/O.
- Uses a distinct dashboard slug (`flac-analyzer-live-metrics-v2`) and distinct
  output filenames so existing dashboards are never overwritten.
- Covers 100% of the 50 `analyzer_*` metrics currently exposed by the live
  orchestrator (plus core `process_*` and `go_*` runtime metrics and Loki logs).
- Exposes an ETA-derived remaining queue estimate alongside raw
  `analyzer_queue_length` so backlog is immediately visible without replacing
  the running orchestrator binary.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import yaml

DASHBOARD_SLUG = "flac-analyzer-live-metrics-v2"
DASHBOARD_TITLE = "🎵 FLAC Analyzer - Live Metrics Full Observability (v2.2 / Non-Replacing)"
DEFAULT_OUT_DIR = Path(__file__).resolve().parent
DEFAULT_JSON_NAME = "flac_analyzer_live_metrics_v2_dashboard.json"
DEFAULT_YAML_NAME = "flac_analyzer_live_metrics_v2_dashboard.yaml"

VM_DATASOURCE_VAR = "${db_victoriametrics}"
LOKI_DATASOURCE_VAR = "${db_loki}"
VIZ_VERSION = "13.1.1"


def _vm_query(
    ref_id: str,
    expr: str,
    *,
    legend: str | None = None,
    instant: bool = False,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "editorMode": "code",
        "expr": expr,
        "format": "time_series",
        "range": not instant,
    }
    if legend is not None:
        spec["legendFormat"] = legend
    if instant:
        spec["exemplar"] = False
        spec["instant"] = True
    return {
        "kind": "PanelQuery",
        "spec": {
            "hidden": False,
            "query": {
                "datasource": {"name": VM_DATASOURCE_VAR},
                "group": "victoriametrics-metrics-datasource",
                "kind": "DataQuery",
                "spec": spec,
                "version": "v0",
            },
            "refId": ref_id,
        },
    }


def _loki_query(ref_id: str, expr: str, legend: str) -> dict[str, Any]:
    return {
        "kind": "PanelQuery",
        "spec": {
            "hidden": False,
            "query": {
                "datasource": {"name": LOKI_DATASOURCE_VAR},
                "group": "loki",
                "kind": "DataQuery",
                "spec": {
                    "direction": "backward",
                    "editorMode": "code",
                    "expr": expr,
                    "legendFormat": legend,
                    "queryType": "range",
                },
                "version": "v0",
            },
            "refId": ref_id,
        },
    }


def _panel_envelope(
    panel_id: int,
    title: str,
    description: str,
    queries: list[dict[str, Any]],
    viz_config: dict[str, Any],
) -> dict[str, Any]:
    return {
        "kind": "Panel",
        "spec": {
            "data": {
                "kind": "QueryGroup",
                "spec": {
                    "queries": queries,
                    "queryOptions": {},
                    "transformations": [],
                },
            },
            "description": description,
            "id": panel_id,
            "links": [],
            "title": title,
            "vizConfig": viz_config,
        },
    }


def _stat_viz(
    *,
    unit: str = "short",
    decimals: int | None = 1,
    steps: list[dict[str, Any]] | None = None,
    text_mode: str = "value_and_name",
    graph_mode: str = "area",
    overrides: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "color": {"mode": "thresholds"},
        "thresholds": {
            "mode": "absolute",
            "steps": steps or [{"color": "green", "value": 0}],
        },
        "unit": unit,
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "group": "stat",
        "kind": "VizConfig",
        "spec": {
            "fieldConfig": {
                "defaults": defaults,
                "overrides": overrides or [],
            },
            "options": {
                "colorMode": "value",
                "graphMode": graph_mode,
                "justifyMode": "auto",
                "orientation": "auto",
                "percentChangeColorMode": "standard",
                "reduceOptions": {
                    "calcs": ["lastNotNull"],
                    "fields": "",
                    "values": False,
                },
                "showPercentChange": False,
                "textMode": text_mode,
                "wideLayout": True,
            },
        },
        "version": VIZ_VERSION,
    }


def _timeseries_viz(
    *,
    unit: str = "short",
    axis_label: str = "",
    fill_opacity: int = 12,
    overrides: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "group": "timeseries",
        "kind": "VizConfig",
        "spec": {
            "fieldConfig": {
                "defaults": {
                    "color": {"mode": "palette-classic"},
                    "custom": {
                        "axisBorderShow": False,
                        "axisCenteredZero": False,
                        "axisColorMode": "text",
                        "axisLabel": axis_label,
                        "axisPlacement": "left",
                        "barAlignment": 0,
                        "barWidthFactor": 0.6,
                        "drawStyle": "line",
                        "fillOpacity": fill_opacity,
                        "gradientMode": "opacity",
                        "hideFrom": {
                            "legend": False,
                            "tooltip": False,
                            "viz": False,
                        },
                        "insertNulls": False,
                        "lineInterpolation": "linear",
                        "lineWidth": 2,
                        "pointSize": 5,
                        "scaleDistribution": {"type": "linear"},
                        "showPoints": "auto",
                        "showValues": False,
                        "spanNulls": True,
                        "stacking": {"group": "A", "mode": "none"},
                        "thresholdsStyle": {"mode": "off"},
                    },
                    "thresholds": {
                        "mode": "absolute",
                        "steps": [{"color": "green", "value": 0}],
                    },
                    "unit": unit,
                },
                "overrides": overrides or [],
            },
            "options": {
                "annotations": {"clustering": -1, "multiLane": False},
                "legend": {
                    "calcs": ["lastNotNull", "mean", "max"],
                    "displayMode": "table",
                    "enableFacetedFilter": False,
                    "overflow": "ellipsis",
                    "placement": "bottom",
                    "showLegend": True,
                },
                "tooltip": {
                    "hideZeros": False,
                    "mode": "multi",
                    "sort": "desc",
                },
            },
        },
        "version": VIZ_VERSION,
    }


def _piechart_viz(*, unit: str = "s") -> dict[str, Any]:
    return {
        "group": "piechart",
        "kind": "VizConfig",
        "spec": {
            "fieldConfig": {
                "defaults": {
                    "color": {"fixedColor": "#73BF69", "mode": "palette-classic"},
                    "custom": {
                        "hideFrom": {
                            "legend": False,
                            "tooltip": False,
                            "viz": False,
                        }
                    },
                    "noValue": "...",
                    "unit": unit,
                },
                "overrides": [],
            },
            "options": {
                "displayLabels": ["percent"],
                "legend": {
                    "displayMode": "table",
                    "overflow": "ellipsis",
                    "placement": "right",
                    "showLegend": True,
                    "values": ["value", "percent"],
                },
                "pieType": "donut",
                "reduceOptions": {
                    "calcs": ["lastNotNull"],
                    "fields": "",
                    "values": False,
                },
                "sort": "desc",
                "tooltip": {
                    "hideZeros": False,
                    "mode": "multi",
                    "sort": "none",
                },
            },
        },
        "version": VIZ_VERSION,
    }


def _logs_viz() -> dict[str, Any]:
    return {
        "group": "logs",
        "kind": "VizConfig",
        "spec": {
            "fieldConfig": {"defaults": {}, "overrides": []},
            "options": {
                "dedupStrategy": "none",
                "enableInfiniteScrolling": True,
                "enableLogDetails": True,
                "fontSize": "small",
                "prettifyLogMessage": False,
                "showControls": True,
                "showFieldSelector": False,
                "showLabels": False,
                "showLevel": True,
                "showTime": True,
                "sortOrder": "Descending",
                "syntaxHighlighting": True,
                "timestampResolution": "ms",
                "unwrappedColumns": True,
                "wrapLogMessage": False,
            },
        },
        "version": VIZ_VERSION,
    }


def _grid_item(name: str, x: int, y: int, width: int, height: int) -> dict[str, Any]:
    return {
        "kind": "GridLayoutItem",
        "spec": {
            "element": {"kind": "ElementReference", "name": name},
            "height": height,
            "width": width,
            "x": x,
            "y": y,
        },
    }


def _right_axis_override(regex: str, label: str, unit: str, dashed: bool = True) -> dict[str, Any]:
    props: list[dict[str, Any]] = [
        {"id": "custom.axisPlacement", "value": "right"},
        {"id": "custom.axisLabel", "value": label},
        {"id": "unit", "value": unit},
    ]
    if dashed:
        props.append({"id": "custom.lineStyle", "value": {"dash": [8, 6], "fill": "dash"}})
    return {
        "matcher": {"id": "byRegexp", "options": regex},
        "properties": props,
    }


def build_live_metrics_dashboard() -> dict[str, Any]:
    """Construct the Grafana 13 / Scenes v2 dashboard covering all live metrics."""
    elements: dict[str, dict[str, Any]] = {}
    layout_items: list[dict[str, Any]] = []

    def add_panel(
        key: str,
        panel_id: int,
        x: int,
        y: int,
        w: int,
        h: int,
        title: str,
        description: str,
        queries: list[dict[str, Any]],
        viz_config: dict[str, Any],
    ) -> None:
        elements[key] = _panel_envelope(panel_id, title, description, queries, viz_config)
        layout_items.append(_grid_item(key, x, y, w, h))

    # --- Row 0 (y=0, h=4): Top KPI Stat Cards ---
    add_panel(
        "panel-1",
        1,
        0,
        0,
        4,
        4,
        "🎵 処理速度 (Tracks / Files / min)",
        "1分間あたりの処理完了トラック数およびファイル数",
        [
            _vm_query("A", "analyzer_tasks_per_minute", legend="Tracks/min"),
            _vm_query("B", "analyzer_files_per_minute", legend="Files/min"),
        ],
        _stat_viz(
            unit="short",
            decimals=1,
            steps=[
                {"color": "red", "value": 0},
                {"color": "yellow", "value": 1},
                {"color": "green", "value": 3},
                {"color": "super-light-green", "value": 6},
            ],
        ),
    )

    add_panel(
        "panel-2",
        2,
        4,
        0,
        4,
        4,
        "⏱️ 平均処理時間 (Track / File)",
        "1曲平均所要時間および1ファイル平均所要時間 (EMA)",
        [
            _vm_query("A", "analyzer_avg_task_duration_seconds", legend="Track平均"),
            _vm_query("B", "analyzer_avg_file_duration_seconds", legend="File平均"),
        ],
        _stat_viz(
            unit="s",
            decimals=1,
            steps=[
                {"color": "green", "value": 0},
                {"color": "yellow", "value": 45},
                {"color": "orange", "value": 90},
                {"color": "red", "value": 180},
            ],
        ),
    )

    add_panel(
        "panel-3",
        3,
        8,
        0,
        4,
        4,
        "⏳ 残り推定時間 (ETA)",
        "現在スループットに基づく全待機タスク完了までの推定時間",
        [
            _vm_query("A", "analyzer_eta_seconds", legend="ETA"),
        ],
        _stat_viz(
            unit="s",
            decimals=0,
            text_mode="value",
            steps=[
                {"color": "green", "value": 0},
                {"color": "yellow", "value": 86400},
                {"color": "orange", "value": 604800},
                {"color": "red", "value": 2592000},
            ],
        ),
    )

    add_panel(
        "panel-4",
        4,
        12,
        0,
        4,
        4,
        "📋 推定残りキュー (ETA逆算) / 生Queue長",
        "現状 analyzer_queue_length は unbuffered channel のため 0 張り付き。ETA / 平均トラック時間で SQLite 待機件数を推定表示し生値も併記",
        [
            _vm_query(
                "A",
                "round(analyzer_eta_seconds / clamp_min(analyzer_avg_task_duration_seconds, 0.001))",
                legend="推定残りキュー (ETA逆算)",
            ),
            _vm_query(
                "B",
                "analyzer_queue_length",
                legend="生 analyzer_queue_length",
            ),
        ],
        _stat_viz(
            unit="short",
            decimals=0,
            steps=[
                {"color": "green", "value": 0},
                {"color": "yellow", "value": 1000},
                {"color": "orange", "value": 20000},
                {"color": "red", "value": 50000},
            ],
        ),
    )

    add_panel(
        "panel-5",
        5,
        16,
        0,
        4,
        4,
        "⚙️ 稼働ワーカー / Demucs 並列枠",
        "稼働中ワーカー数、Demucs 実行枠使用数、動的並列上限",
        [
            _vm_query("A", "analyzer_active_workers", legend="Active Workers"),
            _vm_query("B", "analyzer_demucs_slots_in_use", legend="Demucs In-Use"),
            _vm_query("C", "analyzer_demucs_dynamic_limit", legend="Demucs Limit"),
        ],
        _stat_viz(
            unit="short",
            decimals=0,
            graph_mode="none",
            steps=[
                {"color": "blue", "value": 0},
                {"color": "green", "value": 1},
            ],
        ),
    )

    add_panel(
        "panel-6",
        6,
        20,
        0,
        4,
        4,
        "✅ 累計実績 / リトライ / エラー",
        "完了トラック数・完了ファイル数・retry_pending 累計・エラー累計",
        [
            _vm_query("A", 'sum(analyzer_tasks_total{status="success"})', legend="Tracks Success"),
            _vm_query("B", 'sum(analyzer_files_total{status="success"})', legend="Files Success"),
            _vm_query("C", 'sum(analyzer_tasks_total{status="retry_pending"})', legend="Retry Pending (累計)"),
            _vm_query("D", "analyzer_errors_total", legend="Errors"),
        ],
        _stat_viz(
            unit="short",
            decimals=0,
            graph_mode="none",
            steps=[{"color": "green", "value": 0}],
            overrides=[
                {
                    "matcher": {"id": "byName", "options": "Retry Pending (累計)"},
                    "properties": [
                        {
                            "id": "thresholds",
                            "value": {
                                "mode": "absolute",
                                "steps": [
                                    {"color": "green", "value": 0},
                                    {"color": "yellow", "value": 100},
                                    {"color": "orange", "value": 1000},
                                ],
                            },
                        }
                    ],
                },
                {
                    "matcher": {"id": "byName", "options": "Errors"},
                    "properties": [
                        {
                            "id": "thresholds",
                            "value": {
                                "mode": "absolute",
                                "steps": [
                                    {"color": "green", "value": 0},
                                    {"color": "red", "value": 1},
                                ],
                            },
                        }
                    ],
                },
            ],
        ),
    )

    # --- Row 1 (y=4, h=8): Throughput & Track/File Latency ---
    add_panel(
        "panel-10",
        10,
        0,
        4,
        12,
        8,
        "📈 処理速度 ＆ トラック所要時間 (Throughput & Track Latency)",
        "スループット (tracks/min, files/min) とトラック処理時間 (EMA / 直近 / P95)",
        [
            _vm_query("A", "analyzer_tasks_per_minute", legend="処理速度 (tracks/min)"),
            _vm_query("B", "analyzer_files_per_minute", legend="処理速度 (files/min)"),
            _vm_query("C", "analyzer_avg_task_duration_seconds", legend="所要時間 EMA (秒)"),
            _vm_query("D", "analyzer_last_task_duration_seconds", legend="所要時間 直近 (秒)"),
            _vm_query(
                "E",
                "histogram_quantile(0.95, sum by (le) (rate(analyzer_task_duration_seconds_bucket[5m])))",
                legend="所要時間 P95 (秒)",
            ),
        ],
        _timeseries_viz(
            unit="short",
            axis_label="処理数 / 分",
            overrides=[_right_axis_override("/所要時間/", "所要時間 (秒)", "s")],
        ),
    )

    add_panel(
        "panel-11",
        11,
        12,
        4,
        12,
        8,
        "💿 ファイル単位所要時間 ＆ 完了・リトライレート",
        "ファイル全体の所要時間 (EMA / 直近 / P95) と 5分間完了/リトライ発生ペース",
        [
            _vm_query("A", "analyzer_avg_file_duration_seconds", legend="ファイル所要時間 EMA (秒)"),
            _vm_query("B", "analyzer_last_file_duration_seconds", legend="ファイル所要時間 直近 (秒)"),
            _vm_query(
                "C",
                "histogram_quantile(0.95, sum by (le) (rate(analyzer_file_duration_seconds_bucket[5m])))",
                legend="ファイル所要時間 P95 (秒)",
            ),
            _vm_query(
                "D",
                'rate(analyzer_tasks_total{status="retry_pending"}[5m]) * 60',
                legend="Retry Pending 発生/分",
            ),
            _vm_query(
                "E",
                'rate(analyzer_files_total{status="success"}[5m]) * 60',
                legend="ファイル完了/分 (rate)",
            ),
        ],
        _timeseries_viz(
            unit="s",
            axis_label="ファイル所要時間 (秒)",
            overrides=[_right_axis_override("/\\/分/", "件数 / 分", "short")],
        ),
    )

    # --- Row 2 (y=12, h=8): Stage & Python Internal Profiles ---
    add_panel(
        "panel-20",
        20,
        0,
        12,
        12,
        8,
        "🔍 ステージ別所要時間 (全ステージ: daemon_extract 含む)",
        "各パイプラインステージの直近時間・P95 および SHM 割当 P95（ハードコードフィルタ撤廃で daemon_extract も表示）",
        [
            _vm_query("A", "analyzer_last_stage_duration_seconds", legend="{{stage}} (last)"),
            _vm_query(
                "B",
                "histogram_quantile(0.95, sum by (stage, le) (rate(analyzer_stage_duration_seconds_bucket[5m])))",
                legend="{{stage}} (p95)",
            ),
            _vm_query(
                "C",
                "histogram_quantile(0.95, sum by (le) (rate(analyzer_shm_alloc_duration_seconds_bucket[5m])))",
                legend="shm_alloc (p95)",
            ),
        ],
        _timeseries_viz(unit="s", axis_label="所要時間 (秒)"),
    )

    add_panel(
        "panel-21",
        21,
        12,
        12,
        12,
        8,
        "🐍 Python 内部ステッププロファイル (demucs / harmonics / tagger / hash)",
        "Python ワーカー内部サブステップごとの直近時間と P95",
        [
            _vm_query(
                "A",
                "analyzer_python_last_stage_duration_seconds",
                legend="{{component}}/{{step}} (last)",
            ),
            _vm_query(
                "B",
                "histogram_quantile(0.95, sum by (component, step, le) (rate(analyzer_python_stage_duration_seconds_bucket[5m])))",
                legend="{{component}}/{{step}} (p95)",
            ),
        ],
        _timeseries_viz(unit="s", axis_label="所要時間 (秒)"),
    )

    # --- Row 3 (y=20, h=8): Demucs Pool & Contention / Wait ---
    add_panel(
        "panel-30",
        30,
        0,
        20,
        12,
        8,
        "🎛️ Demucs デーモンプール ＆ 待機ワーカー数",
        "Demucs 常駐プールサイズ・稼働スロット・動的並列上限・Demucs/Tensor 待機ワーカー数",
        [
            _vm_query("A", "analyzer_demucs_daemon_pool_size", legend="Daemon Pool Size"),
            _vm_query("B", "analyzer_demucs_daemon_active_slots", legend="Daemon Active Slots"),
            _vm_query("C", "analyzer_demucs_slots_in_use", legend="Demucs Slots In Use"),
            _vm_query("D", "analyzer_demucs_dynamic_limit", legend="Demucs Dynamic Limit"),
            _vm_query("E", "analyzer_demucs_queue_waiters", legend="Demucs Queue Waiters"),
            _vm_query("F", "analyzer_tensor_queue_waiters", legend="Tensor Queue Waiters"),
        ],
        _timeseries_viz(unit="short", axis_label="スロット / ワーカー数"),
    )

    add_panel(
        "panel-31",
        31,
        12,
        20,
        12,
        8,
        "⏳ リソース待機時間 (Demucs / Tensor / GPU / Gatekeeper)",
        "各リソースセマフォおよび Gatekeeper での直近待機時間と P95",
        [
            _vm_query("A", "analyzer_last_demucs_wait_seconds", legend="Demucs Wait (last)"),
            _vm_query("B", "analyzer_last_tensor_wait_seconds", legend="Tensor Wait (last)"),
            _vm_query("C", "analyzer_last_gpu_wait_seconds", legend="GPU Wait (last)"),
            _vm_query("D", "analyzer_last_gatekeeper_wait_seconds", legend="Gatekeeper Wait (last)"),
            _vm_query(
                "E",
                "histogram_quantile(0.95, sum by (le) (rate(analyzer_demucs_wait_seconds_bucket[5m])))",
                legend="Demucs Wait (p95)",
            ),
            _vm_query(
                "F",
                "histogram_quantile(0.95, sum by (le) (rate(analyzer_tensor_wait_seconds_bucket[5m])))",
                legend="Tensor Wait (p95)",
            ),
            _vm_query(
                "G",
                "histogram_quantile(0.95, sum by (le) (rate(analyzer_gpu_wait_seconds_bucket[5m])))",
                legend="GPU Wait (p95)",
            ),
            _vm_query(
                "H",
                "histogram_quantile(0.95, sum by (le) (rate(analyzer_gatekeeper_wait_seconds_bucket[5m])))",
                legend="Gatekeeper Wait (p95)",
            ),
        ],
        _timeseries_viz(unit="s", axis_label="待機時間 (秒)"),
    )

    # --- Row 4 (y=28, h=8): GPU / VRAM Telemetry & Health ---
    add_panel(
        "panel-40",
        40,
        0,
        28,
        12,
        8,
        "🎮 GPU VRAM 内訳 (Dedicated / Shared / Committed)",
        "専用 VRAM 総量・使用量・検証済み空き容量、共有 GPU メモリ、総コミットメモリ",
        [
            _vm_query("A", "analyzer_gpu_dedicated_total_bytes", legend="Dedicated Total"),
            _vm_query("B", "analyzer_gpu_dedicated_used_bytes", legend="Dedicated Used"),
            _vm_query("C", "analyzer_gpu_dedicated_available_bytes", legend="Dedicated Available"),
            _vm_query("D", "analyzer_gpu_shared_used_bytes", legend="Shared Used"),
            _vm_query("E", "analyzer_gpu_total_committed_bytes", legend="Total Committed"),
        ],
        _timeseries_viz(unit="bytes", axis_label="VRAM (Bytes)"),
    )

    add_panel(
        "panel-41",
        41,
        12,
        28,
        12,
        8,
        "🩺 GPU 使用率・スロットル・テレメトリ鮮度 ＆ 有効フラグ",
        "GPU 使用率、サンプル経過秒、スロットル累計、各テレメトリ有効フラグ (0/1) と容量ソース",
        [
            _vm_query("A", "analyzer_gpu_utilization_percent", legend="GPU Utilization (%)"),
            _vm_query("B", "analyzer_gpu_sample_age_seconds", legend="Sample Age (s)"),
            _vm_query("C", "analyzer_gpu_throttle_events_total", legend="Throttle Events (累計)"),
            _vm_query("D", "analyzer_gpu_dedicated_valid", legend="Valid: Dedicated"),
            _vm_query("E", "analyzer_gpu_dedicated_available_valid", legend="Valid: Available"),
            _vm_query("F", "analyzer_gpu_shared_valid", legend="Valid: Shared"),
            _vm_query("G", "analyzer_gpu_committed_valid", legend="Valid: Committed"),
            _vm_query("H", "analyzer_gpu_utilization_valid", legend="Valid: Utilization"),
            _vm_query("I", "analyzer_gpu_dedicated_capacity_source", legend="Capacity Source"),
        ],
        _timeseries_viz(
            unit="percent",
            axis_label="GPU 使用率 (%)",
            overrides=[
                _right_axis_override("/(Sample Age|Throttle|Valid:|Capacity Source)/", "フラグ / 秒 / 回数", "short"),
            ],
        ),
    )

    # --- Row 5 (y=36, h=8): System Resources, Go Runtime, Stage Share ---
    add_panel(
        "panel-50",
        50,
        0,
        36,
        8,
        8,
        "💾 システムメモリ ＆ ディスク残量",
        "空き RAM、Orchestrator プロセス RSS、キュー/一時領域ディスク空き容量",
        [
            _vm_query("A", "analyzer_ram_available_bytes", legend="Available RAM"),
            _vm_query("B", "process_resident_memory_bytes", legend="Orchestrator RSS"),
            _vm_query("C", "analyzer_disk_free_bytes", legend="Disk Free"),
        ],
        _timeseries_viz(unit="bytes", axis_label="容量 (Bytes)"),
    )

    add_panel(
        "panel-51",
        51,
        8,
        36,
        8,
        8,
        "⚡ プロセス CPU 負荷 ＆ Go ランタイム",
        "Orchestrator CPU 使用率、Goroutines 数、OS スレッド数",
        [
            _vm_query("A", "rate(process_cpu_seconds_total[1m]) * 100", legend="CPU Usage (%)"),
            _vm_query("B", "go_goroutines", legend="Goroutines"),
            _vm_query("C", "go_threads", legend="OS Threads"),
        ],
        _timeseries_viz(
            unit="percent",
            axis_label="CPU (%)",
            overrides=[_right_axis_override("/(Goroutines|OS Threads)/", "本数", "short")],
        ),
    )

    add_panel(
        "panel-52",
        52,
        16,
        36,
        8,
        8,
        "🍰 ステージ別平均処理時間比率 (全ステージ)",
        "全ステージ（daemon_extract を含む）の平均所要時間構成比",
        [
            _vm_query(
                "A",
                "analyzer_avg_stage_duration_seconds > 0",
                legend="{{stage}}",
                instant=True,
            ),
        ],
        _piechart_viz(unit="s"),
    )

    # --- Row 6 (y=44, h=8): Loki Logs ---
    add_panel(
        "panel-60",
        60,
        0,
        44,
        24,
        8,
        "📋 Analyzer 実行ログ (Loki Stream)",
        "Orchestrator および各ワーカープロセスのリアルタイムログ",
        [
            _loki_query(
                "A",
                '{source=~"(?i).*flac.*|.*analyzer.*|.*orchestrator.*"} |= "" | json | label_format computer="{{.computer}}", level="{{.level}}", message="{{.message}}"',
                "computer, level, message",
            ),
        ],
        _logs_viz(),
    )

    return {
        "apiVersion": "dashboard.grafana.app/v2",
        "kind": "Dashboard",
        "metadata": {
            "name": DASHBOARD_SLUG,
        },
        "spec": {
            "annotations": [
                {
                    "kind": "AnnotationQuery",
                    "spec": {
                        "builtIn": True,
                        "enable": True,
                        "hide": True,
                        "iconColor": "rgba(0, 211, 255, 1)",
                        "name": "Annotations & Alerts",
                        "query": {
                            "datasource": {"name": "-- Grafana --"},
                            "group": "grafana",
                            "kind": "DataQuery",
                            "spec": {},
                            "version": "v0",
                        },
                    },
                }
            ],
            "cursorSync": "Off",
            "description": "FLAC Analyzer 現在取得可能な全50種 analyzer_* メトリクス＋Go/Process/Loki を網羅した新規ダッシュボード（既存ダッシュボード非置換）",
            "editable": True,
            "elements": elements,
            "layout": {
                "kind": "GridLayout",
                "spec": {
                    "items": layout_items,
                },
            },
            "links": [],
            "liveNow": False,
            "preload": False,
            "tags": [
                "flac-analyzer",
                "orchestrator",
                "audio",
                "victoriametrics",
                "live-metrics",
                "v2.2",
            ],
            "timeSettings": {
                "autoRefresh": "10s",
                "autoRefreshIntervals": [
                    "5s",
                    "10s",
                    "30s",
                    "1m",
                    "5m",
                    "15m",
                    "30m",
                    "1h",
                    "2h",
                    "1d",
                ],
                "fiscalYearStartMonth": 0,
                "from": "now-3h",
                "hideTimepicker": False,
                "timezone": "Asia/Tokyo",
                "to": "now",
            },
            "title": DASHBOARD_TITLE,
            "variables": [
                {
                    "kind": "DatasourceVariable",
                    "spec": {
                        "allowCustomValue": True,
                        "current": {
                            "text": "victoriametrics-metrics-datasource",
                            "value": "dfptek8zvsgzkd",
                        },
                        "hide": "inControlsMenu",
                        "includeAll": False,
                        "label": "db_victoriametrics",
                        "multi": False,
                        "name": "db_victoriametrics",
                        "options": [],
                        "pluginId": "victoriametrics-metrics-datasource",
                        "refresh": "onDashboardLoad",
                        "regex": "",
                        "skipUrlSync": False,
                    },
                },
                {
                    "kind": "DatasourceVariable",
                    "spec": {
                        "allowCustomValue": True,
                        "current": {
                            "text": "loki",
                            "value": "efptf4f0yu0hsf",
                        },
                        "hide": "inControlsMenu",
                        "includeAll": False,
                        "label": "db_loki",
                        "multi": False,
                        "name": "db_loki",
                        "options": [],
                        "pluginId": "loki",
                        "refresh": "onDashboardLoad",
                        "regex": "",
                        "skipUrlSync": False,
                    },
                },
            ],
        },
    }


def write_dashboard_files(out_dir: Path = DEFAULT_OUT_DIR) -> tuple[Path, Path]:
    """Generate new non-replacing JSON and YAML dashboard files in `out_dir`."""
    dashboard = build_live_metrics_dashboard()
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / DEFAULT_JSON_NAME
    yaml_path = out_dir / DEFAULT_YAML_NAME

    json_path.write_text(
        json.dumps(dashboard, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    yaml_path.write_text(
        yaml.safe_dump(dashboard, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return json_path, yaml_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate non-replacing Grafana Scenes v2 dashboard for live FLAC Analyzer metrics."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Output directory for generated JSON/YAML dashboard files.",
    )
    args = parser.parse_args()
    json_path, yaml_path = write_dashboard_files(args.out_dir)
    print(f"Generated JSON: {json_path} ({json_path.stat().st_size} bytes)")
    print(f"Generated YAML: {yaml_path} ({yaml_path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

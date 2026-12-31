from __future__ import annotations

from collections import OrderedDict
from typing import Any


def _deep_merge_dict(base: dict[str, Any], delta: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in delta.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = v
    return out


def _expand_samples(samples: list[dict[str, Any]], diff_mode: str) -> list[dict[str, Any]]:
    if not samples or diff_mode != "delta":
        return samples
    expanded: list[dict[str, Any]] = []
    running: dict[str, Any] = {}
    for idx, sample in enumerate(samples):
        if idx == 0:
            running = dict(sample)
            expanded.append(dict(running))
        else:
            running = _deep_merge_dict(running, sample)
            expanded.append(dict(running))
    return expanded


def _flatten_metrics(obj: Any, prefix: str, out: dict[str, Any]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            _flatten_metrics(v, key, out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _flatten_metrics(v, f"{prefix}[{i}]", out)
    else:
        out[prefix] = obj


def _extract_sample_metrics(sample: dict[str, Any]) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    for section in ("tracked_nodes", "custom_providers", "custom_monitors"):
        val = sample.get(section)
        if isinstance(val, dict) and val:
            _flatten_metrics(val, section, metrics)
    return metrics


def _extract_trace_series(summary: dict[str, Any]) -> list[dict[str, Any]]:
    raw_samples = summary.get("telemetry_samples")
    if isinstance(raw_samples, list) and raw_samples:
        diff_mode = str(summary.get("telemetry_diff_mode") or "full")
        dict_samples = [s for s in raw_samples if isinstance(s, dict)]
        return _expand_samples(dict_samples, diff_mode)
    frames = summary.get("frames")
    if isinstance(frames, list):
        frame_tels = [
            f["telemetry"]
            for f in frames
            if isinstance(f, dict) and isinstance(f.get("telemetry"), dict)
        ]
        if frame_tels:
            return frame_tels
    return []


class ExperimentTraceStore:
    """Bounded in-memory store for reproducible experiment traces and A/B diffs."""

    def __init__(self, max_traces: int = 32) -> None:
        self._max_traces = max(1, int(max_traces))
        self._traces: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def save(self, name: str, summary: dict[str, Any]) -> dict[str, Any]:
        key = name.strip()
        series = _extract_trace_series(summary)
        record = {
            "name": key,
            "sample_count": len(series),
            "series": series,
            "started_sim_tick": summary.get("started_sim_tick"),
            "ended_sim_tick": summary.get("ended_sim_tick"),
            "frame_count": int(summary.get("frame_count", 0)),
        }
        if key in self._traces:
            self._traces.move_to_end(key)
        self._traces[key] = record
        while len(self._traces) > self._max_traces:
            self._traces.popitem(last=False)
        return record

    def get(self, name: str) -> dict[str, Any] | None:
        return self._traces.get(name.strip())

    def compare(
        self,
        baseline_name: str,
        current_summary: dict[str, Any],
        *,
        tolerance: float = 1e-5,
    ) -> dict[str, Any]:
        key = baseline_name.strip()
        baseline = self._traces.get(key)
        if baseline is None:
            return {
                "baseline_name": key,
                "found": False,
                "matched": False,
                "error": f"No saved trace named '{key}'",
                "available_traces": list(self._traces.keys()),
            }

        series_a: list[dict[str, Any]] = baseline["series"]
        series_b: list[dict[str, Any]] = _extract_trace_series(current_summary)
        common_len = min(len(series_a), len(series_b))

        first_divergent_tick: int | None = None
        max_delta_by_metric: dict[str, float] = {}
        non_numeric_diffs: list[dict[str, Any]] = []
        diffs_count = 0

        for idx in range(common_len):
            metrics_a = _extract_sample_metrics(series_a[idx])
            metrics_b = _extract_sample_metrics(series_b[idx])
            all_keys = sorted(set(metrics_a.keys()) | set(metrics_b.keys()))
            sample_diverged = False
            for mkey in all_keys:
                va = metrics_a.get(mkey)
                vb = metrics_b.get(mkey)
                if (
                    isinstance(va, (int, float))
                    and not isinstance(va, bool)
                    and isinstance(vb, (int, float))
                    and not isinstance(vb, bool)
                ):
                    delta = abs(float(vb) - float(va))
                    if delta > tolerance:
                        sample_diverged = True
                        diffs_count += 1
                        prev_max = max_delta_by_metric.get(mkey, 0.0)
                        if delta > prev_max:
                            max_delta_by_metric[mkey] = round(delta, 6)
                elif va != vb:
                    sample_diverged = True
                    diffs_count += 1
                    if len(non_numeric_diffs) < 20:
                        non_numeric_diffs.append(
                            {"sample_index": idx, "metric": mkey, "a": va, "b": vb}
                        )
            if sample_diverged and first_divergent_tick is None:
                first_divergent_tick = idx

        if len(series_a) != len(series_b) and first_divergent_tick is None:
            first_divergent_tick = common_len

        matched = (
            len(series_a) == len(series_b)
            and first_divergent_tick is None
            and not max_delta_by_metric
            and not non_numeric_diffs
        )
        result: dict[str, Any] = {
            "baseline_name": key,
            "found": True,
            "matched": matched,
            "sample_count_a": len(series_a),
            "sample_count_b": len(series_b),
            "first_divergent_tick": first_divergent_tick,
            "max_delta_by_metric": max_delta_by_metric,
            "diffs_count": diffs_count,
        }
        if non_numeric_diffs:
            result["non_numeric_diffs"] = non_numeric_diffs
        return result

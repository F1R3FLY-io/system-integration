"""Performance metrics and deploy lifecycle tracking.

Provides Prometheus metrics scraping, percentile calculations, and
background deploy inclusion/finalization tracking for load and
degradation tests.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import re
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------

# Histogram _sum/_count pairs to scrape from /metrics.
# Labeled metrics (e.g. different phase values) are summed together.
METRICS_TO_SCRAPE = [
    "block_validation_step_checkpoint_time",
    "block_validation_step_bonds_cache_time",
    "block_validation_step_block_summary_time",
    "block_processing_stage_parents_post_state_time",
    # parents-post-state sub-stages — attribute the multi-parent merge cost.
    # Names track the node's metrics_constants.rs parents-post-state family
    # (f1r3node-rust PR #362 and follow-ups replaced the old
    # floor_compute / fs_seal / scope_build / merge buckets): cache lookup,
    # floor derive, base checks, ancestor collection, mergeable recompute,
    # prior-rejection walk, the dag_merger::merge call itself, and post-merge.
    "block_processing_stage_parents_post_state_cache_lookup_time",
    "block_processing_stage_parents_post_state_floor_derive_time",
    "block_processing_stage_parents_post_state_base_holds_floor_time",
    "block_processing_stage_parents_post_state_base_lineage_walk_time",
    "block_processing_stage_parents_post_state_collect_ancestors_time",
    "block_processing_stage_parents_post_state_ensure_mergeable_time",
    "block_processing_stage_parents_post_state_prior_rejection_counts_time",
    "block_processing_stage_parents_post_state_merge_call_time",
    "block_processing_stage_parents_post_state_post_merge_time",
    # The batched settled-sig indexes built inside the merge call: build time
    # plus depth (blocks walked) histograms, base and floor kept separate.
    "block_processing_stage_parents_post_state_settled_index_build_time",
    "block_processing_stage_parents_post_state_settled_index_blocks",
    "block_processing_stage_parents_post_state_settled_floor_index_build_time",
    "block_processing_stage_parents_post_state_settled_floor_index_blocks",
    # Histogram of |visible_blocks| per merge — a count, not a time.
    "compute_parents_post_state_merge_scope_size",
    "block_processing_stage_replay_time",
    "dag_merge_total_time",
    "dag_merge_index_time",
    "dag_merge_conflict_time",
    # dag_merger::merge pre-conflict phases — full attribution of the merge total
    # (index_build = per-scope-block DeployChainIndex build, the dominant fat-block cost).
    "dag_merge_actual_blocks_time",
    "dag_merge_index_build_time",
    "dag_merge_dedup_time",
    "dag_merge_branches_time",
    "dag_merge_conflicts_map_time",
    "dag_merge_rejection_options_time",
    "dag_merge_channel_reads_time",
    "dag_merge_combine_changes_time",
    "dag_merge_compute_trie_actions_time",
    "dag_merge_apply_trie_actions_time",
    "block_replay_phase_reset_time",
    "block_replay_phase_user_deploys_time",
    "block_replay_phase_system_deploys_time",
    "block_replay_phase_create_checkpoint_time",
    # Per-deploy replay breakdown
    "block_replay_deploy_rig_time",
    "block_replay_deploy_precharge_time",
    "block_replay_deploy_evaluate_time",
    "block_replay_deploy_refund_time",
    "block_replay_deploy_discard_event_log_time",
    "block_replay_deploy_check_replay_data_time",
    # System-deploy evaluation breakdown — what happens inside a precharge
    # or refund call (replay_system_deploy_internal -> eval_system_deploy ->
    # evaluate_system_source / consume_system_result).
    "block_replay_sysdeploy_eval_time",
    "block_replay_sysdeploy_check_time",
    "block_replay_sysdeploy_rig_time",
    "block_replay_sysdeploy_checkpoint_mergeable_time",
    "block_replay_sysdeploy_eval_evaluate_source_time",
    "block_replay_sysdeploy_eval_consume_result_time",
    # inj_attempt phases — the interior of every Rholang `evaluate` call:
    # set initial cost, charge parsing cost, build normalized term (parse),
    # reduce term (run AST through RSpace).
    "inj_attempt_set_initial_cost_time",
    "inj_attempt_charge_parsing_cost_time",
    "inj_attempt_build_normalized_term_time",
    "inj_attempt_reduce_term_time",
    # play_exploratory_par sub-step split (compute_bonds + active_validators).
    "bonds_cache_reset_time",
    "bonds_cache_inj_time",
    "bonds_cache_get_data_time",
    # Validate::block_summary sub-step breakdown.
    "block_validation_block_hash_time",
    "block_validation_timestamp_time",
    "block_validation_shard_identifier_time",
    "block_validation_deploys_shard_identifier_time",
    "block_validation_repeat_deploy_time",
    "block_validation_block_number_time",
    "block_validation_future_transaction_time",
    "block_validation_transaction_expiration_time",
    "block_validation_time_based_expiration_time",
    "block_validation_justification_follows_time",
    "block_validation_parents_time",
    "block_validation_sequence_number_time",
    "block_validation_justification_regressions_time",
    # Block creator (proposer side) phase breakdown.
    "block_creator_prepare_user_deploys_time",
    "block_creator_compute_parents_post_state_time",
    "block_creator_compute_deploys_checkpoint_time",
    "block_creator_package_block_time",
    "block_creator_total_time",
    # Finalization pipeline.
    "finalizer_run_time",
    "clique_oracle_compute_time",
    # compute_rejected_buffer_admits (called from compute_parents_post_state).
    "compute_rejected_buffer_admits_time",
    # DAG insert.
    "dag_insert_time",
    # Runtime spawn timing
    "runtime_spawn_time",
    "runtime_spawn_replay_time",
    # RSpace operation timing
    "comm_consume_time_seconds",
    "comm_produce_time_seconds",
    "install_time_seconds",
    "replay_consume_time_seconds",
    "replay_produce_time_seconds",
]

# Plain counters to scrape. metrics-exporter-prometheus renders `counter!`
# metrics as bare `name{labels} value` lines — no `_sum`/`_count` pair — so
# they need their own match; listing a counter in METRICS_TO_SCRAPE silently
# yields nothing. Deltas surface as `<name>.count` (for `..._time_ns` the
# delta is accumulated nanoseconds, not a call count).
COUNTERS_TO_SCRAPE = [
    # settled-sig probe closures invoked from inside the merge call: total
    # invocations and accumulated nanoseconds (avg = time_ns / calls).
    "block_processing_stage_parents_post_state_settled_probe_wrapper_calls",
    "block_processing_stage_parents_post_state_settled_probe_wrapper_time_ns",
    # Counter: is_mergeable_channel calls (every channel produce/consume).
    "is_mergeable_channel_calls",
    # Counter: the deterministic floor-distance backstop refusing a merge
    # (successor of the removed fallback_merge_scope_too_large_fired — the
    # silent single-parent fallback became an Err node-side).
    "compute_parents_post_state_merge_scope_backstop_error",
]


def percentiles(values: List[float], pcts: List[float]) -> List[float]:
    """Compute percentiles from a list of values.

    Args:
        values: Raw measurements.
        pcts: Percentile levels (e.g. [50, 95, 99]).

    Returns:
        List of percentile values, same length as pcts.
    """
    if not values:
        return [0.0] * len(pcts)
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    result = []
    for p in pcts:
        idx = (p / 100.0) * (n - 1)
        lo = int(math.floor(idx))
        hi = min(lo + 1, n - 1)
        frac = idx - lo
        result.append(sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac)
    return result


def scrape_metrics(node) -> Dict[str, float]:
    """Scrape Prometheus metrics from a node's /metrics endpoint.

    Returns a dict of metric_name -> value for histogram _sum and _count
    lines. Labeled metrics are summed together.
    """
    result: Dict[str, float] = {}
    try:
        resp = node.http_get("/metrics", timeout=10)
        for line in resp.text.splitlines():
            if line.startswith("#"):
                continue
            for metric in METRICS_TO_SCRAPE:
                for suffix in ("_sum", "_count"):
                    key = metric + suffix
                    if line.startswith(key + "{") or line.startswith(key + " "):
                        match = re.search(r"\s+([\d.eE+-]+)$", line)
                        if match:
                            val = float(match.group(1))
                            result[key] = result.get(key, 0) + val
            for counter in COUNTERS_TO_SCRAPE:
                if line.startswith(counter + "{") or line.startswith(counter + " "):
                    match = re.search(r"\s+([\d.eE+-]+)$", line)
                    if match:
                        val = float(match.group(1))
                        result[counter] = result.get(counter, 0) + val
    except Exception:
        pass
    return result


_SAMPLE = re.compile(r"^([A-Za-z_:][\w:]*)(?:\{([^}]*)\})?\s+(\S+)$")
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def metric_value(node, name: str, labels: Optional[Dict[str, str]] = None) -> float:
    """The sum of every sample of counter or gauge ``name`` on ``node`` whose
    labels include ``labels``. The exporter omits a metric until it is first
    recorded, so an absent metric reads as zero."""
    resp = node.http_get("/metrics", timeout=10)
    wanted = labels or {}
    total = 0.0
    for line in resp.text.splitlines():
        match = _SAMPLE.match(line)
        if match is None or match.group(1) not in (name, f"{name}_total"):
            continue
        sample_labels = dict(_LABEL.findall(match.group(2) or ""))
        if all(sample_labels.get(key) == value for key, value in wanted.items()):
            total += float(match.group(3))
    return total


def scrape_gauges(node, names: List[str]) -> Dict[str, float]:
    """Current values of the named gauges from a node's /metrics, labels summed.

    Raises when the endpoint cannot be read: a missing sample would otherwise
    read as an idle node.
    """
    values: Dict[str, float] = {}
    for line in node.http_get("/metrics", timeout=10).text.splitlines():
        if line.startswith("#"):
            continue
        name = line.split("{", 1)[0].split(" ", 1)[0]
        if name in names:
            values[name] = values.get(name, 0.0) + float(line.rsplit(" ", 1)[1])
    return values


def compute_metric_deltas(
    before: Dict[str, float],
    after: Dict[str, float],
) -> Dict[str, float]:
    """Compute per-block average times from histogram deltas.

    For each metric: (after_sum - before_sum) / (after_count - before_count).
    Returns dict of metric_name -> avg_seconds, plus metric_name.count -> delta_count.
    """
    result = {}
    for metric in METRICS_TO_SCRAPE:
        sum_key = metric + "_sum"
        count_key = metric + "_count"
        if sum_key in after and count_key in after:
            delta_sum = after.get(sum_key, 0) - before.get(sum_key, 0)
            delta_count = after.get(count_key, 0) - before.get(count_key, 0)
            if delta_count > 0:
                result[metric] = delta_sum / delta_count
            result[metric + ".count"] = delta_count
    for counter in COUNTERS_TO_SCRAPE:
        if counter in after:
            result[counter + ".count"] = after.get(counter, 0) - before.get(counter, 0)
    return result


def format_node_metrics(metrics: Dict[str, float]) -> str:
    """Format node metrics as a readable block for logging."""
    if not metrics:
        return "  (no node metrics available)"
    lines = []
    # Validation steps
    val_steps = [
        ("checkpoint", "block_validation_step_checkpoint_time"),
        ("bonds_cache", "block_validation_step_bonds_cache_time"),
        ("block_summary", "block_validation_step_block_summary_time"),
    ]
    lines.append("  Validation steps (avg per block):")
    for label, key in val_steps:
        avg = metrics.get(key, 0)
        count = metrics.get(key + ".count", 0)
        if count > 0:
            lines.append(f"    {label}: {avg * 1000:.0f}ms ({int(count)} blocks)")
    # bonds_cache sub-step breakdown
    bonds_sub = [
        ("reset (load hot store)", "bonds_cache_reset_time"),
        ("inj (Rholang query)", "bonds_cache_inj_time"),
        ("get_data (collect)", "bonds_cache_get_data_time"),
    ]
    bonds_sub_has_data = any(metrics.get(k + ".count", 0) > 0 for _, k in bonds_sub)
    if bonds_sub_has_data:
        lines.append("  bonds_cache breakdown (avg per call):")
        for label, key in bonds_sub:
            avg = metrics.get(key, 0)
            count = metrics.get(key + ".count", 0)
            if count > 0:
                lines.append(f"    {label}: {avg * 1000:.1f}ms ({int(count)} calls)")
    # block_summary sub-step breakdown
    summary_steps = [
        ("block_hash", "block_validation_block_hash_time"),
        ("timestamp", "block_validation_timestamp_time"),
        ("shard_identifier", "block_validation_shard_identifier_time"),
        ("deploys_shard_identifier", "block_validation_deploys_shard_identifier_time"),
        ("repeat_deploy", "block_validation_repeat_deploy_time"),
        ("block_number", "block_validation_block_number_time"),
        ("future_transaction", "block_validation_future_transaction_time"),
        ("transaction_expiration", "block_validation_transaction_expiration_time"),
        ("time_based_expiration", "block_validation_time_based_expiration_time"),
        ("justification_follows", "block_validation_justification_follows_time"),
        ("parents", "block_validation_parents_time"),
        ("sequence_number", "block_validation_sequence_number_time"),
        ("justification_regressions", "block_validation_justification_regressions_time"),
    ]
    summary_has_data = any(metrics.get(k + ".count", 0) > 0 for _, k in summary_steps)
    if summary_has_data:
        lines.append("  block_summary sub-steps (avg per call):")
        for label, key in summary_steps:
            avg = metrics.get(key, 0)
            count = metrics.get(key + ".count", 0)
            if count > 0:
                lines.append(f"    {label}: {avg * 1000:.2f}ms ({int(count)} calls)")
    # Checkpoint breakdown (merge vs replay)
    merge_key = "block_processing_stage_parents_post_state_time"
    replay_key = "block_processing_stage_replay_time"
    merge_avg = metrics.get(merge_key, 0)
    merge_count = metrics.get(merge_key + ".count", 0)
    replay_avg = metrics.get(replay_key, 0)
    replay_count = metrics.get(replay_key + ".count", 0)
    if merge_count > 0 or replay_count > 0:
        lines.append("  Checkpoint breakdown (avg per block):")
        if merge_count > 0:
            lines.append(
                f"    parents_post_state (merge): {merge_avg * 1000:.0f}ms ({int(merge_count)} blocks)"
            )
        if replay_count > 0:
            lines.append(
                f"    replay_block (execution): {replay_avg * 1000:.0f}ms ({int(replay_count)} blocks)"
            )
    # parents_post_state sub-stage breakdown — where the multi-parent merge cost
    # goes. Buckets follow the node's metrics_constants.rs parents-post-state
    # family (the old floor_compute / fs_seal / scope_build / merge names are
    # gone from the node). merge_call times the dag_merger::merge call alone;
    # the settled-sig probe wrapper and the settled index builds are indented
    # under it, mirroring how the node attributes that cost.
    _pps = "block_processing_stage_parents_post_state"
    pps_substages = [
        ("cache_lookup", f"{_pps}_cache_lookup_time"),
        ("floor_derive", f"{_pps}_floor_derive_time"),
        ("base_holds_floor", f"{_pps}_base_holds_floor_time"),
        ("base_lineage_walk", f"{_pps}_base_lineage_walk_time"),
        ("collect_ancestors", f"{_pps}_collect_ancestors_time"),
        ("ensure_mergeable (recompute)", f"{_pps}_ensure_mergeable_time"),
        ("prior_rejection_counts", f"{_pps}_prior_rejection_counts_time"),
        ("merge_call (dag merge)", f"{_pps}_merge_call_time"),
        ("post_merge", f"{_pps}_post_merge_time"),
    ]
    merge_call_children: List[str] = []
    probe_calls = metrics.get(f"{_pps}_settled_probe_wrapper_calls.count", 0)
    probe_ns = metrics.get(f"{_pps}_settled_probe_wrapper_time_ns.count", 0)
    if probe_calls > 0:
        merge_call_children.append(
            f"      settled_probe wrapper: {probe_ns / probe_calls / 1e6:.3f}ms avg "
            f"({int(probe_calls)} probes)"
        )
    for child_label, child_base in (
        ("settled_index", f"{_pps}_settled_index"),
        ("settled_floor_index", f"{_pps}_settled_floor_index"),
    ):
        build_count = metrics.get(child_base + "_build_time.count", 0)
        if build_count > 0:
            build_avg = metrics.get(child_base + "_build_time", 0)
            blocks_avg = metrics.get(child_base + "_blocks", 0)
            merge_call_children.append(
                f"      {child_label} build: {build_avg * 1000:.2f}ms "
                f"({int(build_count)} builds, {blocks_avg:.0f} blocks avg)"
            )
    pps_has_data = merge_call_children or any(
        metrics.get(k + ".count", 0) > 0 for _, k in pps_substages
    )
    if pps_has_data:
        lines.append("  parents_post_state sub-stages (avg per block):")
        for label, key in pps_substages:
            avg = metrics.get(key, 0)
            count = metrics.get(key + ".count", 0)
            if count > 0:
                lines.append(f"    {label}: {avg * 1000:.2f}ms ({int(count)} blocks)")
            if key == f"{_pps}_merge_call_time":
                lines.extend(merge_call_children)
    # Merge scope size histogram — a count, not a time.
    scope_count = metrics.get("compute_parents_post_state_merge_scope_size.count", 0)
    if scope_count > 0:
        scope_avg = metrics.get("compute_parents_post_state_merge_scope_size", 0)
        lines.append(f"  merge scope size: {scope_avg:.1f} blocks avg ({int(scope_count)} merges)")
    # DAG merge breakdown
    dag_metrics = [
        ("dag_merge_total", "dag_merge_total_time"),
        ("  actual_blocks (scope scan)", "dag_merge_actual_blocks_time"),
        ("  index_build (DeployChainIndex)", "dag_merge_index_build_time"),
        ("  dedup (freshest-source)", "dag_merge_dedup_time"),
        ("dag_merge_index (LMDB)", "dag_merge_index_time"),
        ("dag_merge_conflict", "dag_merge_conflict_time"),
        ("  branches (depends O(D\u00b2))", "dag_merge_branches_time"),
        ("  conflicts_map (O(B\u00b2))", "dag_merge_conflicts_map_time"),
        ("  rejection_options", "dag_merge_rejection_options_time"),
        ("  channel_reads (storage)", "dag_merge_channel_reads_time"),
        ("  combine_changes", "dag_merge_combine_changes_time"),
        ("  compute_trie_actions", "dag_merge_compute_trie_actions_time"),
        ("  apply_trie_actions", "dag_merge_apply_trie_actions_time"),
    ]
    dag_has_data = any(metrics.get(k + ".count", 0) > 0 for _, k in dag_metrics)
    if dag_has_data:
        lines.append("  DAG merge breakdown (avg per merge):")
        for label, key in dag_metrics:
            avg = metrics.get(key, 0)
            count = metrics.get(key + ".count", 0)
            if count > 0:
                lines.append(f"    {label}: {avg * 1000:.0f}ms ({int(count)} merges)")
    # Replay phases
    replay_phases = [
        ("reset", "block_replay_phase_reset_time"),
        ("user_deploys", "block_replay_phase_user_deploys_time"),
        ("system_deploys", "block_replay_phase_system_deploys_time"),
        ("checkpoint", "block_replay_phase_create_checkpoint_time"),
    ]
    lines.append("  Replay phases (avg per block):")
    for label, key in replay_phases:
        avg = metrics.get(key, 0)
        count = metrics.get(key + ".count", 0)
        if count > 0:
            lines.append(f"    {label}: {avg * 1000:.0f}ms ({int(count)} blocks)")
    # Per-deploy replay breakdown
    deploy_breakdown = [
        ("rig", "block_replay_deploy_rig_time"),
        ("precharge", "block_replay_deploy_precharge_time"),
        ("evaluate (Rholang)", "block_replay_deploy_evaluate_time"),
        ("refund", "block_replay_deploy_refund_time"),
        ("discard_event_log", "block_replay_deploy_discard_event_log_time"),
        ("check_replay_data", "block_replay_deploy_check_replay_data_time"),
    ]
    deploy_has_data = any(metrics.get(k + ".count", 0) > 0 for _, k in deploy_breakdown)
    if deploy_has_data:
        lines.append("  Per-deploy replay breakdown (avg per deploy):")
        for label, key in deploy_breakdown:
            avg = metrics.get(key, 0)
            count = metrics.get(key + ".count", 0)
            if count > 0:
                lines.append(f"    {label}: {avg * 1000:.0f}ms ({int(count)} deploys)")
    # System-deploy evaluation breakdown — what runs inside every precharge
    # / refund / close-block call. The eval phase = source-parse + reduce
    # + result-consume; check / rig / checkpoint-mergeable are bookkeeping.
    sysdeploy = [
        ("eval (total)", "block_replay_sysdeploy_eval_time"),
        ("  evaluate-source (parse + reduce)", "block_replay_sysdeploy_eval_evaluate_source_time"),
        ("  consume-result", "block_replay_sysdeploy_eval_consume_result_time"),
        ("rig", "block_replay_sysdeploy_rig_time"),
        ("check", "block_replay_sysdeploy_check_time"),
        ("checkpoint-mergeable", "block_replay_sysdeploy_checkpoint_mergeable_time"),
    ]
    sysdeploy_has_data = any(metrics.get(k + ".count", 0) > 0 for _, k in sysdeploy)
    if sysdeploy_has_data:
        lines.append("  System-deploy evaluation breakdown (avg per call):")
        for label, key in sysdeploy:
            avg = metrics.get(key, 0)
            count = metrics.get(key + ".count", 0)
            if count > 0:
                lines.append(f"    {label}: {avg * 1000:.2f}ms ({int(count)} calls)")
    # inj_attempt phases — the four steps inside every Rholang `evaluate`
    # call (set initial cost / charge parsing cost / build normalized term
    # = parse / reduce term = run AST through RSpace).
    inj_phases = [
        ("set_initial_cost", "inj_attempt_set_initial_cost_time"),
        ("charge_parsing_cost", "inj_attempt_charge_parsing_cost_time"),
        ("build_normalized_term (parse)", "inj_attempt_build_normalized_term_time"),
        ("reduce_term (run AST)", "inj_attempt_reduce_term_time"),
    ]
    inj_has_data = any(metrics.get(k + ".count", 0) > 0 for _, k in inj_phases)
    if inj_has_data:
        lines.append("  Rholang inj_attempt phases (avg per evaluate call):")
        for label, key in inj_phases:
            avg = metrics.get(key, 0)
            count = metrics.get(key + ".count", 0)
            if count > 0:
                lines.append(f"    {label}: {avg * 1000:.2f}ms ({int(count)} calls)")
    # Block creator (proposer side) breakdown
    creator_metrics = [
        ("prepare_user_deploys", "block_creator_prepare_user_deploys_time"),
        ("compute_parents_post_state", "block_creator_compute_parents_post_state_time"),
        ("compute_deploys_checkpoint", "block_creator_compute_deploys_checkpoint_time"),
        ("package_block", "block_creator_package_block_time"),
        ("TOTAL", "block_creator_total_time"),
    ]
    creator_has_data = any(metrics.get(k + ".count", 0) > 0 for _, k in creator_metrics)
    if creator_has_data:
        lines.append("  Block creator (proposer) phases (avg per block created):")
        for label, key in creator_metrics:
            avg = metrics.get(key, 0)
            count = metrics.get(key + ".count", 0)
            if count > 0:
                lines.append(f"    {label}: {avg * 1000:.0f}ms ({int(count)} blocks)")
    # Finalization pipeline
    fin_metrics = [
        ("finalizer.run (top-level)", "finalizer_run_time"),
        ("clique_oracle.compute_max_clique_weight", "clique_oracle_compute_time"),
    ]
    fin_has_data = any(metrics.get(k + ".count", 0) > 0 for _, k in fin_metrics)
    if fin_has_data:
        lines.append("  Finalization pipeline (avg per call):")
        for label, key in fin_metrics:
            avg = metrics.get(key, 0)
            count = metrics.get(key + ".count", 0)
            if count > 0:
                lines.append(f"    {label}: {avg * 1000:.1f}ms ({int(count)} calls)")
    # compute_rejected_buffer_admits (called inside compute_parents_post_state)
    admits_count = metrics.get("compute_rejected_buffer_admits_time.count", 0)
    if admits_count > 0:
        admits_avg = metrics.get("compute_rejected_buffer_admits_time", 0)
        lines.append(
            f"  compute_rejected_buffer_admits: {admits_avg * 1000:.2f}ms avg, "
            f"{int(admits_count)} calls"
        )
    # compute_parents_post_state merge-scope backstop (deterministic refusal)
    backstop_errors = metrics.get("compute_parents_post_state_merge_scope_backstop_error.count", 0)
    if backstop_errors > 0:
        lines.append(f"  merge_scope_backstop refused {int(backstop_errors)} merges")
    # DAG insert
    dag_insert_count = metrics.get("dag_insert_time.count", 0)
    if dag_insert_count > 0:
        dag_insert_avg = metrics.get("dag_insert_time", 0)
        lines.append(
            f"  dag.insert: {dag_insert_avg * 1000:.2f}ms avg ({int(dag_insert_count)} inserts)"
        )
    # is_mergeable_channel call count (per channel produce/consume during deploy execution)
    is_merge_calls = metrics.get("is_mergeable_channel_calls.count", 0)
    if is_merge_calls > 0:
        lines.append(f"  is_mergeable_channel calls: {int(is_merge_calls)}")
    # Runtime spawn timing
    spawn_metrics = [
        ("spawn_runtime", "runtime_spawn_time"),
        ("spawn_replay_runtime", "runtime_spawn_replay_time"),
    ]
    spawn_has_data = any(metrics.get(k + ".count", 0) > 0 for _, k in spawn_metrics)
    if spawn_has_data:
        lines.append("  Runtime spawn timing (avg per call):")
        for label, key in spawn_metrics:
            avg = metrics.get(key, 0)
            count = metrics.get(key + ".count", 0)
            if count > 0:
                lines.append(f"    {label}: {avg * 1000:.0f}ms ({int(count)} calls)")
    # RSpace operation timing
    rspace_metrics = [
        ("consume (create)", "comm_consume_time_seconds"),
        ("produce (create)", "comm_produce_time_seconds"),
        ("install", "install_time_seconds"),
        ("consume (replay)", "replay_consume_time_seconds"),
        ("produce (replay)", "replay_produce_time_seconds"),
    ]
    rspace_has_data = any(metrics.get(k + ".count", 0) > 0 for _, k in rspace_metrics)
    if rspace_has_data:
        lines.append("  RSpace operations (avg per call):")
        for label, key in rspace_metrics:
            avg = metrics.get(key, 0)
            count = metrics.get(key + ".count", 0)
            if count > 0:
                lines.append(f"    {label}: {avg * 1000:.1f}ms ({int(count)} calls)")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Deploy lifecycle tracking
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class DeployRecord:
    """A single deploy submission record."""

    deploy_id: str
    submit_time: float
    validator_name: str
    phase: str
    index: int
    kind: str = "light"
    # The sending vault, and how often a deploy queue refused the deploy
    # before it was accepted.
    sender: str = ""
    refusals: int = 0
    # When the client first tried to submit a deploy a queue refused;
    # submit_time is then the attempt that was accepted.
    first_attempt: Optional[float] = None

    def __post_init__(self):
        if self.refusals > 0 and self.first_attempt is None:
            raise ValueError("a refused deploy records when it was first attempted")

    @property
    def first_attempt_time(self) -> float:
        """When the client first tried to submit this deploy."""
        if self.refusals == 0:
            return self.submit_time
        assert self.first_attempt is not None
        return self.first_attempt


@dataclasses.dataclass
class DeployResult:
    """A deploy with its measured inclusion and finalization times.

    ``finalization_time`` is when the LAST tracked node reported the deploy
    Finalized; ``first_finalization_time`` is when the first one did.
    """

    record: DeployRecord
    inclusion_time: Optional[float] = None
    block_number: Optional[int] = None
    finalization_time: Optional[float] = None
    first_finalization_time: Optional[float] = None


@dataclasses.dataclass
class NodeOutcome:
    """One node's view of a deploy its phase left unsettled.

    Settled once the node reports Finalized or a terminal state. Until then
    ``last_state`` holds the latest answer, so a deploy a node never settles
    shows what that node kept reporting.
    """

    finalized_at: Optional[float] = None
    terminal: Optional[str] = None
    last_state: Optional[str] = None
    last_seen: Optional[float] = None
    last_block: Optional[str] = None

    @property
    def settled(self) -> bool:
        return self.finalized_at is not None or self.terminal is not None


@dataclasses.dataclass
class UnfinalizedDeploy:
    """Diagnostics for one deploy that did not finalize in its phase.

    ``block_number`` is None when no sweep observed a containing block,
    and 0 when one was observed but its number lookup failed.
    ``outcome`` is the terminal state name (FAILED/EXPIRED) or
    ``"timed out"`` when the deploy was still pending at the deadline.
    """

    deploy_id: str
    submit_time: float
    block_number: Optional[int]
    included_at: Optional[float]
    outcome: str

    @property
    def category(self) -> str:
        # Terminal wins over inclusion: a FAILED deploy can still have
        # a containing block, and the node has already declared it dead.
        if self.outcome != "timed out":
            return "terminal"
        if self.block_number is not None:
            return "included_not_finalized"
        return "not_included"


UNFINALIZED_CATEGORIES = ("not_included", "included_not_finalized", "terminal")


def summarize_unfinalized(entries: List[UnfinalizedDeploy]) -> Dict[str, int]:
    """Count unfinalized deploys per category (every category present)."""
    counts = {c: 0 for c in UNFINALIZED_CATEGORIES}
    for entry in entries:
        counts[entry.category] += 1
    return counts


def log_unfinalized(phase_name: str, entries: List[UnfinalizedDeploy]) -> None:
    """Log each unfinalized deploy of a phase and a per-category summary.

    Silent when the phase finalized everything. The soak's parsers read the
    ``Unfinalized (<phase>):`` and ``Unfinalized summary (<phase>):`` lines.
    """
    if not entries:
        return
    for e in entries:
        if e.block_number is None:
            inclusion = "not included"
        else:
            block = "block unresolved" if e.block_number == 0 else "block #%d" % e.block_number
            offset = "" if e.included_at is None else " at +%.1fs" % (e.included_at - e.submit_time)
            inclusion = "included (%s)%s" % (block, offset)
        logging.info(
            "  Unfinalized (%s): deploy=%s submitted=%s %s, outcome=%s",
            phase_name,
            e.deploy_id,
            time.strftime("%H:%M:%S", time.localtime(e.submit_time)),
            inclusion,
            e.outcome,
        )
    counts = summarize_unfinalized(entries)
    logging.info(
        "  Unfinalized summary (%s): not_included=%d included_not_finalized=%d terminal=%d",
        phase_name,
        counts["not_included"],
        counts["included_not_finalized"],
        counts["terminal"],
    )


class LifecycleTracker:
    """Tracks deploy inclusion and finalization with one batch-poll thread
    per tracked node.

    Each node's thread sweeps the deploys that node has not yet reported
    through its own ``deploy_finalization_status`` — the node's
    authoritative canonical-state answer. Inclusion is observed when any
    node first reports a containing block. A deploy is finalized only when
    EVERY tracked node reports ``DEPLOY_STATE_FINALIZED``; a node stops
    polling a deploy once it has reported it. A terminal FAILED/EXPIRED from
    any node settles the deploy as unfinalized.

    This replaces two unreliable mechanisms that produced the 640 bogus
    "unfinalized" results in soak preflight 31919610258:

    - a 6-worker pool running one ``find_deploy`` poll loop PER DEPLOY
      (each occupying a worker for up to ``inclusion_timeout``) — at
      sustained-phase volume (1200 deploys) the pool starved and most
      deploys were never polled at all, and
    - finalization inferred from ``included_block_number <= LFB_number``,
      which is orphan-unsafe: the recorded inclusion block can lose fork
      choice and the deploy re-home to a later block (the same
      ``find_deploy`` race fixed in PR #118's bonding anchor).

    A batch sweep visits EVERY pending deploy each cycle regardless of
    backlog, and the status API already accounts for merge rejection and
    re-homing, so no block-number inference is involved.

    ``nodes`` is the set finalization is confirmed on — pass every node of
    the shard, not only the ones deploys are submitted to.

    With ``late_tracking``, ``clear()`` keeps every deploy its phase left
    unsettled and each node goes on polling it every ``late_poll_interval``
    seconds until that node reports Finalized or a terminal state. The phase
    results are unaffected; ``late_rows()`` gives each node's eventual outcome.

    Usage::

        tracker = LifecycleTracker({"v1": node1, "v2": node2})
        tracker.start_lfb_monitor()
        tracker.track_deploy(record)
        tracker.wait_for_finalization(timeout=120)
        results = tracker.get_results()
        tracker.shutdown()
    """

    def __init__(
        self,
        nodes: dict,
        inclusion_timeout: int = 90,
        late_tracking: bool = False,
        late_poll_interval: float = 5.0,
    ):
        self._nodes = nodes
        self._late_tracking = late_tracking
        self._late_poll_interval = late_poll_interval
        self._late: Dict[str, DeployRecord] = {}
        self._late_included: Dict[str, Optional[float]] = {}
        self._late_outcomes: Dict[str, Dict[str, NodeOutcome]] = {}
        self._late_next_poll: Dict[str, float] = {}
        # Kept for API compatibility; the sweep is continuous and the
        # overall bound is wait_for_finalization's timeout.
        self._inclusion_timeout = inclusion_timeout
        self._lock = threading.Lock()
        self._records: Dict[str, DeployRecord] = {}
        self._inclusion: Dict[str, Tuple[int, float]] = {}
        # deploy -> {node name -> time that node first reported Finalized}.
        self._node_finalization: Dict[str, Dict[str, float]] = {}
        # Set once every tracked node has reported: the latest report time.
        self._finalization: Dict[str, float] = {}
        # Terminal FAILED/EXPIRED deploys: excluded from further sweeps but
        # deliberately left un-finalized so they count against the load
        # test's unfinalized assertion instead of hiding.
        self._terminal: Dict[str, str] = {}
        # Block-hash → block-number cache for inclusion enrichment. Many
        # deploys share a containing block, so this collapses the
        # get_block volume from per-deploy to per-unique-block.
        # Deliberately clear()-exempt within a sweep (a hash→number
        # mapping is immutable truth, so a stale write cannot corrupt
        # the next phase); clear() empties it between phases, which
        # bounds its growth to one entry per unique block per phase.
        self._block_numbers: Dict[str, int] = {}
        self._max_block = 0
        self._cycle_seconds: Dict[str, List[float]] = {name: [] for name in nodes}
        # deploy -> highest merge-rejection count any node's status reported.
        self._rejections: Dict[str, int] = {}
        self._finalized_listeners: Dict[str, Callable[[DeployRecord, str], None]] = {}
        self._settled_listener: Optional[Callable[[dict], None]] = None
        # Deploys whose settlement has been reported to the settled listener.
        self._settled_reported: set = set()
        self._sweep_threads: List[threading.Thread] = []
        self._stop_event = threading.Event()

    def on_finalized(self, name: str, listener: Callable[[DeployRecord, str], None]) -> None:
        """Call ``listener(record, block_hash)`` when node ``name`` first reports
        a deploy Finalized. It runs on that node's sweep thread."""
        self._finalized_listeners[name] = listener

    def on_settled(self, listener: Callable[[dict], None]) -> None:
        """Call ``listener(row)`` once per deploy when it settles: finalized on
        every tracked node, or terminal. ``row`` is the deploy's
        ``deploy_rows`` entry plus ``settled_at`` and ``outcome``. It runs on
        the sweep thread that observed the settlement."""
        self._settled_listener = listener

    def start_lfb_monitor(self):
        """Start one background status-sweep thread per tracked node."""
        self._stop_event.clear()
        self._sweep_threads = [
            threading.Thread(target=self._sweep_loop, args=(name, node), daemon=True)
            for name, node in self._nodes.items()
        ]
        for thread in self._sweep_threads:
            thread.start()

    def stop_lfb_monitor(self):
        """Stop the background status-sweep threads."""
        self._stop_event.set()
        for thread in self._sweep_threads:
            thread.join(timeout=10)

    # Bounded concurrency for the per-cycle status probes. Small enough
    # to be gentle on a loaded node, large enough that one slow RPC
    # (e.g. a call riding out its whole gRPC deadline) delays a cycle by
    # deadline/8 rather than blocking every deploy queued behind it.
    _SWEEP_WORKERS = 8
    # Consecutive all-fail cycles before warning: distinguishes a dead
    # channel / crashed node from ordinary not-yet-included polling.
    _SWEEP_FAIL_STREAK_WARN = 5

    def _sweep_loop(self, name, node):
        from concurrent.futures import ThreadPoolExecutor

        from f1r3fly.pb.DeployServiceCommon_pb2 import (
            DEPLOY_STATE_EXPIRED,
            DEPLOY_STATE_FAILED,
            DEPLOY_STATE_FINALIZED,
        )

        # Human-readable names for terminal diagnostics (get_results /
        # logs) instead of opaque stringified enum ints.
        terminal_states = {DEPLOY_STATE_FAILED: "FAILED", DEPLOY_STATE_EXPIRED: "EXPIRED"}
        client = node._external_client()
        fail_streak = 0
        pool = ThreadPoolExecutor(max_workers=self._SWEEP_WORKERS)
        try:
            while not self._stop_event.is_set():
                cycle_start = time.time()
                pending, errors = self._sweep_cycle(
                    pool, name, node, client, DEPLOY_STATE_FINALIZED, terminal_states
                )

                if pending and errors == pending:
                    fail_streak += 1
                    if fail_streak == self._SWEEP_FAIL_STREAK_WARN:
                        logger.warning(
                            "LifecycleTracker: every status probe to %s has failed for %d "
                            "consecutive cycles (%d pending) — node unreachable or "
                            "channel dead; dropping the cached client to force a "
                            "fresh channel",
                            name,
                            fail_streak,
                            pending,
                        )
                    if fail_streak >= self._SWEEP_FAIL_STREAK_WARN:
                        # Real recovery attempt: gRPC channels self-heal
                        # from transient failures, but a permanently dead
                        # channel object never will. Build a DEDICATED
                        # replacement client for this sweep only — the
                        # node's cached client is shared with concurrent
                        # deploy-submitter threads, and nulling it from
                        # here could race a submitter mid-_external_client
                        # (leaked duplicate channels / half-built client).
                        client = self._fresh_client(node) or client
                else:
                    fail_streak = 0

                # Don't compound a long sweep with the full inter-cycle
                # pause — target ~1s between cycle STARTS.
                elapsed = time.time() - cycle_start
                with self._lock:
                    self._cycle_seconds[name].append(elapsed)
                self._stop_event.wait(timeout=max(0.0, 1.0 - elapsed))
        finally:
            # Don't block thread exit on probes still riding out their
            # gRPC deadlines — stop_lfb_monitor joins with a 10s budget.
            pool.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _fresh_client(node):
        """A NEW gRPC client to the node's external port, or None.

        Mirrors ``Node._external_client``'s construction without touching
        its shared cache (cross-thread safety — see the fail-streak site).
        Returns None when construction fails (node down), leaving the
        sweep on its current client to keep retrying.
        """
        try:
            from f1r3fly.client import F1r3flyClient

            from .node import _GRPC_OPTIONS

            return F1r3flyClient(
                node.grpc_host, node.external_grpc_port, grpc_options=_GRPC_OPTIONS
            )
        except Exception as exc:
            logger.debug("fresh sweep client construction failed: %s", exc)
            return None

    def _sweep_cycle(self, pool, name, node, client, finalized_state, terminal_states):
        """One sweep pass over every deploy still pending on node ``name``.

        Two phases, strictly ordered: phase 1 folds EVERY probe result's
        finalized/terminal state into the bookkeeping; phase 2 runs
        block-number enrichment. A slow (not just failing) ``get_block``
        therefore cannot delay any deploy's finalization write in the
        same sweep — the verdict ``wait_for_finalization`` reads is fully
        recorded before the first enrichment RPC is issued.

        Returns ``(pending_count, probe_error_count)``. Factored out of
        the loop so lifecycle unit tests can drive a cycle synchronously
        (no thread, no inter-cycle wait).
        """
        lfb = self._node_lfb(node)
        now = time.time()
        with self._lock:
            pending = [
                did
                for did, record in self._records.items()
                if name not in self._node_finalization.get(did, {})
                and did not in self._terminal
                and self._may_report(name, record, lfb)
            ]
            if self._late_outcomes and now >= self._late_next_poll.get(name, 0.0):
                self._late_next_poll[name] = now + self._late_poll_interval
                pending.extend(
                    did
                    for did, outcomes in self._late_outcomes.items()
                    if not outcomes[name].settled
                )

        def _probe(deploy_id):
            try:
                return deploy_id, client.deploy_finalization_status(deploy_id), None
            except Exception as exc:
                return deploy_id, None, exc

        settled: List[tuple] = []
        try:
            return self._probe_and_enrich(
                pool, node, pending, _probe, name, finalized_state, terminal_states, settled
            )
        finally:
            self._report_settled(settled)

    def _probe_and_enrich(
        self, pool, node, pending, _probe, name, finalized_state, terminal_states, settled
    ):
        """The body of one sweep cycle; settlements it observes are appended
        to ``settled``."""
        errors = 0
        succeeded = []
        for deploy_id, status, exc in pool.map(_probe, pending):
            if self._stop_event.is_set():
                return len(pending), errors
            if exc is not None:
                errors += 1
                logger.debug("status probe failed for %s: %s", deploy_id[:16], exc)
                continue
            outcome = self._apply_state(name, deploy_id, status, finalized_state, terminal_states)
            if outcome is not None:
                settled.append(outcome)
            with self._lock:
                late = deploy_id in self._late_outcomes
            if not late:
                succeeded.append((deploy_id, status))

        # Pre-resolve block numbers for every UNIQUE uncached containing
        # block through the worker pool: a first cycle over a large
        # backlog can span hundreds of distinct blocks, and resolving
        # them serially would stall the cycle for the sum of the lookup
        # latencies. After this, _enrich_inclusion is cache-hits only.
        with self._lock:
            unresolved = list(
                {status.latestBlockHash.hex() for _, status in succeeded if status.latestBlockHash}
                - {h for h, n in self._block_numbers.items() if n}
            )

        def _resolve(block_hash):
            try:
                return block_hash, node.get_block(block_hash).blockInfo.blockNumber
            except Exception as exc:
                logger.debug("block-number lookup failed for %s: %s", block_hash[:16], exc)
                return block_hash, 0

        # Every hash counts as attempted this cycle, FAILURES INCLUDED:
        # per-deploy enrichment must not re-issue the RPC for a hash the
        # pool already tried and lost — one unavailable block shared by
        # hundreds of deploys would otherwise serialize hundreds of
        # deadline-length lookups (round-4 review). Failed hashes stay
        # uncached, so the pooled path retries them next cycle.
        attempted = set(unresolved)
        for block_hash, number in pool.map(_resolve, unresolved):
            if self._stop_event.is_set():
                return len(pending), errors
            if number:
                with self._lock:
                    self._block_numbers[block_hash] = number

        for deploy_id, status in succeeded:
            if self._stop_event.is_set():
                break
            self._enrich_inclusion(node, deploy_id, status, attempted)
        return len(pending), errors

    @staticmethod
    def _node_lfb(node) -> Optional[int]:
        """The node's last finalized block number from its status endpoint, or
        None when the read fails (the cycle then probes without the LFB gate)."""
        try:
            return int(node.api_get("/status", timeout=10)["lastFinalizedBlockNumber"])
        except Exception as exc:
            logger.debug("LFB read failed for %s: %s", node.name, exc)
            return None

    def _may_report(self, name: str, record: DeployRecord, lfb: Optional[int]) -> bool:
        """Whether node ``name`` can answer anything new for ``record`` (lock held).

        The submitting node is always asked, since it reports inclusion first.
        Any other node can only report Finalized once its LFB has reached the
        deploy's inclusion block, so asking earlier spends an RPC per deploy
        per node per cycle for an answer that cannot change. A re-homed deploy
        only moves to a later block, so the gate never hides a finalization.
        """
        if record.validator_name == name:
            return True
        inclusion = self._inclusion.get(record.deploy_id)
        if inclusion is None:
            return False
        if lfb is None or inclusion[0] == 0:
            return True
        return inclusion[0] <= lfb

    def rejection_counts(self) -> Dict[str, int]:
        """Per tracked deploy that a merge rejected at least once: the highest
        rejection count reported for it. Deploys never rejected are absent."""
        with self._lock:
            return dict(self._rejections)

    def cycle_stats(self) -> Dict[str, Tuple[int, float, float]]:
        """Per node: (cycles, mean seconds, max seconds) since the last call.

        A sweep cycle that runs long stretches the time between a node
        finalizing a deploy and the tracker seeing it, so these bound the
        timing error of the latencies measured over the same window.
        """
        with self._lock:
            stats = {
                name: (len(c), sum(c) / len(c), max(c)) if c else (0, 0.0, 0.0)
                for name, c in self._cycle_seconds.items()
            }
            for samples in self._cycle_seconds.values():
                samples.clear()
        return stats

    def _apply_state(self, name, deploy_id, status, finalized_state, terminal_states):
        """Fold one node's status response STATE into the bookkeeping maps.

        Pure dictionary writes — no RPCs, nothing here can be slow.
        Every write is gated on ``deploy_id in self._records`` under the
        lock: ``clear()`` runs between load phases while the sweep
        threads are alive, and a stale write after the clear would corrupt
        the next phase's counts. Returns ``(deploy_id, at, outcome)`` when
        this answer settles the deploy for the settled listener.
        """
        now = time.time()
        with self._lock:
            if deploy_id in self._records and status.rejectionCount:
                self._rejections[deploy_id] = max(
                    self._rejections.get(deploy_id, 0), status.rejectionCount
                )
            outcome = self._late_outcomes.get(deploy_id, {}).get(name)
            if outcome is not None:
                self._apply_late_state(outcome, status, now, finalized_state, terminal_states)
                return
        settled = None
        if status.state == finalized_state:
            first_report = None
            with self._lock:
                record = self._records.get(deploy_id)
                if record is not None:
                    reported = self._node_finalization.setdefault(deploy_id, {})
                    if name not in reported:
                        reported[name] = now
                        first_report = record
                    if len(reported) == len(self._nodes):
                        self._finalization[deploy_id] = max(reported.values())
                        settled = self._settle(deploy_id, now, "finalized")
            listener = self._finalized_listeners.get(name)
            if first_report is not None and listener is not None:
                listener(first_report, status.latestBlockHash.hex())
        elif status.state in terminal_states:
            with self._lock:
                if deploy_id in self._records:
                    self._terminal[deploy_id] = terminal_states[status.state]
                    settled = self._settle(deploy_id, now, terminal_states[status.state])
        return settled

    def _settle(self, deploy_id: str, now: float, outcome: str) -> Optional[tuple]:
        """``(deploy_id, now, outcome)`` the first time ``deploy_id`` settles
        while a settled listener is set, else None (lock held)."""
        if self._settled_listener is None or deploy_id in self._settled_reported:
            return None
        self._settled_reported.add(deploy_id)
        return deploy_id, now, outcome

    def _report_settled(self, settled: List[tuple]) -> None:
        """Hand each settlement of a sweep to the settled listener, after the
        sweep's enrichment so its row carries the inclusion block."""
        if not settled or self._settled_listener is None:
            return
        with self._lock:
            rows = [
                {**self._row(deploy_id), "settled_at": at, "outcome": outcome}
                for deploy_id, at, outcome in settled
                if deploy_id in self._records
            ]
        for row in rows:
            self._settled_listener(row)

    def _row(self, deploy_id: str) -> dict:
        """One tracked deploy with each node's Finalized report time (lock held)."""
        record = self._records[deploy_id]
        return {
            "deploy_id": deploy_id,
            "phase": record.phase,
            "kind": record.kind,
            "validator": record.validator_name,
            "sender": record.sender,
            "refusals": record.refusals,
            "rejections": self._rejections.get(deploy_id, 0),
            "first_attempt": record.first_attempt_time,
            "submit": record.submit_time,
            "included": self._inclusion[deploy_id][1] if deploy_id in self._inclusion else None,
            "block_number": self._inclusion[deploy_id][0] if deploy_id in self._inclusion else None,
            "node_finalized": dict(self._node_finalization.get(deploy_id, {})),
            "terminal": self._terminal.get(deploy_id),
        }

    @staticmethod
    def _apply_late_state(outcome, status, now, finalized_state, terminal_states):
        """Fold one node's answer for a late deploy into its outcome (lock held)."""
        from f1r3fly.pb.DeployServiceCommon_pb2 import DeployFinalizationStateProto

        outcome.last_state = DeployFinalizationStateProto.Name(status.state)
        outcome.last_seen = now
        if status.latestBlockHash:
            outcome.last_block = status.latestBlockHash.hex()
        if status.state == finalized_state:
            outcome.finalized_at = now
        elif status.state in terminal_states:
            outcome.terminal = terminal_states[status.state]

    def _enrich_inclusion(self, node, deploy_id, status, attempted=None):
        """Resolve inclusion telemetry (block number) for one deploy.

        Telemetry only — runs strictly AFTER every state write of the
        sweep, so a slow or broken ``get_block`` can never delay a
        finalization the verdict depends on. Same ``clear()`` gating as
        ``_apply_state``. ``attempted``: hashes the pooled pre-resolution
        already tried this cycle (failures included) — for those, a
        cache miss records 0 WITHOUT another RPC, so one unavailable
        block shared by many deploys costs one lookup per cycle, not one
        per deploy. Timestamps are sweep-granular: the inclusion time is
        when a sweep first observed a containing block (~cycle cadence
        after actual inclusion), which slightly skews latency
        percentiles derived from it.
        """
        now = time.time()
        attempted = attempted if attempted is not None else frozenset()
        if not status.latestBlockHash:
            return
        with self._lock:
            tracked = deploy_id in self._records
            existing = self._inclusion.get(deploy_id)
        # (Re-)resolve the block number when unknown — including a
        # previous cycle's failed lookup, stored as 0. The original
        # inclusion timestamp is preserved on re-resolution.
        if not tracked or (existing is not None and existing[0] != 0):
            return
        block_hash = status.latestBlockHash.hex()
        with self._lock:
            block_number = self._block_numbers.get(block_hash, 0)
        if block_number == 0 and block_hash not in attempted:
            try:
                block_number = node.get_block(block_hash).blockInfo.blockNumber
            except Exception as exc:
                logger.debug("block-number lookup failed for %s: %s", deploy_id[:16], exc)
        with self._lock:
            if block_number:
                self._block_numbers[block_hash] = block_number
            if deploy_id in self._records:
                included_at = existing[1] if existing else now
                self._inclusion[deploy_id] = (block_number, included_at)
                self._max_block = max(self._max_block, block_number)

    def track_deploy(self, record: DeployRecord):
        """Register a deploy; the sweep thread picks it up on its next pass."""
        with self._lock:
            self._records[record.deploy_id] = record

    def wait_for_finalization(self, timeout: float) -> bool:
        """Block until every tracked deploy is settled, or timeout.

        Settled means finalized OR terminal (FAILED/EXPIRED). Terminal
        deploys still surface as unfinalized in ``get_results`` — this
        just avoids burning the full timeout waiting on a deploy the
        node has already declared dead. Returns True when everything
        settled, False on timeout (a final check runs AT the deadline so
        a deploy settling in the last polling gap is not misreported).
        """
        deadline = time.time() + timeout
        while True:
            with self._lock:
                settled = all(
                    did in self._finalization or did in self._terminal for did in self._records
                )
            if settled:
                return True
            if time.time() >= deadline:
                return False
            time.sleep(1)

    def get_results(self) -> List[DeployResult]:
        """Return all tracked deploys with their measured times."""
        results = []
        with self._lock:
            for deploy_id, record in self._records.items():
                inc = self._inclusion.get(deploy_id)
                inclusion_time = (inc[1] - record.submit_time) if inc else None
                block_number = inc[0] if inc else None
                fin_time = self._finalization.get(deploy_id)
                finalization_time = (fin_time - record.submit_time) if fin_time else None
                reported = self._node_finalization.get(deploy_id)
                first_finalization_time = (
                    min(reported.values()) - record.submit_time if reported else None
                )
                results.append(
                    DeployResult(
                        record=record,
                        inclusion_time=inclusion_time,
                        block_number=block_number,
                        finalization_time=finalization_time,
                        first_finalization_time=first_finalization_time,
                    )
                )
        return results

    def deploy_rows(self) -> List[dict]:
        """Every tracked deploy with each node's Finalized report time (epoch s)."""
        with self._lock:
            return [self._row(deploy_id) for deploy_id in self._records]

    def progress_counts(self) -> dict:
        """Cumulative counts over every deploy tracked since the last
        ``clear()``: tracked, finalized on every node, terminal by state,
        still unsettled, rejected by a merge at least once, and the same per
        deploy kind."""
        with self._lock:
            by_kind: Dict[str, Dict[str, int]] = {}
            terminal: Dict[str, int] = {}
            for deploy_id, record in self._records.items():
                k = by_kind.setdefault(
                    record.kind, {"tracked": 0, "finalized": 0, "terminal": 0, "unsettled": 0}
                )
                k["tracked"] += 1
                if deploy_id in self._finalization:
                    k["finalized"] += 1
                elif deploy_id in self._terminal:
                    k["terminal"] += 1
                    state = self._terminal[deploy_id]
                    terminal[state] = terminal.get(state, 0) + 1
                else:
                    k["unsettled"] += 1
            return {
                "tracked": len(self._records),
                "finalized": sum(k["finalized"] for k in by_kind.values()),
                "terminal": terminal,
                "unsettled": sum(k["unsettled"] for k in by_kind.values()),
                "rejected_once": len(self._rejections),
                "by_kind": by_kind,
            }

    def wait_for_late_outcomes(self, timeout: float) -> bool:
        """Block until every late deploy is settled on every node, or timeout.

        Returns True when all settled, False when the timeout ran out first.
        """
        deadline = time.time() + timeout
        while True:
            with self._lock:
                settled = all(
                    outcome.settled
                    for outcomes in self._late_outcomes.values()
                    for outcome in outcomes.values()
                )
            if settled or time.time() >= deadline:
                return settled
            time.sleep(1)

    def late_rows(self) -> List[dict]:
        """Every late deploy with each node's eventual outcome."""
        with self._lock:
            return [
                {
                    "deploy_id": deploy_id,
                    "phase": record.phase,
                    "kind": record.kind,
                    "validator": record.validator_name,
                    "submit": record.submit_time,
                    "included": self._late_included[deploy_id],
                    "nodes": {
                        name: dataclasses.asdict(outcome)
                        for name, outcome in self._late_outcomes[deploy_id].items()
                    },
                }
                for deploy_id, record in self._late.items()
            ]

    def get_unfinalized(self) -> List[UnfinalizedDeploy]:
        """Return every tracked deploy not finalized on every node, oldest
        submit first.

        Separates the cases ``get_results`` folds together as
        unfinalized: never included, included but not finalized on every
        node by the deadline, and terminal (FAILED/EXPIRED).
        """
        entries = []
        with self._lock:
            for deploy_id, record in self._records.items():
                if deploy_id in self._finalization:
                    continue
                inc = self._inclusion.get(deploy_id)
                entries.append(
                    UnfinalizedDeploy(
                        deploy_id=deploy_id,
                        submit_time=record.submit_time,
                        block_number=inc[0] if inc else None,
                        included_at=inc[1] if inc else None,
                        outcome=self._terminal.get(deploy_id, "timed out"),
                    )
                )
        entries.sort(key=lambda e: e.submit_time)
        return entries

    def clear(self):
        """Clear all tracked records for a new phase.

        With late tracking, deploys not finalized on every node move to the
        late set first, keeping the Finalized reports already received.
        """
        with self._lock:
            if self._late_tracking:
                for deploy_id, record in self._records.items():
                    if deploy_id in self._finalization:
                        continue
                    reported = self._node_finalization.get(deploy_id, {})
                    inclusion = self._inclusion.get(deploy_id)
                    self._late[deploy_id] = record
                    self._late_included[deploy_id] = inclusion[1] if inclusion else None
                    self._late_outcomes[deploy_id] = {
                        name: NodeOutcome(finalized_at=reported.get(name)) for name in self._nodes
                    }
            self._records.clear()
            self._rejections.clear()
            self._inclusion.clear()
            self._node_finalization.clear()
            self._finalization.clear()
            self._terminal.clear()
            self._settled_reported.clear()
            self._block_numbers.clear()
            self._max_block = 0

    def shutdown(self):
        """Stop the background sweep thread."""
        self.stop_lfb_monitor()

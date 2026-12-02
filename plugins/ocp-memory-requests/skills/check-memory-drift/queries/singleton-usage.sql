-- Per-deployment at-rest (pre-suite) memory usage for control-plane singletons.
-- Params: @release (STRING, e.g. "5.1"), @window_days (INT64).
-- Raw observations only — the ×1.10 recommendation, drift, threshold and
-- candidate selection are applied by scripts/select-candidates.py.
WITH release_runs AS (
  SELECT DISTINCT
    j.prowjob_build_id AS JobRunName,
    j.prowjob_start AS prowjob_start,
    COALESCE(jv_upgrade.variant_value IN ('micro','minor','major','multi'), FALSE) AS is_upgrade
  FROM `openshift-gce-devel.ci_analysis_us.jobs` j
  JOIN `openshift-gce-devel.ci_analysis_us.job_variants` jv_release
    ON j.prowjob_job_name = jv_release.job_name
   AND jv_release.variant_name = 'Release'
   AND jv_release.variant_value = @release
  LEFT JOIN `openshift-gce-devel.ci_analysis_us.job_variants` jv_upgrade
    ON j.prowjob_job_name = jv_upgrade.job_name
   AND jv_upgrade.variant_name = 'Upgrade'
  WHERE j.prowjob_start >= DATETIME_SUB(CURRENT_DATETIME(), INTERVAL @window_days DAY)
    AND j.prowjob_state = 'success'
),
-- Collapse to one row per (run, namespace, deployment, snapshot). A single
-- autodl snapshot can carry several pod rows for the same deployment during a
-- rolling update (old + new pod briefly coexist); without this the snapshot
-- ranking and count below would double-count a single snapshot.
snapshot_rows AS (
  SELECT
    p.JobRunName,
    p.Namespace,
    p.Deployment,
    REGEXP_EXTRACT(p.Source, r'_(\d{8}-\d{6})-autodl') AS snap_ts,
    MAX(p.StartMemoryUsageMB) AS StartMemoryUsageMB,
    MAX(p.MemoryRequestMB) AS MemoryRequestMB
  FROM `openshift-ci-data-analysis.ci_data_autodl.control_plane_singleton_pods` p
  WHERE p.PartitionTime >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @window_days DAY)
    AND p.Namespace NOT LIKE 'openshift-e2e-%'
    AND p.Namespace NOT LIKE 'openshift-must-gather%'
    AND p.Namespace NOT LIKE 'e2e-%'
    -- Restrict to single-replica ("singleton") pods. openshift/origin#31914
    -- broadened this table from singletons to every control-plane pod on the
    -- masters (DaemonSets, multi-replica Deployments, static/guard/CatalogSource
    -- pods), adding the WorkloadKind/Replicas columns. Without this filter the
    -- aggregate silently widens to non-singletons. Old rows (loaded before
    -- Nov 2026) have WorkloadKind NULL and are singleton-only, so keep them.
    AND (p.WorkloadKind IS NULL
         OR (p.WorkloadKind = 'Deployment' AND p.Replicas = 1))
  GROUP BY p.JobRunName, p.Namespace, p.Deployment, snap_ts
),
snapshots AS (
  SELECT
    s.JobRunName, s.Namespace, s.Deployment,
    s.MemoryRequestMB, s.StartMemoryUsageMB, u.is_upgrade, u.prowjob_start,
    DENSE_RANK() OVER (
      PARTITION BY s.JobRunName, s.Namespace, s.Deployment
      ORDER BY s.snap_ts DESC
    ) AS snapshot_rank,
    -- One row per snapshot now, so this counts distinct snapshots per
    -- (run, namespace, deployment) — matching defective-upgrade-runs.sql.
    COUNT(*) OVER (
      PARTITION BY s.JobRunName, s.Namespace, s.Deployment
    ) AS snap_count
  FROM snapshot_rows s
  JOIN release_runs u USING (JobRunName)
),
post_upgrade AS (
  SELECT JobRunName, Namespace, Deployment,
         MemoryRequestMB, StartMemoryUsageMB, prowjob_start
  FROM snapshots
  WHERE snapshot_rank = 1
    AND NOT (is_upgrade AND snap_count < 2)
)
SELECT
  Namespace, Deployment,
  -- Only runs that actually produced a usage reading count toward the sample.
  COUNT(DISTINCT IF(StartMemoryUsageMB IS NOT NULL, JobRunName, NULL)) AS job_runs,
  ROUND(APPROX_QUANTILES(StartMemoryUsageMB, 100)[OFFSET(90)], 1) AS p90_start_mb,
  ROUND(APPROX_QUANTILES(StartMemoryUsageMB, 100)[OFFSET(50)], 1) AS p50_start_mb,
  -- The currently-configured request is whatever the most recent run carried,
  -- not a window median (which lags across a mid-window request change).
  ROUND(ARRAY_AGG(MemoryRequestMB IGNORE NULLS ORDER BY prowjob_start DESC
                  LIMIT 1)[SAFE_OFFSET(0)], 1) AS request_mb,
  ROUND(MIN(MemoryRequestMB), 1) AS request_mb_min,
  ROUND(MAX(MemoryRequestMB), 1) AS request_mb_max
FROM post_upgrade
GROUP BY Namespace, Deployment
ORDER BY Namespace, Deployment

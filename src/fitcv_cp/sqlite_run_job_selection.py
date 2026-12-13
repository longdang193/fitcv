"""SQL helpers for selecting the effective stage of each run job."""

from __future__ import annotations

from typing import Any


def stage_selection_cte_and_join_sql(
    stage: str | None, run_id: str
) -> tuple[str, str, tuple[Any, ...]]:
    """Return the stage-selection CTE, result join, and bound parameters."""
    if stage == "cv-generation":
        return (
            """WITH selected_stage_ids AS (
                 SELECT
                   j.run_job_id,
                   (
                     SELECT r2.stage_id
                     FROM run_job_stage_results r2
                     WHERE r2.run_job_id = j.run_job_id
                       AND r2.stage_id IN ('cv-generation', 'cv-analysis')
                       AND r2.status != 'pending'
                     ORDER BY CASE r2.stage_id WHEN 'cv-generation' THEN 0 ELSE 1 END
                     LIMIT 1
                   ) AS selected_stage_id
                 FROM run_jobs j
                 WHERE j.run_id = ?
               )""",
            """JOIN selected_stage_ids ss ON ss.run_job_id = j.run_job_id
               JOIN run_job_stage_results sr
                 ON sr.run_job_id = j.run_job_id
                AND sr.stage_id = ss.selected_stage_id""",
            (run_id,),
        )
    if stage not in {None, "all"}:
        return (
            "",
            """JOIN run_job_stage_results sr
                 ON sr.run_job_id = j.run_job_id
                AND sr.stage_id = ?
                AND sr.status != 'pending'""",
            (stage,),
        )
    return (
        """WITH selected_stage_ids AS (
             SELECT
               j.run_job_id,
               COALESCE(
                 CASE
                   WHEN trim(COALESCE(j.current_stage_id, '')) != '' THEN (
                     SELECT r1.stage_id
                     FROM run_job_stage_results r1
                     WHERE r1.run_job_id = j.run_job_id
                       AND r1.stage_id = trim(COALESCE(j.current_stage_id, ''))
                     LIMIT 1
                   )
                   ELSE NULL
                 END,
                 (
                   SELECT r2.stage_id
                   FROM run_job_stage_results r2
                   WHERE r2.run_job_id = j.run_job_id
                     AND r2.stage_id IN ('enrichment', 'screening', 'shortlisting', 'ranking', 'cv-generation')
                   ORDER BY CASE r2.stage_id
                     WHEN 'cv-generation' THEN 1
                     WHEN 'ranking' THEN 2
                     WHEN 'shortlisting' THEN 3
                     WHEN 'screening' THEN 4
                     WHEN 'enrichment' THEN 5
                     ELSE 99
                   END
                   LIMIT 1
                 )
               ) AS selected_stage_id
             FROM run_jobs j
             WHERE j.run_id = ?
           )""",
        """JOIN selected_stage_ids ss ON ss.run_job_id = j.run_job_id
           LEFT JOIN run_job_stage_results sr
             ON sr.run_job_id = j.run_job_id
            AND sr.stage_id = ss.selected_stage_id""",
        (run_id,),
    )

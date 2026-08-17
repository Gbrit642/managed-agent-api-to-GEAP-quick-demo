#!/usr/bin/env python3
"""Create the BigQuery dataset, table and views backing the A2A bridge session store.

    python3 -m a2a_bridge.setup_session_table            # create / update
    python3 -m a2a_bridge.setup_session_table --dry-run  # print the plan only

Idempotent: safe to re-run. It creates nothing that already exists and never
drops data — the table is an append-only event log (see session_store.py for why
`UPDATE` is not an option) and re-running only patches the schema forward with
new nullable columns.

⚠️ THIS SCRIPT WRITES TO GCP. It is guarded by `if __name__ == "__main__"` so an
accidental import cannot provision anything —
which is why `python3 -m unittest discover` is not recommended.

Region note (the owner's standing rule): a BigQuery dataset location is an
independent choice from the GEAP control plane's `global` and Cloud Run's
`us-central1`. `US` is chosen to match this repo's existing
`iot_telemetry_demo` dataset, so the two can be joined; BigQuery in the `US`
multi-region is served from us-central1 among others, so the bridge is not
paying a cross-continent hop. Do not "align" this to us-central1 without
checking what it breaks — a dataset's location is immutable after creation and
cross-location joins simply fail.
"""

import sys

from google.cloud import bigquery

from a2a_bridge.session_store import BQ_DATASET, BQ_PROJECT, BQ_TABLE

DATASET_FQN = f"{BQ_PROJECT}.{BQ_DATASET}"
TABLE_FQN = f"{DATASET_FQN}.{BQ_TABLE}"
LOCATION = "US"

F = bigquery.SchemaField

SCHEMA = [
    # -- when / which turn ----------------------------------------------------
    F("ts", "TIMESTAMP", mode="REQUIRED",
      description="Turn completion time. Partition key; also the ordering key that makes the newest row per session the current state."),
    F("trace_id", "STRING",
      description="Ties this row to the bridge's Cloud Logging lines for the same turn: jsonPayload.trace_id=\"...\"."),
    F("event_type", "STRING",
      description="turn_ok | turn_degraded | turn_empty | turn_failed."),

    # -- which agent (the owner's first ask) ----------------------------------
    F("agent_id", "STRING", mode="REQUIRED",
      description="Short GEAP agent id, e.g. 'sensor-jitter-qa'. Clustering key."),
    F("agent_display_name", "STRING",
      description="Human-facing name as shown in the Gemini Enterprise agent selector."),
    F("agent_resource_name", "STRING",
      description="Full resource name, projects/{number}/locations/global/agents/{id}. Note the NUMBER: the project-ID form 404s when Gemini Enterprise routes to it."),

    # -- session continuity: the actual F-10 payload --------------------------
    F("session_id", "STRING", mode="REQUIRED",
      description="A2A session key. Clustering key."),
    F("turn_index", "INT64",
      description="1-based turn number within the session."),
    F("interaction_id", "STRING",
      description="GEAP interaction id produced by this turn. Sent as previous_interaction_id on the next turn to continue the CONVERSATION."),
    F("previous_interaction_id", "STRING",
      description="What this turn sent as previous_interaction_id. NULL on turn 1 or after a fresh_session fallback."),
    F("environment_id", "STRING",
      description="Sandbox id this turn ran in. Sent as `environment` next turn to continue the FILESYSTEM. Independent of interaction_id (F-53)."),
    F("previous_environment_id", "STRING",
      description="What this turn sent as `environment`."),
    F("environment_reused", "BOOL",
      description="previous_environment_id == environment_id. FALSE on turn 2+ means /workspace was silently replaced (F-53)."),
    F("create_mode", "STRING",
      description="Which rung of the graded fallback succeeded: full | fresh_workspace | fresh_session. Anything but 'full' on turn 2+ is a degraded turn."),

    # -- workspace (the owner's second ask) -----------------------------------
    F("workspace_manifest", "JSON",
      description="What this turn did to /workspace, derived from the interaction STEP TRACE, not from the model's prose (§15.6). Keys: source, steps_seen, commands[], files_touched[], listing, skills_dir_present, mounted_skills_expected[]."),
    F("mounted_skills", "STRING", mode="REPEATED",
      description="Skills the agent config claims are mounted. Diff against workspace_manifest.skills_dir_present for a standing F-01 regression check: the mount fails silently, so an `ls` is the only proof."),

    # -- content --------------------------------------------------------------
    F("user_text", "STRING",
      description="Inbound prompt. NULL when SESSION_STORE_CAPTURE_TEXT=0; the char count is always recorded."),
    F("user_text_chars", "INT64", description="Length of the inbound prompt before truncation."),
    F("agent_text", "STRING",
      description="Outbound response. NULL when SESSION_STORE_CAPTURE_TEXT=0."),
    F("agent_text_chars", "INT64", description="Length of the response before truncation."),
    F("is_truncated", "BOOL",
      description="TRUE if user_text or agent_text was clipped at SESSION_STORE_MAX_TEXT_CHARS."),

    # -- health ---------------------------------------------------------------
    F("status", "STRING", description="Terminal interaction state as reported by the platform."),
    F("error_message", "STRING", description="Populated on event_type='turn_failed'."),
    F("latency_ms", "INT64", description="Wall-clock time for the whole turn, as the caller experienced it."),
    F("polls", "INT64", description="Poll iterations spent waiting. A high count with a good result is the F-11 budget earning its keep."),
    F("poll_errors", "INT64", description="Failed interactions.get calls during polling."),
    F("bridge_revision", "STRING",
      description="Cloud Run revision (K_REVISION). A change here between consecutive turns of one session is a cold start or scale-out — i.e. exactly the F-10 event this table exists to survive."),
]

TABLE_DESCRIPTION = (
    "Append-only event log of every A2A bridge turn against a GEAP Managed Agent. "
    "Two jobs: (1) durable session state so a Cloud Run cold start or scale-out no "
    "longer loses the conversation and the /workspace sandbox (worklog F-10) — the "
    "bridge reads the newest row per (agent_resource_name, session_id) on an L1 cache "
    "miss; (2) an audit trail of what each generated agent was asked and what it did to "
    "its workspace. NEVER UPDATE THIS TABLE: rows sit in the streaming buffer where "
    "UPDATE/DELETE fail for up to 90 minutes. Current state is derived, see "
    "v_session_state."
)

VIEWS = {
    "v_session_state": f"""
-- Current continuity state: the newest turn per session.
-- This is what the bridge reconstructs on a cold start, and the fastest way to
-- answer "is this session still resumable?" by hand.
SELECT * EXCEPT(rn) FROM (
  SELECT
    *,
    ROW_NUMBER() OVER (
      PARTITION BY agent_resource_name, session_id ORDER BY ts DESC
    ) AS rn,
    -- Environments go Idle at 15 min, Offline at 7 days, then vanish. Past that
    -- the stored environment_id cannot restore anything and the bridge will
    -- correctly degrade to fresh_workspace.
    TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), ts, MINUTE) AS minutes_since_last_turn,
    TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), ts, MINUTE) > 15 AS environment_likely_idle,
    TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), ts, DAY) > 7   AS environment_likely_gone
  FROM `{TABLE_FQN}`
)
WHERE rn = 1
""",
    "v_agent_activity": f"""
-- Per-agent rollup. The health columns are the ones worth watching:
--   degraded_turns        > 0  -> state was dropped mid-session (F-10 / F-53)
--   workspace_replaced    > 0  -> environment_id changed under us (F-53)
--   turns_missing_skills  > 0  -> a turn looked at the skills dir and it was NOT
--                                 there. That is an F-01 regression, and it is
--                                 the only way to catch one: the mount fails
--                                 silently, so a 200 from agents.create proves
--                                 nothing.
SELECT
  agent_id,
  ANY_VALUE(agent_display_name)             AS agent_display_name,
  COUNT(*)                                  AS turns,
  COUNT(DISTINCT session_id)                AS sessions,
  MIN(ts)                                   AS first_seen,
  MAX(ts)                                   AS last_seen,
  COUNTIF(create_mode != 'full')            AS degraded_turns,
  COUNTIF(environment_reused IS FALSE AND turn_index > 1) AS workspace_replaced,
  COUNTIF(event_type = 'turn_failed')       AS failed_turns,
  COUNTIF(event_type = 'turn_empty')        AS empty_turns,
  COUNTIF(JSON_VALUE(workspace_manifest, '$.skills_dir_present') = 'false')
                                            AS turns_missing_skills,
  ROUND(AVG(latency_ms))                    AS avg_latency_ms,
  APPROX_QUANTILES(latency_ms, 100)[OFFSET(95)] AS p95_latency_ms,
  COUNT(DISTINCT bridge_revision)           AS bridge_revisions_seen
FROM `{TABLE_FQN}`
GROUP BY agent_id
ORDER BY last_seen DESC
""",
}


def main(dry_run=False):
    client = bigquery.Client(project=BQ_PROJECT)

    print(f"project : {BQ_PROJECT}")
    print(f"dataset : {DATASET_FQN}  (location {LOCATION})")
    print(f"table   : {TABLE_FQN}  — {len(SCHEMA)} columns, DAY-partitioned on ts,")
    print(f"          clustered by agent_id, session_id")
    print(f"views   : {', '.join(VIEWS)}")
    if dry_run:
        print("\n--dry-run: nothing was created.")
        return 0

    dataset = bigquery.Dataset(DATASET_FQN)
    dataset.location = LOCATION
    dataset.description = (
        "Operational telemetry for GEAP Managed Agents created by the Agent "
        "Generator Factory, and the durable session store for the A2A bridge (F-10)."
    )
    client.create_dataset(dataset, exists_ok=True)
    print(f"\n✅ dataset {DATASET_FQN}")

    table = bigquery.Table(TABLE_FQN, schema=SCHEMA)
    table.description = TABLE_DESCRIPTION
    # Partitioning keeps the bridge's cold-start lookup cheap: it filters
    # ts >= now - 7d, which prunes to a handful of partitions instead of a full
    # scan that grows without bound.
    table.time_partitioning = bigquery.TimePartitioning(
        type_=bigquery.TimePartitioningType.DAY, field="ts")
    # Clustering matches that lookup's other two predicates exactly.
    table.clustering_fields = ["agent_id", "session_id"]
    table = client.create_table(table, exists_ok=True)
    print(f"✅ table   {TABLE_FQN}")

    # create_table(exists_ok=True) returns the EXISTING table untouched, so a
    # schema added after the first run would be silently ignored. Patch forward.
    existing = {f.name for f in table.schema}
    missing = [f for f in SCHEMA if f.name not in existing]
    if missing:
        table.schema = list(table.schema) + missing
        table = client.update_table(table, ["schema"])
        print(f"   ↳ added {len(missing)} new column(s): "
              f"{', '.join(f.name for f in missing)}")

    for name, sql in VIEWS.items():
        view = bigquery.Table(f"{DATASET_FQN}.{name}")
        view.view_query = sql
        try:
            client.create_table(view, exists_ok=False)
            print(f"✅ view    {name}")
        except Exception:
            # exists_ok=True would leave a stale definition in place, which is
            # worse than replacing it: these views encode the health checks.
            client.update_table(view, ["view_query"])
            print(f"✅ view    {name} (updated)")

    print("\nNext: grant the bridge's runtime service account roles/bigquery.dataEditor")
    print(f"      on {DATASET_FQN}, and roles/bigquery.jobUser on the project")
    print("      (the cold-start read runs a query job).")
    return 0


if __name__ == "__main__":
    sys.exit(main(dry_run="--dry-run" in sys.argv))

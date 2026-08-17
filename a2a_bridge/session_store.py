"""Durable session state for the A2A bridge — worklog F-10.

WHAT F-10 IS
------------
`bridge.py` kept `(interaction_id, environment_id)` in a process-local dict. Those
two ids are the only handles that reconnect a turn to its conversation and to its
`/workspace` filesystem (F-53). A Cloud Run cold start or a scale-out to a second
instance drops the dict, and turn N+1 legitimately gets a fresh sandbox — which
reads to a user as "the agent forgot everything". The demo currently only works
because the service is pinned to `min=max=1`, which masks the bug rather than
fixing it.

WHY AN EXTERNAL STORE IS MANDATORY, NOT MERELY NICE
---------------------------------------------------
Measured Session 10: `client.interactions` exposes only `cancel, create, delete,
get`. There is **no `list`**. So a lost mapping cannot be rebuilt by asking the
platform what interactions exist for an agent — the id must be durably ours or it
is gone. This is the finding that settles the design.

DESIGN — BIGQUERY AS L2, NEVER ON THE HOT PATH
----------------------------------------------
BigQuery is an analytics warehouse, not a key-value store. A point lookup costs
several hundred ms, which is fine only because it is paid *rarely*:

    L1  in-process dict   -- hit on every warm turn, ~0 ms, same as before F-10
    L2  BigQuery          -- read ONLY on an L1 miss, i.e. exactly the cold-start
                             / scale-out case F-10 is about

Writes never block the response: they are queued to a small thread pool and the
turn returns immediately. Every BigQuery failure is logged and swallowed —
**a telemetry outage must never take down the bridge**. Worst case we degrade to
precisely the old in-memory behaviour.

APPEND-ONLY. NEVER `UPDATE`.
----------------------------
Rows arrive via the streaming API and sit in the streaming buffer, where BigQuery
refuses `UPDATE`/`DELETE` for up to 90 minutes. Mutating a "current state" row is
therefore not an option and would fail intermittently in a way that looks random.
The table is an append-only event log and the current state is *derived*: the
newest row per `(agent_id, session_id)` wins. `v_session_state` does this for
humans; `_read_through` does it for the bridge.

The 7-day lookback in that query is not arbitrary: GEAP environments go Idle at
15 minutes, Offline at 7 days, and are then deleted. An older row's
`environment_id` is guaranteed dead, so restoring it would only trigger the
graded fallback in `_create_with_fallback`. Bounding the scan to 7 days is both
correct and what makes the partition filter prune.
"""

import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

# --- configuration ------------------------------------------------------------

# GOOGLE_CLOUD_PROJECT is injected by Cloud Run, so the store follows the
# service it runs in. The old literal default meant a bridge deployed into
# another project wrote its sessions into ours -- and, because the store fails
# open, did so without any visible error.
BQ_PROJECT = (
    os.environ.get("BQ_PROJECT")
    or os.environ.get("GOOGLE_CLOUD_PROJECT")
    or ""
).strip()
BQ_DATASET = os.environ.get("BQ_SESSION_DATASET", "managed_agent_ops")
BQ_TABLE = os.environ.get("BQ_SESSION_TABLE", "agent_sessions")

# "bigquery" (default) or "memory". Anything unrecognised falls back to memory.
SESSION_STORE_BACKEND = os.environ.get("SESSION_STORE", "bigquery").strip().lower()

# Prompt and response bodies. The rest of this bridge deliberately logs only
# `prompt_chars` and not the prompt itself, on the grounds that it can carry
# customer data. Persisting the text to BigQuery is a real change to that stance,
# so it gets its own switch — set SESSION_STORE_CAPTURE_TEXT=0 to store only
# lengths. Default ON because the owner asked for a table that tracks what the
# agents are actually doing, and a session log with no content answers nothing.
CAPTURE_TEXT = os.environ.get("SESSION_STORE_CAPTURE_TEXT", "1") not in ("0", "false", "False")

# Longest text persisted per column. Beyond this the row is marked is_truncated
# rather than silently shortened.
MAX_TEXT_CHARS = int(os.environ.get("SESSION_STORE_MAX_TEXT_CHARS", "8000"))

# Hard ceiling on how long a cold-start read may block a turn. If BigQuery is
# slow we would rather start a fresh session than hang the user's first message.
READ_TIMEOUT_SECONDS = float(os.environ.get("SESSION_STORE_READ_TIMEOUT", "10"))

# Environments are dead after 7 days (Idle at 15 min, Offline at 7 d, then gone),
# so a older row cannot restore anything. Doubles as the partition pruning bound.
LOOKBACK_DAYS = int(os.environ.get("SESSION_STORE_LOOKBACK_DAYS", "7"))

TABLE_FQN = f"{BQ_PROJECT}.{BQ_DATASET}.{BQ_TABLE}"


def _log(event, severity="INFO", **fields):
    """Structured Cloud Logging line. Mirrors bridge.log; never raises.

    Duplicated rather than imported to keep this module importable on its own
    (the table-creation script and the unit tests both use it without FastAPI).
    """
    try:
        entry = {"severity": severity, "event": event, "message": event}
        entry.update(fields)
        sys.stdout.write(json.dumps(entry, default=str) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def _clip(text):
    """Return (text_or_None, chars, truncated)."""
    if text is None:
        return None, 0, False
    s = str(text)
    n = len(s)
    if not CAPTURE_TEXT:
        return None, n, False
    if n > MAX_TEXT_CHARS:
        return s[:MAX_TEXT_CHARS], n, True
    return s, n, False


# --- workspace manifest -------------------------------------------------------
#
# The owner asked the table to record "the content of the workspace". The bridge
# never sees the filesystem — it posts a prompt and reads a response — so there
# are exactly two honest ways to fill this column:
#
#   1. FREE. Parse the step trace the bridge ALREADY fetches while polling.
#      Every `run_command` and file tool call is in there with its real stdout.
#      This is evidence of what touched /workspace, at zero extra cost, and it
#      obeys the §15.6 rule: read the trace, never the model's prose.
#   2. EXPLICIT. Append a quiet `ls -laR /workspace` to the prompt. Guarantees a
#      full listing but costs a step and pollutes the conversation, so it is
#      opt-in via WORKSPACE_MANIFEST=1.
#
# Anything else — asking the model to describe its own filesystem — is exactly
# the confabulation F-53 and F-01 were both lost to for multiple sessions.

_FILE_TOOLS = ("create_file", "write_file", "view_file", "read_file",
               "list_files", "delete_file", "edit_file")

# Paths that look like they live in the sandbox, for the files_touched list.
_PATH_RE = re.compile(r"(/workspace[\w./\-]*)")


def manifest_from_steps(final, mounted_skills=None):
    """Derive a workspace manifest from an interaction's step trace.

    Returns a JSON-serialisable dict, or None if there is nothing to say. Never
    raises: a telemetry helper must not be able to fail a turn.
    """
    try:
        steps = getattr(final, "steps", None) or []
        commands, files_touched, listings, failed_listings = [], [], [], []

        for step in steps:
            d = step.model_dump() if hasattr(step, "model_dump") else dict(step)
            name = d.get("name")
            stype = d.get("type")
            # GEAP spells this `arguments`, not `args`, and the shell command
            # lands under `CommandLine` -- capitalised, alongside `Cwd` and
            # `WaitMsBeforeAsync`. Reading only `args["command"]` is why every
            # manifest recorded `commands: []` while the sandbox was busily
            # running `ls`, which left the F-01 detector permanently blind
            # (worklog F-62, measured against a live trace in Session 11).
            # Both spellings are accepted: `args`/`command` is the shape the
            # unit tests were written against and may still be what the
            # developer-surface SDK emits.
            args = d.get("arguments") or d.get("args") or {}

            if stype == "function_call" and name == "run_command":
                cmd = args.get("CommandLine") or args.get("command")
                if cmd:
                    cwd = args.get("Cwd")
                    commands.append(f"[{cwd}] {cmd}"[:1000] if cwd else str(cmd)[:1000])
            elif stype == "function_call" and name in _FILE_TOOLS:
                path = (args.get("path") or args.get("file_path")
                        or args.get("filename") or args.get("AbsolutePath")
                        or args.get("TargetFile"))
                if path:
                    files_touched.append({"op": name, "path": str(path)[:500]})
            elif stype == "function_result":
                res = d.get("result") or {}
                out = res.get("Output")
                if not out:
                    continue
                out = str(out)
                exit_code = res.get("ExitCode")
                # Keep the output of listing-ish commands: that IS the workspace
                # content, straight from the sandbox rather than from the model.
                #
                # Only if the command SUCCEEDED. A failed `ls /workspace/.agent/
                # skills` prints "ls: cannot access '/workspace/.agent/skills':
                # No such file or directory" -- which contains the path, so a
                # naive substring test on the output reads a missing directory
                # as proof the mount worked. Exactly backwards, and it would
                # have hidden the very bug this detector exists to catch.
                if (name == "run_command"
                        and re.search(r"\b(ls|find|tree|stat)\b",
                                      " ".join(commands[-1:]))):
                    if exit_code in (0, None):
                        listings.append(out[:4000])
                    else:
                        failed_listings.append(
                            {"command": (commands[-1:] or [None])[0],
                             "exit_code": exit_code, "output": out[:1000]})
                # Harvest observed paths from successful output only, for the
                # same reason: an error message naming a path is not evidence
                # that the path exists.
                if exit_code in (0, None):
                    for m in _PATH_RE.findall(out):
                        p = {"op": "observed", "path": m[:500]}
                        if p not in files_touched:
                            files_touched.append(p)

        joined = "\n".join(listings)
        skills_root = "/workspace/.agent/skills"
        # Tri-state on purpose: True/False are evidence, None means this turn
        # simply never looked. Recording None as False would manufacture an F-01
        # regression out of a turn that ran no commands.
        skills_dir_present = None
        if joined:
            skills_dir_present = skills_root in joined
        # A listing of the skills root that FAILED is positive evidence of
        # absence -- stronger than the substring test above, so it wins.
        if any(skills_root in (f.get("command") or "") for f in failed_listings):
            skills_dir_present = False

        manifest = {
            "source": "step_trace",
            "steps_seen": len(steps),
            "commands": commands[:50],
            "files_touched": files_touched[:200],
            "listing": joined[:16000] or None,
            # Diffing this against what tools.py CLAIMS it mounted is a standing
            # F-01 regression detector: the mount is silent when it fails, so the
            # only proof is a directory showing up in a real `ls`.
            "skills_dir_present": skills_dir_present,
            "skills_root": skills_root,
            "mounted_skills_expected": list(mounted_skills or []),
            "failed_listings": failed_listings[:20] or None,
        }
        if not (commands or files_touched or listings or failed_listings):
            manifest["note"] = "no filesystem activity observed in this turn"
        return manifest
    except Exception as err:  # never let telemetry break a turn
        _log("session_store.manifest.error", severity="WARNING",
             error_type=type(err).__name__, error=str(err)[:400])
        return None


# --- store implementations ----------------------------------------------------

class InMemorySessionStore:
    """The pre-F-10 behaviour, kept as the test double and the fail-open floor.

    Also serves as L1 inside BigQuerySessionStore, so this class is on the hot
    path of every warm turn and must stay trivial.
    """

    backend = "memory"

    def __init__(self):
        self._map = {}
        self._lock = threading.Lock()

    def get(self, agent_resource_name, session_id):
        """-> (interaction_id, environment_id, turn_index). Never raises."""
        with self._lock:
            v = self._map.get((agent_resource_name, session_id))
        if not v:
            return None, None, 0
        # Tolerate the historical bare-string and 2-tuple shapes so a warm
        # process that survives a code change degrades instead of throwing.
        if isinstance(v, tuple):
            return (list(v) + [None, 0])[0], (list(v) + [None, 0])[1], (list(v) + [None, 0, 0])[2] or 0
        return v, None, 0

    def put(self, agent_resource_name, session_id, interaction_id, environment_id,
            turn_index=0):
        with self._lock:
            self._map[(agent_resource_name, session_id)] = (
                interaction_id, environment_id, turn_index)

    def record(self, **row):
        """No-op: the in-memory store keeps state, not history."""
        return None

    def size(self):
        with self._lock:
            return len(self._map)

    def close(self):
        return None


class BigQuerySessionStore:
    """L1 dict + append-only BigQuery event log.

    Reads hit BigQuery only when L1 misses. Writes are queued and never block the
    response. Every failure degrades to in-memory behaviour and is logged.
    """

    backend = "bigquery"

    def __init__(self, table_fqn=TABLE_FQN):
        from google.cloud import bigquery  # imported here so `memory` needs no dep

        self.table_fqn = table_fqn
        self._l1 = InMemorySessionStore()
        self._client = bigquery.Client(project=BQ_PROJECT)
        # 2 workers: enough to keep up with one bridge instance's turn rate
        # without letting a BigQuery stall queue unbounded work.
        self._pool = ThreadPoolExecutor(max_workers=2,
                                        thread_name_prefix="bq-session-store")
        self._writes_ok = 0
        self._writes_failed = 0
        # Sessions already looked up in BigQuery and genuinely absent. Without
        # this, every turn of a brand-new session re-queries BigQuery on the L1
        # miss and pays the latency for a row that will never be there.
        self._known_absent = set()

    # -- read ------------------------------------------------------------------

    def get(self, agent_resource_name, session_id):
        iid, env, turn = self._l1.get(agent_resource_name, session_id)
        if iid:
            return iid, env, turn

        key = (agent_resource_name, session_id)
        if key in self._known_absent:
            return None, None, 0

        row = self._read_through(agent_resource_name, session_id)
        if not row:
            self._known_absent.add(key)
            return None, None, 0

        iid = row.get("interaction_id")
        env = row.get("environment_id")
        turn = int(row.get("turn_index") or 0)
        # Warm L1 so the rest of this instance's life is free.
        self._l1.put(agent_resource_name, session_id, iid, env, turn)
        return iid, env, turn

    def _read_through(self, agent_resource_name, session_id):
        """The F-10 recovery path: rebuild state after a cold start."""
        from google.cloud import bigquery

        sql = f"""
            SELECT interaction_id, environment_id, turn_index, ts
            FROM `{self.table_fqn}`
            WHERE ts >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
              AND agent_resource_name = @agent
              AND session_id = @session
              AND interaction_id IS NOT NULL
            ORDER BY ts DESC
            LIMIT 1
        """
        cfg = bigquery.QueryJobConfig(query_parameters=[
            bigquery.ScalarQueryParameter("days", "INT64", LOOKBACK_DAYS),
            bigquery.ScalarQueryParameter("agent", "STRING", agent_resource_name),
            bigquery.ScalarQueryParameter("session", "STRING", session_id),
        ])
        t0 = time.monotonic()
        try:
            rows = list(self._client.query(sql, job_config=cfg)
                        .result(timeout=READ_TIMEOUT_SECONDS))
        except Exception as err:
            # Fail OPEN. A recovery lookup that errors means we start a fresh
            # session — the pre-F-10 outcome — not a failed turn.
            _log("session_store.read.error", severity="ERROR",
                 agent=agent_resource_name, session_id=session_id,
                 error_type=type(err).__name__, error=str(err)[:600],
                 note="falling back to a fresh session; turn continues")
            return None

        took_ms = int((time.monotonic() - t0) * 1000)
        if not rows:
            _log("session_store.read.miss", agent=agent_resource_name,
                 session_id=session_id, took_ms=took_ms,
                 note="no prior turn in BigQuery; this is a new session")
            return None

        row = dict(rows[0])
        # This line is the proof F-10 is fixed: an L1 miss that still recovers
        # the ids means the state survived the process that created it.
        _log("session_store.read.recovered", agent=agent_resource_name,
             session_id=session_id, took_ms=took_ms, finding="F-10",
             interaction_id=row.get("interaction_id"),
             environment_id=row.get("environment_id"),
             turn_index=row.get("turn_index"),
             note="session state restored from BigQuery after an L1 miss")
        return row

    # -- write -----------------------------------------------------------------

    def put(self, agent_resource_name, session_id, interaction_id, environment_id,
            turn_index=0):
        """L1 only. Durability comes from record(), which the bridge always calls."""
        self._l1.put(agent_resource_name, session_id, interaction_id,
                     environment_id, turn_index)

    def record(self, **row):
        """Queue one append. Returns immediately; the turn never waits on BigQuery."""
        try:
            self._pool.submit(self._insert, row)
        except Exception as err:  # pool saturated or shutting down
            self._writes_failed += 1
            _log("session_store.write.dropped", severity="WARNING",
                 error_type=type(err).__name__, error=str(err)[:300])

    def _insert(self, row):
        try:
            errors = self._client.insert_rows_json(self.table_fqn, [row])
            if errors:
                self._writes_failed += 1
                # insert_rows_json reports per-row problems in the RETURN value,
                # not by raising. Swallowing this silently is how a telemetry
                # table ends up quietly empty.
                _log("session_store.write.rejected", severity="ERROR",
                     table=self.table_fqn, errors=str(errors)[:1500],
                     session_id=row.get("session_id"),
                     trace_id=row.get("trace_id"))
            else:
                self._writes_ok += 1
        except Exception as err:
            self._writes_failed += 1
            _log("session_store.write.error", severity="ERROR",
                 table=self.table_fqn, error_type=type(err).__name__,
                 error=str(err)[:600], trace_id=row.get("trace_id"))

    def size(self):
        return self._l1.size()

    def stats(self):
        return {"writes_ok": self._writes_ok, "writes_failed": self._writes_failed,
                "l1_size": self._l1.size(), "known_absent": len(self._known_absent)}

    def close(self):
        try:
            self._pool.shutdown(wait=True, cancel_futures=False)
        except Exception:
            pass


def build_session_store():
    """Pick a backend from the environment, falling back to memory on any problem.

    A bridge that will not start because its telemetry table is missing is a
    worse outcome than a bridge with no telemetry, so every failure here is a
    warning and a downgrade — never an exception.
    """
    if SESSION_STORE_BACKEND == "memory":
        _log("session_store.init", backend="memory",
             note="SESSION_STORE=memory; F-10 is NOT mitigated in this process")
        return InMemorySessionStore()

    try:
        store = BigQuerySessionStore()
        _log("session_store.init", backend="bigquery", table=TABLE_FQN,
             capture_text=CAPTURE_TEXT, lookback_days=LOOKBACK_DAYS,
             finding="F-10", note="session state survives cold start / scale-out")
        return store
    except Exception as err:
        _log("session_store.init.failed", severity="ERROR", backend="bigquery",
             table=TABLE_FQN, error_type=type(err).__name__, error=str(err)[:600],
             note=("degraded to in-memory; F-10 is live again. Check the table "
                   "exists (python3 -m a2a_bridge.setup_session_table) and that "
                   "the runtime SA has roles/bigquery.dataEditor."))
        return InMemorySessionStore()

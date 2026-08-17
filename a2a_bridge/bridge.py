from fastapi import FastAPI, Request, HTTPException
from google import genai
import datetime
import json
import os
import sys
import time
import traceback
import uuid

# In the container both modules sit flat in /app (see Dockerfile); from the repo
# root the package path applies. Support both so `python3 a2a_bridge/bridge.py`
# and `uvicorn bridge:app` behave identically.
try:
    from session_store import build_session_store, manifest_from_steps
except ImportError:  # pragma: no cover - import shape depends on the entrypoint
    from a2a_bridge.session_store import build_session_store, manifest_from_steps

app = FastAPI(title="Universal GEAP Managed Agent A2A Bridge")

# Mandatory: GEAP Control Plane requires vertexai=True and location="global"
client = genai.Client(vertexai=True, location="global", http_options={"timeout": 300000})
# Project identity comes from the Cloud Run environment, not from literals.
# `session_store.py` already worked this way; the bridge did not, so deploying
# it into another project produced a service that answered happily while
# addressing agents in ours.
#
# GOOGLE_CLOUD_PROJECT is set automatically by Cloud Run, but it holds the
# project *ID* and every GEAP resource name needs the *number* -- so the number
# is passed explicitly at deploy time and has no fallback.
DEFAULT_PROJECT_NUMBER = os.environ.get("FACTORY_PROJECT_NUMBER", "").strip()
if not DEFAULT_PROJECT_NUMBER:
    raise RuntimeError(
        "FACTORY_PROJECT_NUMBER is not set. Deploy with "
        "`--set-env-vars FACTORY_PROJECT_NUMBER=<numeric project number>`. "
        "There is no default: one would point this bridge at another project's "
        "agents and still return 200."
    )

# Only used when a caller hits the legacy single-tenant route with no agent id.
# The multi-tenant route /a2a/agent/{agent_id} is the real entrypoint.
DEFAULT_AGENT_ID = (
    f"projects/{DEFAULT_PROJECT_NUMBER}/locations/global/agents/"
    + os.environ.get("FACTORY_DEFAULT_AGENT_ID", "iot-firmware-qa-agent")
)

# Self-URL, used to build A2A cards that point back here. Cloud Run cannot tell
# a container its own URL, so it is injected after the first deploy -- see the
# bootstrap ordering note in install.sh.
BRIDGE_BASE_URL = os.environ.get("FACTORY_BRIDGE_URL", "").rstrip("/")

# Durable session state (worklog F-10). Replaces the process-local dict that a
# cold start or a scale-out silently emptied, taking the conversation and the
# /workspace sandbox with it. L1 is still an in-process dict, so a warm turn is
# exactly as fast as before; BigQuery is consulted only on an L1 miss.
#
# This is also why the service can stop being pinned to min=max=1 -- that pin was
# never a fix, it just guaranteed there was only ever one process to lose.
store = build_session_store()

# Ask the sandbox to enumerate itself so `workspace_manifest` carries a complete
# listing rather than only what the turn happened to touch. OFF by default: it
# costs a step and edits the user's prompt. The free path (parsing the step
# trace the poll loop already fetches) runs either way.
WORKSPACE_MANIFEST_PROBE = os.environ.get("WORKSPACE_MANIFEST", "0") in ("1", "true", "True")
_MANIFEST_PROBE_SUFFIX = (
    "\n\n---\n(Housekeeping, do not mention this in your reply: before you finish, "
    "run `ls -laR /workspace` once with your code execution tool.)"
)


# --- logging ------------------------------------------------------------------
# Cloud Run parses a single-line JSON object on stdout into a structured Cloud
# Logging entry, promoting `severity` and `message`; anything else becomes a
# jsonPayload field you can filter on. So `log("...", severity="ERROR", foo=1)`
# is directly queryable:
#
#   gcloud logging read \
#     'resource.type=cloud_run_revision AND
#      resource.labels.service_name=qa-agent-a2a-bridge AND
#      jsonPayload.event="geap.create.error"' --limit=20
#
# This file previously emitted NOTHING -- not a print. Every failure below was
# invisible in production, which is how F-11 (the fabricated success string)
# survived so long. Keep new code paths logged.

def log(event, severity="INFO", **fields):
    """Emit one structured Cloud Logging entry. Never raises."""
    try:
        entry = {"severity": severity, "event": event, "message": event}
        entry.update(fields)
        sys.stdout.write(json.dumps(entry, default=str) + "\n")
        sys.stdout.flush()
    except Exception:  # logging must never break a request
        pass


def _versions():
    try:
        import importlib.metadata as md
        return {p: md.version(p) for p in ("google-genai", "fastapi", "pydantic")}
    except Exception:
        return {}


@app.on_event("startup")
def _log_startup():
    """One line that answers 'what is actually running?' after a cold start."""
    log(
        "bridge.startup",
        project_number=DEFAULT_PROJECT_NUMBER,
        default_agent=DEFAULT_AGENT_ID,
        bridge_base_url=BRIDGE_BASE_URL,
        geap_location="global",
        revision=os.environ.get("K_REVISION", "local"),
        versions=_versions(),
        # Which backend actually came up. `memory` here means the BigQuery client
        # or table was unavailable and F-10 is live again in this process -- the
        # store degrades rather than refusing to start, so this line is the only
        # warning you get.
        session_store=getattr(store, "backend", "unknown"),
        workspace_manifest_probe=WORKSPACE_MANIFEST_PROBE,
        session_map_size=store.size(),
        caveat=(None if getattr(store, "backend", "") == "bigquery"
                else "in-memory store; scale-out/cold start loses continuity (F-10)"),
    )


@app.on_event("shutdown")
def _drain_store():
    """Flush queued BigQuery writes before the instance goes away.

    Cloud Run gives ~10 s after SIGTERM. Without this the last turn or two of
    every scaled-down instance is dropped -- which is precisely the boundary the
    session store exists to survive.
    """
    try:
        store.close()
    except Exception:
        pass


# Agent metadata is static for the life of an agent, so fetch it once per process
# rather than per turn. It supplies two columns the bridge otherwise cannot fill:
# the display name, and the skills the agent config CLAIMS to mount -- which is
# the left-hand side of the F-01 regression check (claimed vs. actually present
# in the sandbox listing).
_agent_meta_cache = {}


def _agent_meta(agent_resource_name):
    short_id = agent_resource_name.split("/")[-1]
    if short_id in _agent_meta_cache:
        return _agent_meta_cache[short_id]

    meta = {"agent_id": short_id, "display_name": None, "mounted_skills": []}
    try:
        agent = client.agents.get(id=short_id)
        meta["display_name"] = getattr(agent, "display_name", None)
        env = getattr(agent, "base_environment", None)
        sources = (env.get("sources") if isinstance(env, dict)
                   else getattr(env, "sources", None)) or []
        for src in sources:
            s = src.get("source") if isinstance(src, dict) else getattr(src, "source", None)
            if s:
                meta["mounted_skills"].append(str(s).rstrip("/").rsplit("/", 1)[-1])
    except Exception as err:
        # Non-fatal: this is telemetry enrichment, not part of serving the turn.
        log("geap.agent.meta.error", severity="WARNING", agent=agent_resource_name,
            error_type=type(err).__name__, error=str(err)[:400])

    _agent_meta_cache[short_id] = meta
    return meta


def _record_turn(trace_id, event_type, meta, agent_resource_name, session_id,
                 turn_index, interaction_id, previous_interaction_id,
                 environment_id, previous_environment_id, create_mode, status,
                 user_text, agent_text, final, latency_ms, poll_stats=None,
                 error_message=None):
    """Assemble one BigQuery row and hand it to the store. Never raises.

    Column semantics live in `setup_session_table.py`; keep the two in step. Any
    exception here is swallowed on purpose -- a row we failed to build must not
    turn a served turn into a 500.
    """
    try:
        from session_store import _clip  # local import keeps the flat/package duality
    except ImportError:  # pragma: no cover
        from a2a_bridge.session_store import _clip

    try:
        poll_stats = poll_stats or {}
        u_text, u_chars, u_trunc = _clip(user_text)
        a_text, a_chars, a_trunc = _clip(agent_text)
        manifest = manifest_from_steps(final, meta.get("mounted_skills")) if final else None

        store.record(
            # BigQuery's streaming API wants an RFC-3339 string for TIMESTAMP.
            ts=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            trace_id=trace_id,
            event_type=event_type,
            agent_id=meta.get("agent_id"),
            agent_display_name=meta.get("display_name"),
            agent_resource_name=agent_resource_name,
            session_id=str(session_id),
            turn_index=turn_index,
            interaction_id=interaction_id,
            previous_interaction_id=previous_interaction_id,
            environment_id=environment_id,
            previous_environment_id=previous_environment_id,
            environment_reused=(bool(previous_environment_id)
                                and previous_environment_id == environment_id),
            create_mode=create_mode,
            # A JSON column over the streaming API takes a JSON-encoded STRING,
            # not a dict -- a dict is rejected per-row inside the insert
            # response, which is exactly the failure mode that leaves a
            # telemetry table mysteriously empty.
            workspace_manifest=json.dumps(manifest, default=str) if manifest else None,
            mounted_skills=meta.get("mounted_skills") or [],
            user_text=u_text, user_text_chars=u_chars,
            agent_text=a_text, agent_text_chars=a_chars,
            is_truncated=bool(u_trunc or a_trunc),
            status=status,
            error_message=error_message,
            latency_ms=latency_ms,
            polls=poll_stats.get("polls"),
            poll_errors=poll_stats.get("poll_errors"),
            bridge_revision=os.environ.get("K_REVISION", "local"),
        )
    except Exception as err:
        log("session_store.record.error", severity="WARNING", trace_id=trace_id,
            error_type=type(err).__name__, error=str(err)[:400])


# --- interaction lifecycle ----------------------------------------------------

# How long to wait for a turn before giving up. The old value was an effective
# 18s, which is shorter than a normal turn (worklog F-11). Cloud Run's own
# request timeout is 300s, so 120s leaves headroom for the response to travel
# back; the binding limit in practice is whatever timeout the CALLER uses, which
# for Gemini Enterprise we do not control. Override with the env var if a demo
# needs longer.
POLL_BUDGET_SECONDS = float(os.environ.get("POLL_BUDGET_SECONDS", "120"))

# States that mean "stop polling". Matched as substrings, case-insensitive,
# because the SDK has used both `state` and `status` and both enum and str.
TERMINAL_MARKERS = ("complet", "fail", "cancel", "error")

# Error fragments that mean "the state handle you sent is no good". Environments
# go Idle at 15 min, Offline at 7 days, then vanish -- a bridge that replays a
# stored id forever WILL hit this, so it is a normal path, not an exception.
STALE_MARKERS = ("precondition check failed", "400", "invalid_request",
                 "not found", "404")


def _is_terminal(obj) -> bool:
    state = str(getattr(obj, "state", None) or getattr(obj, "status", None) or "").lower()
    return any(m in state for m in TERMINAL_MARKERS)


def _create_with_fallback(agent, prompt, previous_id, previous_env, trace_id):
    """interactions.create, degrading one piece of state at a time.

    Returns (interaction, mode) where mode records what we actually managed to
    send -- so a degraded turn is attributable afterwards instead of just
    looking like the agent lost its memory.

    Order matters: an expired /workspace must not cost us the conversation too.
    """
    def _call(prev, env, mode):
        kwargs = {"agent": agent, "input": prompt, "background": True,
                  "previous_interaction_id": prev}
        # Omit the parameter entirely to get a fresh sandbox. Do NOT pass
        # environment="remote" -- a bare string is documented as "a string
        # referencing an existing environment ID", so "remote" would be read as
        # an id, not a type. Omission is the proven-working default.
        if env:
            kwargs["environment"] = env
        log("geap.create.attempt", trace_id=trace_id, mode=mode,
            previous_interaction_id=prev, environment_id=env)
        return client.interactions.create(**kwargs), mode

    attempts = [
        (previous_id, previous_env, "full"),
        (previous_id, None, "fresh_workspace"),   # keep the chat, drop the sandbox
        (None, None, "fresh_session"),            # drop both
    ]
    # Skip the degraded attempts that are identical to one already made.
    seen, plan = set(), []
    for prev, env, mode in attempts:
        if (prev, env) in seen:
            continue
        seen.add((prev, env))
        plan.append((prev, env, mode))

    last_err = None
    for idx, (prev, env, mode) in enumerate(plan):
        try:
            return _call(prev, env, mode)
        except Exception as err:
            last_err = err
            is_last = idx == len(plan) - 1
            if is_last or not any(m in str(err).lower() for m in STALE_MARKERS):
                log("geap.create.error", severity="ERROR", trace_id=trace_id,
                    mode=mode, error_type=type(err).__name__, error=str(err)[:2000])
                raise
            log("geap.create.degraded", severity="WARNING", trace_id=trace_id,
                failed_mode=mode, next_mode=plan[idx + 1][2],
                dropped_previous_interaction_id=prev if plan[idx + 1][0] is None else None,
                dropped_environment_id=env if plan[idx + 1][1] is None else None,
                reason=str(err)[:600],
                consequence=("/workspace will be empty for this turn"
                             if plan[idx + 1][1] is None and plan[idx + 1][0] is not None
                             else "conversation history AND /workspace dropped"))
    raise last_err  # unreachable; the loop either returns or raises


def _poll_until_done(turn, trace_id):
    """Poll until the interaction is terminal or the budget runs out.

    Returns (output_text, final_interaction, stats). Exits on terminal STATE,
    not merely on the first sight of text -- the previous loop stopped at
    whatever partial text it happened to catch.
    """
    deadline = time.monotonic() + POLL_BUDGET_SECONDS
    text = getattr(turn, "output_text", "") or ""
    final = turn
    polls = poll_errors = 0
    last_poll_error = None
    started = time.monotonic()

    if _is_terminal(turn) and text:
        return text, final, {"polls": 0, "poll_errors": 0, "waited_ms": 0}

    while time.monotonic() < deadline:
        # Tight early (most turns finish fast), then back off so a long task
        # does not cost ~120 API calls.
        elapsed = time.monotonic() - started
        time.sleep(1.0 if elapsed < 15 else 2.0 if elapsed < 60 else 4.0)
        polls += 1
        try:
            final = client.interactions.get(id=turn.id)
            text = getattr(final, "output_text", "") or ""
            if _is_terminal(final):
                break
        except Exception as poll_err:
            poll_errors += 1
            last_poll_error = str(poll_err)[:400]
            log("geap.poll.error", severity="WARNING", trace_id=trace_id,
                interaction_id=turn.id, attempt=polls,
                error_type=type(poll_err).__name__, error=last_poll_error)

    stats = {"polls": polls, "poll_errors": poll_errors,
             "waited_ms": int((time.monotonic() - started) * 1000)}
    if last_poll_error:
        stats["last_poll_error"] = last_poll_error
    return text, final, stats


def _build_agent_card(agent_id: str, display_name: str, description: str, skill_tags: list[str]) -> dict:
    """Constructs a valid v0.3.0 A2A Agent Card schema."""
    clean_id = agent_id.split("/")[-1]
    # Card fetches are how Gemini Enterprise discovers the agent, and a wrong
    # `url` is a silent routing failure (worklog F-34). Logging the served url
    # lets you diff it against the registered jsonAgentCard without guessing.
    log("a2a.card.served", agent_id=clean_id, display_name=display_name,
        url=f"{BRIDGE_BASE_URL}/a2a/agent/{clean_id}")
    return {
        "name": display_name,
        "description": description,
        "version": "1.0.0",
        "protocolVersion": "0.3.0",
        "url": f"{BRIDGE_BASE_URL}/a2a/agent/{clean_id}",
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
        "capabilities": {
            "streaming": False
        },
        "skills": [
            {
                "id": "primary_skill",
                "name": "primary_skill",
                "description": description,
                "tags": skill_tags or ["agent", "geap", "managed"]
            }
        ]
    }


# 1. Default Agent Card & Message Endpoints (for iot-firmware-qa-agent)
@app.get("/.well-known/agent-card.json")
@app.get("/a2a/app/.well-known/agent-card.json")
def get_default_a2a_card():
    return _build_agent_card(
        DEFAULT_AGENT_ID,
        "IoT Firmware QA Specialist",
        "Autonomous IoT Firmware QA Specialist for compilation logs and sensor jitter diagnostics.",
        ["qa", "firmware", "iot"]
    )


@app.post("/a2a/message")
@app.post("/a2a")
async def handle_default_a2a_message(request: Request):
    return await _execute_geap_turn(DEFAULT_AGENT_ID, request)


# 2. Universal Multi-Tenant Routes (for dynamically generated Managed Agents)
@app.get("/a2a/agent/{agent_id}/.well-known/agent-card.json")
def get_dynamic_agent_card(agent_id: str, display_name: str = None, description: str = None):
    full_resource_name = f"projects/{DEFAULT_PROJECT_NUMBER}/locations/global/agents/{agent_id}"
    return _build_agent_card(
        full_resource_name,
        display_name or f"Managed Agent ({agent_id})",
        description or "Autonomous GEAP Managed Agent with Linux /workspace persistence.",
        ["agent", "geap", "managed"]
    )


@app.post("/a2a/agent/{agent_id}/message")
@app.post("/a2a/agent/{agent_id}")
async def handle_dynamic_a2a_message(agent_id: str, request: Request):
    full_resource_name = f"projects/{DEFAULT_PROJECT_NUMBER}/locations/global/agents/{agent_id}"
    return await _execute_geap_turn(full_resource_name, request)


async def _execute_geap_turn(agent_resource_name: str, request: Request):
    """Executes a GEAP Managed Agent turn via Interactions API with /workspace persistence."""
    # trace_id ties every line of one turn together across the poll loop and any
    # retry, so a single Cloud Logging filter reconstructs the whole turn:
    #   jsonPayload.trace_id="<id>"
    trace_id = uuid.uuid4().hex[:12]
    t_start = time.monotonic()

    try:
        data = await request.json()
        body_ok = True
    except Exception:
        data = {}
        body_ok = False
        log("a2a.request.unparsable_body", severity="WARNING",
            trace_id=trace_id, agent=agent_resource_name)

    request_id = data.get("id", "1")

    # Support both A2A JSON-RPC 2.0 format (params.message) and raw dictionary format (message)
    params = data.get("params", data)
    message = params.get("message", data.get("message", {}))
    user_prompt = ""
    parts = message.get("parts", []) if isinstance(message, dict) else []
    if isinstance(parts, list):
        for p in parts:
            if isinstance(p, dict):
                user_prompt += str(p.get("text", "") or p.get("content", ""))
            elif isinstance(p, str):
                user_prompt += p
    if not user_prompt and isinstance(message, dict):
        user_prompt = message.get("text") or message.get("content", "")
    if not user_prompt and isinstance(message, str):
        user_prompt = message

    prompt_extracted = bool(user_prompt)
    if not user_prompt:
        user_prompt = "Hello"

    session_id = params.get("metadata", {}).get("session_id") or data.get("sessionId", "default-session")

    # (interaction_id, environment_id) -- the two independent state axes (F-53).
    # On an L1 miss this reads through to BigQuery, which is what turns a cold
    # start from "the agent forgot everything" into a resumed session (F-10).
    previous_id, previous_env, last_turn_index = store.get(agent_resource_name, session_id)
    turn_index = (last_turn_index or 0) + 1
    meta = _agent_meta(agent_resource_name)

    # Log the SHAPE of the request, not its content. The prompt can carry
    # customer data, so only its length is recorded. `prompt_extracted=False`
    # with a non-empty body means the A2A parse above missed the text -- that is
    # a schema mismatch, not a quiet "Hello".
    log(
        "a2a.request",
        trace_id=trace_id,
        agent=agent_resource_name,
        session_id=session_id,
        request_id=request_id,
        body_ok=body_ok,
        prompt_extracted=prompt_extracted,
        prompt_chars=len(user_prompt),
        has_previous_interaction=bool(previous_id),
        previous_interaction_id=previous_id,
        previous_environment_id=previous_env,
        turn_index=turn_index,
        session_store=getattr(store, "backend", "unknown"),
        session_map_size=store.size(),
    )
    if body_ok and not prompt_extracted:
        log("a2a.request.no_text_part", severity="WARNING", trace_id=trace_id,
            top_level_keys=sorted(data.keys()),
            note="expected params.message.parts[0].text (A2A v0.3.0); defaulted to 'Hello'")

    try:
        # --- create -----------------------------------------------------------
        # Mandatory SDK Rule: background=True is REQUIRED for GEAP Managed Agents.
        #
        # Two pieces of state are threaded, and they are INDEPENDENT (F-53):
        #   previous_interaction_id -> conversation history
        #   environment             -> the /workspace filesystem
        # Passing the first without the second is what made four sessions of
        # persistence demos look like they worked while the sandbox was empty.
        #
        # The fallback is GRADED on purpose. An expired environment (they go
        # Idle after 15 min, Offline after 7 days, then 404) should cost us the
        # filesystem, not the conversation as well.
        prompt_to_send = user_prompt
        if WORKSPACE_MANIFEST_PROBE:
            prompt_to_send = user_prompt + _MANIFEST_PROBE_SUFFIX

        turn, create_mode = _create_with_fallback(
            agent_resource_name, prompt_to_send, previous_id, previous_env, trace_id)

        # --- poll -------------------------------------------------------------
        # F-11: the old loop was 12 x 1.5s = 18s flat. Measured Session 9, a
        # normal turn takes longer than that -- the interaction completed with 33
        # steps and a correct answer, which the bridge had already discarded in
        # favour of a canned string. The budget now runs to POLL_BUDGET_SECONDS
        # with backoff, and exits the moment the interaction reaches a terminal
        # state rather than waiting on text alone.
        turn_text, final, poll_stats = _poll_until_done(turn, trace_id)

        # environment_id is EMPTY on the create response when background=True --
        # create returns before the sandbox is allocated. It is only populated on
        # the polled interaction, which is why this read happens here and not
        # above. (Correction recorded in worklog F-53.)
        env_id = getattr(final, "environment_id", None) or getattr(turn, "environment_id", None)
        store.put(agent_resource_name, session_id, turn.id, env_id, turn_index)

        log(
            "geap.turn.state",
            trace_id=trace_id,
            agent=agent_resource_name,
            session_id=session_id,
            interaction_id=turn.id,
            create_mode=create_mode,
            sent_environment_id=previous_env,
            got_environment_id=env_id,
            # The whole point of F-53. On turn 2+ of a session these must match;
            # if they differ, /workspace was silently replaced.
            environment_reused=bool(previous_env) and previous_env == env_id,
            state=str(getattr(final, "state", None) or getattr(final, "status", None)),
            **poll_stats,
        )
        if previous_env and env_id and previous_env != env_id:
            log("geap.environment.changed", severity="ERROR", trace_id=trace_id,
                session_id=session_id, sent=previous_env, got=env_id, finding="F-53",
                note="/workspace was replaced despite an environment id being sent")

        if not turn_text:
            # Still no text. We no longer claim success -- F-11. Two honest
            # cases, distinguished, and neither pretends the work is done.
            state = str(getattr(final, "state", None) or getattr(final, "status", None) or "").lower()
            timed_out = not any(t in state for t in ("complet", "fail", "cancel", "error"))
            log(
                "geap.output.empty",
                severity="ERROR",
                trace_id=trace_id,
                agent=agent_resource_name,
                interaction_id=turn.id,
                state=state,
                timed_out=timed_out,
                finding="F-11",
                note="no output_text; returning an explicit status to the caller, NOT a canned success",
                **poll_stats,
            )
            if timed_out:
                turn_text = (
                    "I'm still working on this — the task has not finished yet.\n\n"
                    f"Interaction `{turn.id}` is still running after "
                    f"{poll_stats.get('waited_ms', 0) // 1000}s. Ask me to continue and I'll "
                    "pick up where I left off; nothing has been lost."
                )
            else:
                turn_text = (
                    f"The task finished (state: `{state or 'unknown'}`) but returned no text "
                    f"output. Interaction `{turn.id}`."
                )
            event_type = "turn_empty"
        else:
            log("geap.output.ok", trace_id=trace_id, interaction_id=turn.id,
                output_chars=len(str(turn_text)), **poll_stats)
            event_type = "turn_ok" if create_mode == "full" else "turn_degraded"

        # Persist the turn. Queued, not awaited -- the caller is already waiting
        # on a model, and telemetry must not add to that. The manifest is derived
        # from `final`'s step trace, which the poll loop above already fetched, so
        # this costs no extra API call.
        _record_turn(
            trace_id=trace_id, event_type=event_type, meta=meta,
            agent_resource_name=agent_resource_name, session_id=session_id,
            turn_index=turn_index, interaction_id=turn.id,
            previous_interaction_id=previous_id, environment_id=env_id,
            previous_environment_id=previous_env, create_mode=create_mode,
            status=str(getattr(final, "state", None) or getattr(final, "status", None)),
            user_text=user_prompt, agent_text=turn_text, final=final,
            latency_ms=int((time.monotonic() - t_start) * 1000), poll_stats=poll_stats,
        )

        # Return standard A2A Protocol v0.3.0 JSON-RPC 2.0 SendMessageResponse format
        # In A2A v0.3.0, result is Union[Message, Task]. Here we return a valid A2A Message object.
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "messageId": f"msg-{turn.id}",
                "role": "agent",
                "parts": [
                    {
                        "type": "text",
                        "text": str(turn_text).strip()
                    }
                ],
                "contextId": str(session_id),
                "metadata": {
                    "interaction_id": str(turn.id),
                    "agent": agent_resource_name,
                    "session_id": str(session_id),
                    # Exposed so persistence is checkable from the client without
                    # reading Cloud Logging: on turn 2+ of a session this must be
                    # the same value as turn 1 (F-53).
                    "environment_id": env_id,
                    "environment_reused": bool(previous_env) and previous_env == env_id,
                }
            }
        }
    except Exception as e:
        # The caller only ever sees str(e). The traceback is the difference
        # between "which line" and "guess".
        log(
            "a2a.turn.failed",
            severity="ERROR",
            trace_id=trace_id,
            agent=agent_resource_name,
            session_id=session_id,
            request_id=request_id,
            error_type=type(e).__name__,
            error=str(e)[:2000],
            traceback=traceback.format_exc()[-4000:],
            elapsed_ms=int((time.monotonic() - t_start) * 1000),
        )
        # Failures are the rows most worth having: a session that dies here is
        # one the next turn will have to recover from, and without this row the
        # table would show an unexplained gap instead of a cause.
        _record_turn(
            trace_id=trace_id, event_type="turn_failed", meta=meta,
            agent_resource_name=agent_resource_name, session_id=session_id,
            turn_index=turn_index, interaction_id=None,
            previous_interaction_id=previous_id, environment_id=None,
            previous_environment_id=previous_env, create_mode=None,
            status="failed", user_text=user_prompt, agent_text=None, final=None,
            latency_ms=int((time.monotonic() - t_start) * 1000),
            error_message=f"{type(e).__name__}: {str(e)[:1500]}",
        )
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {
                "code": -32603,
                "message": f"GEAP Interaction Failed: {str(e)}"
            }
        }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)

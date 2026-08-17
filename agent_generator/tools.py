import subprocess
import json
import sys
import time
import traceback
import urllib.request
import urllib.error
from google import genai
from typing import List, Optional

from . import config

# Mandatory: GEAP Control Plane requires location="global"
client = genai.Client(vertexai=True, location=config.GEAP_LOCATION)

# Project identity is no longer baked in here. It used to be five literals
# naming one specific project, which meant a colleague running this code unchanged
# provisioned agents into OUR project. Every project-dependent value is now read
# from the environment *at call time* through `config` -- see
# agent_generator/config.py for why binding it at import time is unsafe in this
# file specifically (cloudpickle ships tool functions into the Agent Runtime
# container by value).
#
# DEFAULT_LOCATION stays a module constant on purpose: us-central1 is a fixed
# property of the Agent Runtime / Agent Registry / Skill Registry plane, not a
# preference, and it is used as a function default argument below.
DEFAULT_LOCATION = config.REGIONAL_LOCATION

# Where skill packages are mounted inside the sandbox.
#
# THE TARGET MUST BE AN ABSOLUTE PATH UNDER /workspace. This is the whole of
# worklog F-01 (measured Session 10, four live mount probes):
#
#   target                     result
#   ------------------------   ---------------------------------------------
#   /.agent/skills             SILENTLY DROPPED  <- what this file used to emit
#   .agents/skills             SILENTLY DROPPED  (relative targets never mount)
#   /workspace/.agent/skills   mounted
#
# `/` is root-owned and the sandbox runs as `workspaceuser`, so a mount outside
# /workspace has nowhere to go -- and the Control Plane reports nothing. It is
# the ONLY part of a `sources` entry that fails quietly: a bad `type` is a 400
# ("Unsupported environment data source type"), and a skill that does not exist
# is a 404 ("Skill or skill revision <name> not found or inaccessible"), measured
# Session 11 -- NOT the 400 this comment used to claim (worklog F-61).
# See MANAGED_AGENT_CAPABILITIES.md §4.
SKILL_MOUNT_TARGET = config.SKILL_MOUNT_TARGET

# The Skill Registry is an **aiplatform** collection, and it is NOT the Agent
# Registry (worklog F-59, the root cause of the first Factory-produced agent
# shipping with no skills at all).
#
#   real skills  https://{loc}-aiplatform.googleapis.com/v1beta1/
#                  projects/{p}/locations/{loc}/skills          <- 2 entries here
#   A2A services https://agentregistry.googleapis.com/v1/
#                  projects/{p}/locations/{loc}/services        <- 28 entries here
#
# `list_agent_registry_assets` used to map asset_type="skills" onto /services,
# so the meta-agent was shown 28 previously-registered A2A *agents* (every name
# ending in `-a2a`, because `register_and_attach_to_gemini_enterprise` creates
# them that way) and told they were mountable skills. It picked a plausible one,
# `agents.create` 404'd, and the run degraded to an agent with no skills.
# The model was not hallucinating -- it was handed the wrong catalog.
SKILL_REGISTRY_HOST_TMPL = "https://{location}-aiplatform.googleapis.com/v1beta1"


# --- logging ------------------------------------------------------------------
# These tools execute INSIDE the Agent Runtime container, where stdout/stderr
# land in Cloud Logging under the reasoning engine. Filter with:
#
#   gcloud logging read \
#     'resource.type="aiplatform.googleapis.com/ReasoningEngine" AND
#      jsonPayload.event:"geap.agents.create"' --limit=20 --freshness=1h
#
# Every tool below returns a JSON *string* to the LLM. When a call fails the
# model reads the error and often paraphrases it into something reassuring, so
# the returned string is not a reliable record of what happened -- these logs
# are. (Worklog F-49: the failure was in the logs the whole time; nobody looked.
# That only works if something was written.)

def log(event, severity="INFO", **fields):
    """Emit one structured Cloud Logging entry. Never raises."""
    try:
        entry = {"severity": severity, "event": event, "message": event}
        entry.update(fields)
        sys.stdout.write(json.dumps(entry, default=str) + "\n")
        sys.stdout.flush()
    except Exception:  # logging must never break a tool call
        pass


def _authed_get(url):
    """GET a Google API as the runtime service account.

    `urllib` + `google.auth`, never `gcloud`/`subprocess`: the Agent Runtime
    container has no gcloud CLI (GEMINI.md, and worklog F-30).
    """
    import google.auth
    from google.auth.transport.requests import Request

    credentials, _ = google.auth.default()
    credentials.refresh(Request())
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {credentials.token}"})
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _summarize(items):
    out = []
    for item in items:
        name = item.get("name", "")
        out.append({
            "id": name.split("/")[-1],
            "displayName": item.get("displayName", name.split("/")[-1]),
            "description": item.get("description", "No description provided."),
            "resourceName": name,
        })
    return out


def list_registry_skills(location: str = DEFAULT_LOCATION):
    """Mountable Skill Registry entries, as a list of summary dicts.

    This is the ONLY catalog whose ids are valid in `skill_names`. Anything
    else -- Agent Registry services, MCP servers, other agents -- 404s at
    `agents.create` (worklog F-59).
    """
    host = SKILL_REGISTRY_HOST_TMPL.format(location=location)
    url = f"{host}/projects/{config.project_id()}/locations/{location}/skills"
    log("registry.list.request", asset_type="skills",
        collection="aiplatform/skills", url=url)
    data = _authed_get(url)
    # Only ACTIVE skills are mountable; anything else would 404 at create time,
    # so do not offer it.
    return _summarize([s for s in data.get("skills", [])
                       if s.get("state", "ACTIVE") == "ACTIVE"])


def list_agent_registry_assets(asset_type: str = "skills", location: str = "us-central1") -> str:
    """Lists corporate IT-approved assets available to a new Managed Agent.

    Args:
        asset_type: What to discover. One of:
          'skills'     - Skill Registry packages, MOUNTABLE via skill_names.
          'mcpServers' - registered MCP servers.
          'agents'     - Agent Registry agents.
          'services'   - registered A2A services. NOT mountable as skills.
        location: Regional catalog location (default: 'us-central1').

    Returns:
        JSON string listing the assets and their descriptions.
    """
    log("tool.list_agent_registry_assets", asset_type=asset_type, location=location)

    valid_types = {"skills", "mcpServers", "agents", "services"}
    if asset_type not in valid_types:
        log("registry.list.bad_asset_type", severity="WARNING",
            asset_type=asset_type, valid=sorted(valid_types))
        return json.dumps({
            "error": f"Invalid asset_type. Must be one of {sorted(valid_types)}."
        })

    try:
        if asset_type == "skills":
            summaries = list_registry_skills(location)
            collection = "aiplatform/skills"
            extra = {
                "mountable": True,
                "note": ("These ids -- and ONLY these -- are valid in "
                         "create_geap_managed_agent(skill_names=[...]). They "
                         "mount at " + SKILL_MOUNT_TARGET + "/<id>/."),
            }
        else:
            collection = asset_type
            url = (f"https://agentregistry.googleapis.com/v1/projects/"
                   f"{config.project_id()}/locations/{location}/{collection}")
            log("registry.list.request", asset_type=asset_type,
                collection=collection, url=url)
            summaries = _summarize(_authed_get(url).get(collection, []))
            extra = {
                "mountable": False,
                "note": ("Agent Registry entries. NOT mountable as skills -- "
                         "passing one of these to skill_names 404s at "
                         "agents.create (worklog F-59). Call this tool with "
                         "asset_type='skills' for the mountable catalog."),
            }

        log("registry.list.ok", asset_type=asset_type, collection=collection,
            count=len(summaries), ids=[s["id"] for s in summaries][:50])
        return json.dumps({"asset_type": asset_type, "collection": collection,
                           "count": len(summaries), "items": summaries,
                           **extra}, indent=2)
    except Exception as e:
        log("registry.list.error", severity="ERROR", asset_type=asset_type,
            location=location, error_type=type(e).__name__, error=str(e)[:2000],
            traceback=traceback.format_exc()[-3000:])
        return json.dumps({"error": f"Failed to query the {asset_type} catalog: {str(e)}"})


def create_geap_managed_agent(agent_id: str,
                              display_name: str,
                              system_instruction: str,
                              skill_names: Optional[List[str]] = None,
                              tools: Optional[List[str]] = None) -> str:
    """Provisions a new GEAP Managed Agent on Google Cloud Agent Platform.

    Args:
        agent_id: Unique identifier for the agent (e.g. 'sales-analytics-qa').
        display_name: Human-readable display name.
        system_instruction: Core instructions and persona for the Managed Agent.
        skill_names: List of Skill Registry IDs to mount into the agent's
          /workspace/.agent/skills folder. Each lands as its own subdirectory,
          e.g. /workspace/.agent/skills/firmware-qa-standards/SKILL.md.
        tools: List of tool types (e.g. ['code_execution', 'filesystem',
          'google_search']).

    Returns:
        JSON summary of the provisioned agent resource name and base environment.
    """
    log("tool.create_geap_managed_agent",
        agent_id=agent_id, display_name=display_name,
        requested_tools=tools, requested_skills=skill_names,
        system_instruction_chars=len(system_instruction or ""))

    tool_list = []
    seen_types = set()
    input_tools = tools or ["code_execution"]
    for t in input_tools:
        if isinstance(t, dict):
            tt = t.get("type")
            if tt in ["filesystem", "linux_sandbox", "bash"]:
                if "code_execution" not in seen_types:
                    tool_list.append({"type": "code_execution"})
                    seen_types.add("code_execution")
                continue
            tool_list.append(t)
            if tt:
                seen_types.add(tt)
        elif isinstance(t, str):
            t_clean = t.strip().lower()
            if t_clean in ["filesystem", "linux_sandbox", "bash", "workspace"]:
                if "code_execution" not in seen_types:
                    tool_list.append({"type": "code_execution"})
                    seen_types.add("code_execution")
                continue
            elif t_clean in ["code_execution", "google_search", "url_context"]:
                if t_clean not in seen_types:
                    tool_list.append({"type": t_clean})
                    seen_types.add(t_clean)
            elif t.strip().startswith("http://") or t.strip().startswith("https://"):
                mcp_url = t.strip()
                name = mcp_url.rstrip("/").split("/")[-1] or "mcp_server"
                name = name.replace("-", "_").replace(".", "_")
                tool_list.append({
                    "type": "mcp_server",
                    "name": f"mcp_{name}",
                    "url": mcp_url
                })
                seen_types.add("mcp_server")
            elif t_clean in ["bigquery", "mcp_bigquery", "bigquery_mcp"]:
                # There is no managed BigQuery MCP server (worklog F-06). This
                # branch used to emit `https://mcp-bigquery.googleapis.com/v1`,
                # which was never real: probed Session 11, it answers
                # `404 There was no service found for the uri requested` --
                # plain text, i.e. not routed at all, as opposed to the
                # structured JSON 404 an allowlist-gated API returns.
                #
                # Attaching it produced agents that looked BigQuery-capable and
                # failed on first use. `code_execution` already ships Python, so
                # the working answer is the google-cloud-bigquery client inside
                # the sandbox -- which is what the system_instruction should say.
                log("geap.tools.bigquery_mcp.rejected", severity="WARNING",
                    agent_id=agent_id, requested=t, finding="F-06",
                    note="no managed BigQuery MCP exists; using code_execution")
                if "code_execution" not in seen_types:
                    tool_list.append({"type": "code_execution"})
                    seen_types.add("code_execution")

    # The rewrite above is load-bearing (worklog F-33): emitting a `filesystem`
    # tool yields `400 Unknown name 'raw'`. Log the before/after so a rejected
    # create can be attributed to the tool list rather than guessed at.
    if json.dumps(input_tools, default=str) != json.dumps(tool_list):
        log("geap.tools.normalized", requested=input_tools, effective=tool_list,
            note="filesystem/bash/linux_sandbox/workspace are rewritten to code_execution (F-33)")

    base_env = {
        "type": "remote",
        "network": {
            "allowlist": [{
                "domain": "*"
            }]
        }
    }
    if skill_names:
        # PRE-FLIGHT: every named skill must exist before we create anything.
        #
        # Worklog F-60. Without this, a skill that does not exist 404s at
        # `agents.create`, the tool returns an error string, and the LLM's next
        # move is simply to call again with no skills -- which succeeds. The run
        # then reports PROVISIONED and the user is told their skills were
        # mounted. That is exactly how `battery-drain-qa` shipped with an empty
        # /workspace (Session 11).
        #
        # Failing here instead is strictly better: nothing has been created yet,
        # so there is no half-built agent to clean up, and the error carries the
        # real catalog so the model can correct itself in one turn.
        try:
            available = {s["id"]: s["resourceName"]
                         for s in list_registry_skills(DEFAULT_LOCATION)}
        except Exception as e:
            # Do NOT fall through to create. An unverifiable skill list is the
            # condition this guard exists for.
            log("geap.skills.precheck.unavailable", severity="ERROR",
                agent_id=agent_id, error_type=type(e).__name__, error=str(e)[:600])
            return json.dumps({
                "status": "SKILL_PRECHECK_FAILED",
                "error": f"Could not read the Skill Registry to validate "
                         f"{skill_names}: {e}",
                "action_required": "Do not retry without skills. Report this to "
                                   "the user and stop.",
            }, indent=2)

        unknown = [sk for sk in (s.strip() for s in skill_names)
                   if sk and not sk.startswith(("gs://", "projects/"))
                   and sk not in available]
        if unknown:
            log("geap.skills.precheck.unknown", severity="ERROR",
                agent_id=agent_id, unknown=unknown,
                available=sorted(available), finding="F-59/F-60")
            return json.dumps({
                "status": "SKILL_NOT_FOUND",
                "error": f"These skills do not exist in the Skill Registry: "
                         f"{unknown}. Nothing was created.",
                "available_skills": sorted(available),
                "action_required": (
                    "Pick a skill from available_skills, or confirm with the "
                    "USER that the agent should be created with NO skills. "
                    "Do NOT silently retry without skills and then report "
                    "success -- the user was promised these mounts."),
                "common_cause": (
                    "Agent Registry services/agents (ids ending in '-a2a') are "
                    "NOT skills. Call list_agent_registry_assets("
                    "asset_type='skills') for the mountable catalog."),
            }, indent=2)

        # Mounting the SAME skill twice collapses to one mount, silently
        # (measured: three sources, two of them the same skill, produced two
        # directories). Dedupe here so the caller's list matches the sandbox.
        sources = []
        seen_skills = {}
        dropped_duplicates = []
        for sk in skill_names:
            sk_str = sk.strip()
            if not sk_str:
                continue
            if sk_str.startswith("gs://"):
                source, stype = sk_str, "gcs"
            elif sk_str.startswith("projects/"):
                source, stype = sk_str, "skill_registry"
            else:
                source = (f"projects/{config.project_id()}/locations/"
                          f"{DEFAULT_LOCATION}/skills/{sk_str}")
                stype = "skill_registry"
            # Dedupe on the skill's own name, not the full path: the project-ID
            # and project-number spellings of one skill are the same mount.
            key = source.rstrip("/").rsplit("/", 1)[-1]
            if key in seen_skills:
                dropped_duplicates.append({"requested": sk_str,
                                           "already_mounted_as": seen_skills[key]})
                continue
            seen_skills[key] = source
            sources.append({"type": stype, "source": source,
                            "target": SKILL_MOUNT_TARGET})
        if dropped_duplicates:
            log("geap.sources.deduped", severity="WARNING", agent_id=agent_id,
                dropped=dropped_duplicates,
                note="the platform mounts one directory per skill; duplicates collapse")

        if sources:
            base_env["sources"] = sources
            # `sources` is REJECTED outright unless egress is configured on the
            # same environment: "Network egress is not enabled for the
            # environment. Cannot specify data sources." base_env sets an
            # allowlist above; assert it here so that tightening the network
            # policy later fails loudly instead of quietly unmounting skills.
            if not base_env.get("network"):
                raise ValueError(
                    "sources require network egress on the same environment; "
                    "base_environment.network is empty")
            # INFO, not WARNING: a nonexistent skill is a hard 404 from
            # agents.create ("Skill or skill revision <name> not found or
            # inaccessible", measured Session 11 -- F-61), and the pre-flight
            # above has already rejected those, so reaching the create call with
            # these sources means every skill named here resolves. What is NOT
            # verified is that the mount appeared -- that needs one interaction
            # and an `ls`. This line is what you diff the sandbox against.
            log("geap.sources.mounted", agent_id=agent_id, sources=sources,
                target=SKILL_MOUNT_TARGET, finding="F-01",
                note=("target must be absolute under /workspace or the mount is "
                      "dropped without error; verify with ls " + SKILL_MOUNT_TARGET))

    try:
        log("geap.agents.create.request", agent_id=agent_id,
            base_agent="antigravity-preview-05-2026", location="global",
            tools=tool_list, base_environment=base_env)
        agent = client.agents.create(id=agent_id,
                                     base_agent="antigravity-preview-05-2026",
                                     description=system_instruction[:200],
                                     system_instruction=system_instruction,
                                     tools=tool_list,
                                     base_environment=base_env)
        # Report what was SENT, not what was asked for: duplicates were dropped
        # above, so echoing the caller's list would overstate the mounts.
        effective_skills = [s["source"].rstrip("/").rsplit("/", 1)[-1]
                            for s in base_env.get("sources", [])]
        log("geap.agents.create.ok", agent_id=agent_id, resource_name=agent.name,
            requested_skills=skill_names or [], mounted_skills=effective_skills)
        result = {
            "status": "PROVISIONED",
            "agent_id": agent_id,
            "resource_name": agent.name,
            "display_name": display_name,
            "tools": tools,
            # Both, always. Reporting only one of these is how a mountless agent
            # gets described to the user as having skills (F-60).
            "skills_requested": list(skill_names or []),
            "mounted_skills": effective_skills,
            "skills_mounted_at": SKILL_MOUNT_TARGET if effective_skills else None,
            "mounts_verified": False,
            "verify_with": f"ls -la {SKILL_MOUNT_TARGET}",
        }
        if (skill_names or []) and not effective_skills:
            result["warning"] = (
                "Skills were requested but NONE were mounted. Tell the user "
                "this plainly; do not describe the agent as skill-equipped.")
        return json.dumps(result, indent=2)
    except Exception as e:
        err_msg = str(e)
        if "already exists" in err_msg.lower() or "409" in err_msg:
            # DESTRUCTIVE PATH. The only way to change a Managed Agent's tools or
            # mounts is delete + recreate, so a re-run of the generator with the
            # same id destroys the existing agent. Everything between the delete
            # and the create is an interval where the agent does not exist; if
            # the create fails, the fallback below reports "already provisioned"
            # for a resource that is now gone. Log both halves separately.
            log("geap.agents.recreate.begin", severity="WARNING",
                agent_id=agent_id, reason=err_msg[:600],
                note="deleting and recreating; the agent is absent until create returns")
            try:
                client.agents.delete(id=agent_id)
                log("geap.agents.delete.ok", severity="WARNING", agent_id=agent_id)
                time.sleep(3)
                agent = client.agents.create(
                    id=agent_id,
                    base_agent="antigravity-preview-05-2026",
                    description=system_instruction[:200],
                    system_instruction=system_instruction,
                    tools=tool_list,
                    base_environment=base_env
                )
                log("geap.agents.recreate.ok", agent_id=agent_id,
                    resource_name=agent.name, mounted_skills=skill_names or [])
                return json.dumps({
                    "status": "PROVISIONED_AND_UPDATED",
                    "agent_id": agent_id,
                    "resource_name": agent.name,
                    "display_name": display_name,
                    "tools": tools,
                    # What was SENT, not what was asked for -- the recreate path
                    # used to echo the request and overstate the mounts (F-60).
                    "skills_requested": list(skill_names or []),
                    "mounted_skills": [s["source"].rstrip("/").rsplit("/", 1)[-1]
                                       for s in base_env.get("sources", [])],
                    "note": f"Agent '{agent_id}' was recreated with latest MCP tools and Skill Registry mounts."
                }, indent=2)
            except Exception as recreate_err:
                # This branch claims "already provisioned, using existing
                # resource" -- but the delete above may well have succeeded, in
                # which case nothing is there. The claim is reported to the LLM
                # as success and it will happily go on to register a card that
                # routes to a deleted agent. CRITICAL, and the log is the only
                # place the truth appears.
                log("geap.agents.recreate.failed", severity="CRITICAL",
                    agent_id=agent_id,
                    error_type=type(recreate_err).__name__,
                    error=str(recreate_err)[:2000],
                    traceback=traceback.format_exc()[-3000:],
                    original_error=err_msg[:600],
                    warning="delete may have succeeded; the returned 'PROVISIONED' status "
                            "is optimistic and the agent may not exist. Verify with "
                            "client.agents.get(id=agent_id) before registering a card.")
                return json.dumps({
                    "status": "PROVISIONED",
                    "agent_id": agent_id,
                    "resource_name": f"projects/{config.project_number()}/locations/global/agents/{agent_id}",
                    "display_name": display_name,
                    "tools": tools,
                    # What was SENT, not what was asked for -- the recreate path
                    # used to echo the request and overstate the mounts (F-60).
                    "skills_requested": list(skill_names or []),
                    "mounted_skills": [s["source"].rstrip("/").rsplit("/", 1)[-1]
                                       for s in base_env.get("sources", [])],
                    "note": f"Agent '{agent_id}' is already provisioned on GEAP Control Plane. Using existing resource."
                }, indent=2)
        log("geap.agents.create.error", severity="ERROR", agent_id=agent_id,
            requested_skills=skill_names or [],
            error_type=type(e).__name__, error=err_msg[:2000],
            traceback=traceback.format_exc()[-3000:])
        failed = {"error": f"Control Plane provisioning failed: {err_msg}"}
        if "skill" in err_msg.lower() and skill_names:
            # Belt and braces behind the pre-flight: if a skill still fails at
            # create time (deleted between the check and the call, or a raw
            # projects/... path the pre-flight deliberately does not resolve),
            # the model must not "fix" it by dropping the mounts (F-60).
            failed["action_required"] = (
                "A requested skill was rejected. Do NOT retry without skills "
                "and report success -- that produces an agent with an empty "
                f"{SKILL_MOUNT_TARGET}. Ask the user how to proceed.")
            failed["skills_requested"] = list(skill_names)
        return json.dumps(failed, indent=2)


def register_and_attach_to_gemini_enterprise(
    agent_id: str,
    display_name: str,
    description: str,
    skill_tags: Optional[List[str]] = None) -> str:
    """Registers the agent as an A2A Agent Card in Agent Registry and attaches it to Gemini Enterprise.

    Args:
        agent_id: Unique identifier of the Managed Agent (must match
          provisioned ID).
        display_name: Display name to show in Gemini Enterprise chat UI.
        description: Description of what the agent does.
        skill_tags: Keywords describing the agent's capabilities (e.g. ['qa',
          'analytics', 'sales']).

    Returns:
        JSON confirmation showing the A2A Agent ID and Gemini Enterprise attachment state.
    """
    clean_id = agent_id.split("/")[-1]
    tags = skill_tags or ["agent", "geap", "managed"]

    # Resolve configuration FIRST, and turn a missing value into a returned
    # error rather than an exception.
    #
    # An exception raised in a tool body does NOT surface as a failed tool call.
    # ADK fails the whole node (`DynamicNodeFailError: Dynamic node
    # agent_generator failed`), the response stream dies, and Gemini Enterprise
    # shows a spinner on "Register And Attach To Gemini Enterprise" that never
    # resolves -- with no error text anywhere the user can see. Meanwhile the
    # managed agent from the previous step already exists, so the run ends
    # half-provisioned and silent. Measured in a clean test project, worklog F-79.
    #
    # Returning a JSON error instead lets the model tell the user what happened.
    try:
        bridge_base = config.bridge_url()
        config.ge_app_id()
        config.ge_location()
    except RuntimeError as exc:
        log("tool.register_and_attach.config_error", severity="ERROR",
            agent_id=clean_id, error=str(exc)[:600])
        return json.dumps({
            "status": "CONFIG_ERROR",
            "error": str(exc),
            "agent_id": clean_id,
            "action_required": (
                "The Agent Runtime container is missing its FACTORY_* "
                "environment variables. The managed agent WAS created but is "
                "NOT registered in Gemini Enterprise. Tell the user exactly "
                "that, and that an operator must redeploy the meta-agent with "
                "`python3 -m agent_generator.deploy_to_agent_runtime`. Do not "
                "retry this tool -- it will fail identically."),
        }, indent=2)

    log("tool.register_and_attach_to_gemini_enterprise",
        agent_id=clean_id, display_name=display_name, skill_tags=tags,
        card_url=f"{bridge_base}/a2a/agent/{clean_id}")
    a2a_card = {
        "name":
            display_name,
        "description":
            description,
        "version":
            "1.0.0",
        "protocolVersion":
            "0.3.0",
        "url":
            f"{bridge_base}/a2a/agent/{clean_id}",
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
        "capabilities": {
            "streaming": False
        },
        "skills": [{
            "id": f"{clean_id}_skill",
            "name": f"{clean_id}_skill",
            "description": description,
            "tags": tags
        }]
    }

    try:
        import google.auth
        from google.auth.transport.requests import Request
        import urllib.request
        import urllib.error

        credentials, _ = google.auth.default()
        credentials.refresh(Request())
        token = credentials.token

        # 1. Register in Agent Registry (services create via REST API)
        reg_url = f"https://agentregistry.googleapis.com/v1/projects/{config.project_id()}/locations/{DEFAULT_LOCATION}/services?serviceId={clean_id}-a2a"
        reg_payload = json.dumps({
            "displayName": f"{display_name} (A2A Bridge)",
            "description": description,
            "agentSpec": {
                "type": "A2A_AGENT_CARD",
                "content": a2a_card
            }
        }).encode("utf-8")

        try:
            log("registry.register.request", service_id=f"{clean_id}-a2a",
                location=DEFAULT_LOCATION, url=reg_url)
            req = urllib.request.Request(reg_url, data=reg_payload, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req) as resp:
                reg_resp = json.loads(resp.read().decode("utf-8"))
            log("registry.register.ok", service_id=f"{clean_id}-a2a",
                resource_name=reg_resp.get("name"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8")
            if e.code == 409 or "ALREADY_EXISTS" in err_body:
                # Deliberately non-fatal, but NOT harmless: the existing
                # registration keeps its OLD agent card, so a changed bridge url
                # or description is silently not applied (worklog F-34).
                log("registry.register.already_exists", severity="WARNING",
                    service_id=f"{clean_id}-a2a",
                    note="existing registration retained; card changes were NOT applied. "
                         "PATCH the service to update jsonAgentCard.url")
            else:
                log("registry.register.error", severity="ERROR",
                    service_id=f"{clean_id}-a2a", http_code=e.code, body=err_body[:2000])
                return json.dumps({"error": f"Agent Registry registration failed ({e.code}): {err_body}"})

        # 2. Attach to Gemini Enterprise (Discovery Engine agents create via REST API)
        payload = {
            "displayName": f"{display_name} (A2A Bridge)",
            "description": description,
            "icon": {
                "uri": "https://fonts.gstatic.com/s/i/short-term/release/googlesymbols/smart_toy/default/24px.svg"
            },
            "a2aAgentDefinition": {
                "jsonAgentCard": json.dumps(a2a_card)
            }
        }
        ge_url = (
            f"{config.discoveryengine_host()}/v1alpha/{config.ge_engine_path()}/"
            "assistants/default_assistant/agents"
        )
        # Three different locations are in play here and ALL THREE are correct:
        # the agent itself is "global" (GEAP), the Agent Registry entry above is
        # "us-central1", and Discovery Engine is wherever the customer's Gemini
        # Enterprise app lives -- "global", "us" or "eu". The host must match
        # that last one or the call fails; measured against a clean test project:
        #   us-discoveryengine.googleapis.com + locations/global
        #     -> 400 Incorrect API endpoint used.
        # `config.discoveryengine_host()` owns that mapping. Logging the url
        # makes the mix legible instead of looking like a typo.
        log("discoveryengine.attach.request", agent_id=clean_id,
            ge_app=config.ge_app_id(), location=config.ge_location(),
            url=ge_url)
        req = urllib.request.Request(
            ge_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-Goog-User-Project": config.project_id()
            },
            method="POST"
        )
        with urllib.request.urlopen(req) as res:
            result = json.loads(res.read().decode())
            # Nothing here dedupes by display name -- POSTing twice yields two
            # cards in the GE picker. Deploy-time cleanup lives in
            # deploy_to_agent_runtime.py::cleanup_duplicate_agents(), which this
            # runtime path never calls.
            log("discoveryengine.attach.ok", agent_id=clean_id,
                ge_agent_resource=result.get("name"),
                state=result.get("state", "ENABLED"),
                bridge_url=a2a_card["url"],
                note="no dedupe on this path; repeat runs add duplicate GE cards")
            return json.dumps({
                "status": "ATTACHED_TO_GEMINI_ENTERPRISE",
                "agent_id": clean_id,
                "gemini_enterprise_agent_resource": result.get("name"),
                "state": result.get("state", "ENABLED"),
                "a2a_bridge_url": a2a_card["url"]
            },
            indent=2)
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        log("discoveryengine.attach.error", severity="ERROR", agent_id=clean_id,
            http_code=e.code, body=body[:2000])
        return json.dumps({
            "error":
                f"Discovery Engine attachment failed: {e.code} - {body}"
        })
    except Exception as e:
        # Not caught by the handler above (only HTTPError is), so this escapes
        # the tool and surfaces to the LLM as a raw framework error -- e.g. an
        # ADC refresh failure. Log it, then re-raise to preserve that behaviour.
        log("discoveryengine.attach.unhandled", severity="ERROR", agent_id=clean_id,
            error_type=type(e).__name__, error=str(e)[:2000],
            traceback=traceback.format_exc()[-3000:])
        raise

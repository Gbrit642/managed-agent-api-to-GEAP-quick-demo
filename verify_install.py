#!/usr/bin/env python3
"""End-to-end install gate: create -> mount -> persist.

Run by install.sh as the last step, or on its own:

    python3 verify_install.py            # verify, then delete the probe agent
    python3 verify_install.py --keep     # leave the probe agent in place

SCOPE (owner's call, Session 14): **creating a basic managed agent is the bar.**
`/workspace` persistence is explicitly out of scope for now, so the two-turn
persistence check was removed. It is a small, self-contained addition if that
changes -- see "RESTORING THE PERSISTENCE CHECK" at the bottom of this file.

WHAT IT PROVES
--------------
1. **create**  -- a GEAP Managed Agent can be provisioned in this project at all
                  (control plane reachable, base_agent accepted, IAM sufficient),
                  and it answers a turn through the A2A bridge. This is the gate:
                  a failure here fails the install.
2. **mount**   -- whether `ls /workspace/.agent/skills` lists the skill.
                  **Reported, not enforced.** Kept because it is free -- the turn
                  has to run anyway -- and because a missing mount is otherwise
                  invisible: a bad mount target is discarded with NO error
                  (worklog F-01), so `agents.create` returns 200 and the agent
                  ships with an empty skills directory and a cheerful reply.
                  That is exactly how `battery-drain-qa` shipped broken in
                  Session 11. It warns rather than fails because skills live
                  under /workspace, which is currently out of scope.

WHY THE RETRIES ARE NOT DEFENSIVE PADDING
-----------------------------------------
Freshly granted IAM takes minutes to reach the GEAP Data Plane. Until it does,
interactions fail with `404 Requested entity was not found` -- which reads like
a wrong resource name rather than "not yet". Separately, `agents.create` returns
an *operation*, and the agent is briefly un-addressable afterwards with
`400 Resource setup is in progress`. Both are transient and both would make a
correct install report failure. Worklog F-76.
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import uuid

from agent_generator import config
from agent_generator.tools import create_geap_managed_agent, list_registry_skills

PROBE_AGENT_ID = "install-verify-probe"
PROBE_TOKEN = "FACTORY-PERSIST-OK"
PROBE_FILE = "/workspace/probe.txt"

# Transient conditions, verbatim substrings from the API. Anything not listed
# here is a real failure and is raised immediately -- a blanket retry would turn
# a genuine misconfiguration into a ten-minute hang ending in the same error.
TRANSIENT = (
    "resource setup is in progress",
    "requested entity was not found",
    "not_found",
)

# MEASURED on a genuinely cold project: the
# first successful turn came on attempt 10, after **525 seconds of cumulative
# backoff** — roughly nine minutes between granting IAM and the GEAP Data Plane
# honouring it. The sequence is diagnostic:
#
#   attempts 1-2   400 Resource setup is in progress   <- agent still provisioning
#   attempts 3-9   404 Requested entity was not found  <- IAM propagating
#   attempt 10     success
#
# The shape change from 400 to 404 marks the handover between the two waits.
#
# The old schedule totalled 655s against a 900s budget — it passed with well
# under half the margin it appeared to have, on a project that was not
# especially slow. Widened rather than left at "it worked once."
TOTAL_BUDGET_SECONDS = 1800
BACKOFF = (10, 20, 30, 45, 60, 60, 90, 90, 120, 120, 120, 150, 150, 180, 180)


def _log(msg):
    print(f"    {msg}", flush=True)


def _post(url, payload, timeout):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode("utf-8"))


def send_turn(session_id, index, text, timeout=900):
    """One A2A turn. Returns the agent's text, or raises on a JSON-RPC error."""
    payload = {
        "jsonrpc": "2.0", "id": index, "method": "message/send",
        "params": {"message": {
            "role": "user",
            "messageId": uuid.uuid4().hex,
            "parts": [{"kind": "text", "text": text}],
            "contextId": session_id,
        }},
    }
    url = f"{config.bridge_url()}/a2a/agent/{PROBE_AGENT_ID}/message"
    body = _post(url, payload, timeout)
    if "error" in body:
        raise RuntimeError(body["error"].get("message", json.dumps(body["error"])))
    parts = (body.get("result") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts)


def turn_with_retry(session_id, index, text):
    """A turn, retried only while the platform reports a transient condition."""
    started = time.time()
    for attempt, wait in enumerate(BACKOFF, start=1):
        try:
            return send_turn(session_id, index, text)
        except Exception as exc:
            message = str(exc).lower()
            transient = any(marker in message for marker in TRANSIENT)
            elapsed = time.time() - started
            if not transient:
                raise
            if elapsed + wait > TOTAL_BUDGET_SECONDS:
                raise RuntimeError(
                    f"still transient after {elapsed:.0f}s: {exc}") from exc
            _log(f"transient ({attempt}), waiting {wait}s -- {str(exc)[:110]}")
            time.sleep(wait)
    raise RuntimeError("retry budget exhausted")


def pick_skill():
    """Any ACTIVE skill in this project's registry. Content is irrelevant here --
    the probe checks that a mount *appears*, not what is in it."""
    skills = list_registry_skills(config.REGIONAL_LOCATION)
    if not skills:
        raise RuntimeError(
            "No skills in the Skill Registry. Run `python3 upload_skills.py` "
            "first -- with none, the mount half of this gate proves nothing.")
    return skills[0]["id"]


def delete_probe_agent():
    import google.auth
    import google.auth.transport.requests
    creds, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(google.auth.transport.requests.Request())
    url = (f"https://aiplatform.googleapis.com/v1beta1/projects/"
           f"{config.project_number()}/locations/{config.GEAP_LOCATION}"
           f"/agents/{PROBE_AGENT_ID}")
    req = urllib.request.Request(url, method="DELETE", headers={
        "Authorization": f"Bearer {creds.token}",
        "x-goog-user-project": config.project_id(),
    })
    try:
        with urllib.request.urlopen(req, timeout=120):
            _log(f"probe agent {PROBE_AGENT_ID} deleted")
    except urllib.error.HTTPError as exc:
        _log(f"could not delete probe agent ({exc.code}); remove it by hand")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep", action="store_true",
                        help="leave the probe agent in place for inspection")
    args = parser.parse_args()

    skill_id = pick_skill()
    _log(f"using skill '{skill_id}' from the registry")

    # --- 1. create -----------------------------------------------------------
    result = json.loads(create_geap_managed_agent(
        agent_id=PROBE_AGENT_ID,
        display_name="Install Verification Probe",
        system_instruction=(
            "### 1. Persona & Primary Mission\n"
            "You verify a fresh Factory install. Run exactly what you are asked.\n\n"
            "### 2. Persistent /workspace Filesystem Policy\n"
            "Write files only under /workspace/.\n\n"
            "### 3. Corporate IT Skill Compliance\n"
            "Skills are mounted read-only under /workspace/.agent/skills/.\n\n"
            "### 4. Output Formatting\n"
            "Reply with the raw command output and nothing else."
        ),
        skill_names=[skill_id],
        tools=["code_execution"],
    ))
    if result.get("status") != "PROVISIONED":
        print(json.dumps(result, indent=2)[:2000])
        raise SystemExit("FAILED at step 1 (create): see the payload above")
    _log(f"created {result.get('agent_id')}")

    session = "install-verify-" + uuid.uuid4().hex[:8]

    # --- 2. the agent answers a turn -----------------------------------------
    # This is the gate. If the bridge cannot get a reply out of a freshly
    # created agent, the install is not usable, whatever else succeeded.
    reply = turn_with_retry(session, 1, (
        "Run this shell command and show its raw output verbatim in a code "
        "block: ls -la /workspace/.agent/skills"
    ))
    if not reply.strip():
        raise SystemExit(
            "FAILED: the agent was created but returned an empty reply. "
            "Check the bridge logs: "
            "gcloud logging read 'resource.labels.service_name="
            "\"qa-agent-a2a-bridge\"' --limit=20 --freshness=10m")
    _log("agent responded through the A2A bridge")

    # --- 3. skill mount (reported, not enforced) -----------------------------
    # The `ls` output is inspected, never the model's summary of it -- an agent
    # whose mount was silently dropped still answers confidently.
    if skill_id in reply:
        _log(f"skill mount present: {skill_id} in /workspace/.agent/skills")
    else:
        _log(f"NOTE: '{skill_id}' was NOT found in /workspace/.agent/skills.")
        _log("      The agent works; its skills did not mount (worklog F-01).")
        _log("      Out of scope for now -- not failing the install.")

    if not args.keep:
        delete_probe_agent()

    print("\n    Factory verified: a managed agent was created and answered.\n")


if __name__ == "__main__":
    sys.exit(main())

# RESTORING THE PERSISTENCE CHECK
# -------------------------------
# Removed in Session 14 because /workspace is out of scope for now. It was
# measured working before removal, so this is a
# descope, not a known failure. To bring it back, add a second turn after the
# mount check:
#
#     reply = turn_with_retry(session, 2, (
#         f"Run exactly: cat {PROBE_FILE} . Show the raw output verbatim. "
#         f"Do NOT recreate the file. If it does not exist, reply exactly MISSING."))
#     if PROBE_TOKEN not in reply:
#         raise SystemExit("FAILED: /workspace did not persist across turns.")
#
# and append to turn 1's prompt: f"Then run: echo {PROBE_TOKEN} > {PROBE_FILE}"
#
# Two traps if you do. (1) The model will happily REGENERATE a missing file and
# report success, so turn 2 must forbid recreation explicitly and the raw output
# must be checked. (2) Persistence depends on `environment_id` being carried
# between turns by the session store -- if it regresses, look there first, not
# at the sandbox.

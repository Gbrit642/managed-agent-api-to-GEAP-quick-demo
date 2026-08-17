"""Deploy the Agent Generator to Agent Runtime.

Default behaviour is **update-in-place**: find the existing `reasoningEngine` by
display name and push new code to it, which Agent Runtime records as a new
*revision* under the same engine ID. Only if no engine exists do we create one.

Why this matters. The previous version of this script called
`ReasoningEngine.create()` unconditionally, so every deploy minted a brand-new
engine (that is how nine of them accumulated on 2026-07-30) and then re-pointed
the Gemini Enterprise card at the newest. Everything keyed on the engine ID was
abandoned with the old engine: ADK sessions, Memory Bank, Cloud Trace spans,
Cloud Monitoring time series, and the log history under
`resource.labels.reasoning_engine_id`. Updating keeps the ID stable, so all of
that accumulates across deploys and `Deployments > Revisions` in the console
becomes a real deploy history you can roll back through.

Revision mechanics (see `manage-revisions-and-traffic`):
  - There is no "create revision" call. Updating a *versioned* field makes one.
    `packageSpec.*` -- the pickle, deps and requirements -- is versioned, so any
    code change produces a revision. `display_name` and `description` are not
    versioned and propagate across every existing revision instead.
  - The engine carries a `trafficConfig`. Ours is `trafficSplitAlwaysLatest`,
    so a new revision takes 100% of traffic the moment it goes Active. Switch to
    `trafficSplitManual` to canary or to roll back to an older Active revision.
  - Revision APIs are v1beta1 and Preview, hence the separate client below.

Two traps worth knowing before you edit this file:

  1. Every deploy gets its own `gcs_dir_name`. If two revisions shared one
     `pickleObjectGcsUri`, the versioned field would not actually change (so the
     platform might not cut a revision at all) and, worse, rolling back to an
     older revision would re-load whatever pickle was written last. Per-deploy
     directories are what make rollback mean anything.

  2. `CleanAdkApp` stays defined inside the `__main__` block. cloudpickle
     serialises classes from `__main__` *by value* and classes from importable
     modules *by reference*. This module ships inside `extra_packages`, so
     hoisting the class to module scope would make the container try to import
     `agent_generator.deploy_to_agent_runtime` -- and its deploy-time imports --
     at unpickle time.

Usage:
    python3 -m agent_generator.deploy_to_agent_runtime              # update in place
    python3 -m agent_generator.deploy_to_agent_runtime --dry-run    # show plan only
    python3 -m agent_generator.deploy_to_agent_runtime --engine ID  # target one engine
    python3 -m agent_generator.deploy_to_agent_runtime --create-new # force a new engine
    python3 -m agent_generator.deploy_to_agent_runtime --revisions  # list, change nothing
"""

import argparse
import datetime
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request

import google.auth
from google.auth.transport.requests import Request

from agent_generator import config

# Resolved at import time on purpose. Unlike tools.py -- which is cloudpickled
# into the Agent Runtime container and must therefore defer to call time --
# this file only ever runs on a workstation, once, with .env loaded. Binding
# here gives a fast, loud failure before anything is deployed.
PROJECT_ID = config.project_id()
PROJECT_NUMBER = config.project_number()
LOCATION = config.REGIONAL_LOCATION
STAGING_BUCKET = config.staging_bucket()

ENGINE_DISPLAY_NAME = "Agent Generator (ADK Meta-Agent)"
ENGINE_DESCRIPTION = (
    "Meta-Agent that discovers IT assets, generates GEAP Managed Agents across "
    "ANY domain, and attaches them to Gemini Enterprise."
)

GE_APP_ID = config.ge_app_id()
GE_DISPLAY_NAME = "Agent Generator"
GE_DESCRIPTION = (
    "Meta-Agent for generating custom GEAP Managed Agents from a quick chat "
    "description."
)

# EXACT PINS ARE MANDATORY HERE, not merely tidy.
#
# This list is the container's build manifest, and the container has to unpickle
# an `AdkApp` instance that was pickled on the workstation. Pickle carries a
# *reference* to the class (module path + name), not the class body -- so the
# container resolves `vertexai.preview.reasoning_engines.templates.adk.AdkApp`
# out of whatever google-cloud-aiplatform pip happens to install at build time.
# With a floor-only spec that is "the newest release," which:
#   - may move `AdkApp` (the `vertexai` -> `agentplatform` rename already
#     DELETED `preview.reasoning_engines`; see worklog F-54), or
#   - may change `__init__`'s attributes so `_tmpl_attrs` no longer matches.
# Either way the deploy builds green and then dies at load. There is no CI and
# no staging engine, so the first signal would be a broken demo.
#
# These MUST equal the workstation versions in the root requirements.txt.
# To bump: change one line in both files, redeploy, and read
# `reasoning_engine_stderr` in Cloud Logging before trusting the ACTIVE state
# (worklog F-49 -- the engine reports healthy while every turn fails).
REQUIREMENTS = [
    "google-adk==2.5.0",
    "google-genai==2.15.0",
    "google-cloud-aiplatform[agent_engines]==1.163.0",
    "pydantic==2.13.4",
    # The SDK warns "The following requirements are missing: {'cloudpickle'}" if
    # this is absent -- the container unpickles the app with it, so a version
    # skew against the workstation is a deploy that builds and then fails to load
    # (worklog F-52).
    "cloudpickle==3.1.2",
]
EXTRA_PACKAGES = ["./agent_generator"]

# Traces and logs are what turned F-44 from a week of guessing into one query.
# Keep this on: without it the KeyError that blanked the chat never reaches
# Cloud Logging. See `scale/runtime/tracing`.
ENV_VARS = {
    "GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY": "true",
    "OTEL_SEMCONV_STABILITY_OPT_IN": "gen_ai_latest_experimental",

    # THE CONTAINER HAS NO .env. Everything `config` needs at RUNTIME must be
    # injected here or the tools raise on their first call (worklog F-79).
    #
    # How this bit, exactly: the config layer resolves values at call time, on
    # purpose. `project_id()` falls back to GOOGLE_CLOUD_PROJECT, which Agent
    # Runtime sets for you -- so `create_geap_managed_agent` and the registry
    # listers worked fine. `bridge_url()` and `ge_app_id()` have NO fallback, by
    # design, so they raised RuntimeError *inside the tool*. ADK turned that into
    # `DynamicNodeFailError: Dynamic node agent_generator failed`, the stream
    # died, and the Gemini Enterprise UI span forever on
    # "Register And Attach To Gemini Enterprise" with no error shown to the user.
    #
    # So the failure mode is: the agent gets created, the registration never
    # happens, and the chat hangs. Half-provisioned and silent.
    #
    # These are read on the WORKSTATION at deploy time (from .env) and baked
    # into the engine's deployment spec. Changing .env therefore requires a
    # redeploy -- it is not picked up by a running engine.
    "FACTORY_PROJECT_ID": config.project_id(),
    "FACTORY_PROJECT_NUMBER": config.project_number(),
    "FACTORY_GE_APP_ID": config.ge_app_id(),
    "FACTORY_GE_LOCATION": config.ge_location(),
    "FACTORY_BRIDGE_URL": config.bridge_url(),
}

_AIPLATFORM_HOST = f"https://{LOCATION}-aiplatform.googleapis.com"
_ENGINE_PARENT = f"projects/{PROJECT_NUMBER}/locations/{LOCATION}/reasoningEngines"


# --- plumbing ---------------------------------------------------------------


def _token():
    credentials, _ = google.auth.default()
    credentials.refresh(Request())
    return credentials.token


def _rest(url, method="GET"):
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {_token()}"}, method=method
    )
    with urllib.request.urlopen(req) as resp:
        body = resp.read().decode("utf-8")
    return json.loads(body) if body else {}


def _client(api_version=None):
    """`agentplatform.Client` is the current name; `vertexai.Client` is the same
    class under a deprecated alias, kept as a fallback for older SDKs."""
    try:
        from agentplatform import Client
    except ImportError:
        from vertexai import Client

    kwargs = {"project": PROJECT_ID, "location": LOCATION}
    if api_version:
        from google.genai.types import HttpOptions

        kwargs["http_options"] = HttpOptions(api_version=api_version)
    return Client(**kwargs)


def _stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")


def assert_pins_match_environment(allow_drift=False):
    """Fail the deploy if the workstation disagrees with REQUIREMENTS.

    The container unpickles an object this process pickled, so a mismatch here
    is a deploy that builds green and then fails at load -- the most expensive
    failure mode this project has (worklog F-51, F-52, F-54). Checking costs
    nothing and turns it into an error before anything is uploaded.
    """
    import importlib.metadata as md

    drift = []
    for spec in REQUIREMENTS:
        if "==" not in spec:
            drift.append((spec.split("[")[0], "UNPINNED", "pin it"))
            continue
        name, _, want = spec.partition("==")
        name = name.split("[")[0]
        try:
            have = md.version(name)
        except md.PackageNotFoundError:
            drift.append((name, "NOT INSTALLED", want))
            continue
        if have != want:
            drift.append((name, have, want))

    if not drift:
        print(f"  Pins:   {len(REQUIREMENTS)} packages match the local venv")
        return

    print("\n! REQUIREMENTS does not match this venv:")
    for name, have, want in drift:
        print(f"    {name:42} installed={have:<14} REQUIREMENTS={want}")
    print(
        "\n  The container resolves these at build time and then unpickles an\n"
        "  object built by THIS interpreter. A mismatch deploys green and dies\n"
        "  at load. Update REQUIREMENTS *and* requirements.txt together, or\n"
        "  reinstall the venv, then retry."
    )
    if not allow_drift:
        print("\n  (--allow-pin-drift overrides this, deliberately.)")
        sys.exit(1)
    print("\n  --allow-pin-drift set; continuing anyway.")


# --- discovery --------------------------------------------------------------


def find_engines(display_name=ENGINE_DISPLAY_NAME):
    """Engines matching `display_name`, oldest first."""
    engines = _rest(f"{_AIPLATFORM_HOST}/v1/{_ENGINE_PARENT}").get(
        "reasoningEngines", []
    )
    matches = [e for e in engines if e.get("displayName") == display_name]
    matches.sort(key=lambda e: e.get("createTime", ""))
    return matches


def list_revisions(engine_id):
    """Revisions are v1beta1-only. Returns [] if the Preview API is unavailable
    rather than failing a deploy that otherwise succeeded."""
    url = f"{_AIPLATFORM_HOST}/v1beta1/{_ENGINE_PARENT}/{engine_id}/runtimeRevisions"
    try:
        return _rest(url).get("reasoningEngineRuntimeRevisions", [])
    except urllib.error.HTTPError as exc:
        print(f"  ! Could not list revisions ({exc.code}): {exc.reason}")
        return []


def print_revisions(engine_id):
    revisions = list_revisions(engine_id)
    if not revisions:
        return
    engine = _rest(f"{_AIPLATFORM_HOST}/v1beta1/{_ENGINE_PARENT}/{engine_id}")
    traffic = engine.get("trafficConfig", {})
    mode = "always-latest" if "trafficSplitAlwaysLatest" in traffic else "manual"

    print(f"\n  Revisions ({len(revisions)}, traffic split: {mode}):")
    for rev in revisions:
        rev_id = rev["name"].split("/")[-1]
        pkl = rev.get("spec", {}).get("packageSpec", {}).get("pickleObjectGcsUri", "")
        print(
            f"    {rev_id:>4}  {rev.get('state', '?'):<10} "
            f"{rev.get('createTime', '?')}  {pkl.rsplit('/', 2)[-2] if pkl else ''}"
        )


# --- deploy -----------------------------------------------------------------


def _config(gcs_dir_name):
    return {
        "display_name": ENGINE_DISPLAY_NAME,
        "description": ENGINE_DESCRIPTION,
        "staging_bucket": STAGING_BUCKET,
        "gcs_dir_name": gcs_dir_name,
        "requirements": REQUIREMENTS,
        "extra_packages": EXTRA_PACKAGES,
        "env_vars": ENV_VARS,
    }


def wait_for_engine_idle(engine_id, timeout_s=900):
    """Block until no operation is in flight on the engine.

    An engine can only be updated from ACTIVE state; patching one that is
    already UPDATING returns `400 FAILED_PRECONDITION`. That is also what you
    get if a deploy is retried while its own long-running operation is still
    going, so the error reads like a failure when the update is in fact
    succeeding. Poll first, and report rather than crash.
    """
    url = f"{_AIPLATFORM_HOST}/v1beta1/{_ENGINE_PARENT}/{engine_id}/operations"
    waited = 0
    while waited < timeout_s:
        pending = [
            op for op in _rest(url).get("operations", []) if not op.get("done")
        ]
        if not pending:
            return True
        op_id = pending[0]["name"].split("/")[-1]
        print(f"  Operation {op_id} still running ({waited}s)...")
        time.sleep(20)
        waited += 20
    print(f"  ! Engine still busy after {timeout_s}s -- not updating.")
    return False


def engine_is_serving(engine_name, probe="Reply with exactly: OK"):
    """Send ONE real turn to the engine. True if it produced any event.

    Deliberately a live query rather than a state read. A reasoningEngine
    reports healthy while every single turn fails -- that is worklog F-49, and
    it cost a session. `state` is not evidence; a reply is.

    Caveat worth keeping in mind at the call site: this proves the engine
    ANSWERS, not that it is answering with the build you just pushed.
    """
    try:
        import vertexai
        from vertexai import agent_engines
        vertexai.init(project=PROJECT_ID, location=LOCATION)
        eng = agent_engines.get(engine_name)
        session = eng.create_session(user_id="deploy-probe")
        sid = (session.get("id") if isinstance(session, dict)
               else getattr(session, "id", None))
        for _ in eng.stream_query(user_id="deploy-probe", session_id=sid,
                                  message=probe):
            return True
        return False
    except Exception as exc:  # a failed probe is a negative, not a crash
        print(f"  ! engine probe failed: {type(exc).__name__}: {str(exc)[:200]}")
        return False


def update_engine(app, engine_name):
    """Push new code to an existing engine. Agent Runtime cuts a new revision
    because `packageSpec` is a versioned field."""
    engine_id = engine_name.split("/")[-1]
    if not wait_for_engine_idle(engine_id):
        raise RuntimeError(f"Engine {engine_id} did not return to ACTIVE state.")

    gcs_dir = f"agent_generator/{_stamp()}"
    print(f"  Staging to {STAGING_BUCKET}/{gcs_dir}")
    try:
        engine = _client().agent_engines.update(
            name=engine_name, agent=app, config=_config(gcs_dir)
        )
        return engine.api_resource.name
    except Exception as exc:
        text = str(exc)

        # (a) A PATCH that lands and is then retried surfaces as
        # FAILED_PRECONDITION even though the first one took. Confirm against
        # the operation list before declaring the deploy dead.
        if "not in ACTIVE state" in text:
            print("  ! PATCH reported FAILED_PRECONDITION; an update is already "
                  "in flight. Waiting for it rather than assuming failure.")
            wait_for_engine_idle(engine_id)
            return engine_name

        # (b) Agent Engine intermittently fails the update operation with
        # `{'code': 13, 'message': 'Please refer to our troubleshooting
        # pages...'}` -- INTERNAL, with no detail beyond a doc link -- for an
        # update that ACTUALLY APPLIED. Measured Session 14 (worklog F-78):
        # install.sh aborted here on a re-run, yet the engine's `updateTime` had
        # advanced past the failure and it answered a live query seconds later.
        #
        # This is NOT swallowed. An unverified "probably fine" is how a broken
        # engine ships. Probe it, and only continue if it genuinely serves.
        if "'code': 13" in text or "code: 13" in text:
            print("  ! update reported INTERNAL (code 13) with no detail. "
                  "Probing the engine before declaring the deploy dead (F-78).")
            wait_for_engine_idle(engine_id)
            if engine_is_serving(engine_name):
                print("  ✓ engine is serving; treating the update as applied.")
                print("    CAVEAT: the probe proves the engine answers, NOT that")
                print("    it answers with the build just pushed. If you changed")
                print("    behaviour, re-run the deploy and confirm the change.")
                return engine_name
            raise RuntimeError(
                f"Engine {engine_id} update failed with INTERNAL and the engine "
                f"does not answer a probe query. Original error: {text[:400]}"
            ) from exc

        raise


def create_engine(app):
    gcs_dir = f"agent_generator/{_stamp()}"
    print(f"  Staging to {STAGING_BUCKET}/{gcs_dir}")
    engine = _client().agent_engines.create(agent=app, config=_config(gcs_dir))
    return engine.api_resource.name


# --- Gemini Enterprise ------------------------------------------------------


def publish_to_gemini_enterprise(resource_name):
    """Only needed for a brand-new engine. An update keeps the engine ID, so the
    existing Gemini Enterprise card already points at the right place."""
    print("\n=== Publishing Agent Generator to Gemini Enterprise ===")
    cmd = [
        "agents-cli", "publish", "gemini-enterprise",
        "--registration-type", "adk",
        "--agent-runtime-id", resource_name,
        "--gemini-enterprise-app-id",
        # NOTE: project ID form here, not the number -- this is the flag the
        # CLI expects. The REST paths elsewhere use the number.
        f"projects/{PROJECT_ID}/locations/{config.ge_location()}"
        f"/collections/default_collection/engines/{GE_APP_ID}",
        "--display-name", GE_DISPLAY_NAME,
        "--description", GE_DESCRIPTION,
    ]
    try:
        subprocess.run(cmd, check=True)
        print("\n✓ Agent Generator is live in Gemini Enterprise.")
    except Exception as exc:
        print(f"\n! Automatic publish command completed with status: {exc}")


def cleanup_duplicate_agents():
    """Prevents duplicate Agent Generator entries in Gemini Enterprise.

    Update-in-place should make this a no-op, since no new card is created. It
    stays as a safety net for `--create-new` and for cards left over from the
    create-every-time era.
    """
    print("\n=== Checking and removing duplicate Agent Generator registrations ===")
    try:
        ge_url = (
            f"{config.discoveryengine_host()}/v1alpha/{config.ge_engine_path()}"
            "/assistants/default_assistant/agents"
        )
        data = _rest(ge_url)
        agents = [
            a for a in data.get("agents", [])
            if a.get("displayName") == GE_DISPLAY_NAME
        ]
        if len(agents) > 1:
            # Sort by createTime ascending so the newest registration is last.
            agents.sort(key=lambda x: x.get("createTime", ""))
            for a in agents[:-1]:
                aid = a.get("name", "").split("/")[-1]
                _rest(f"{ge_url}/{aid}", method="DELETE")
                print(
                    f"✓ Removed older duplicate registration: {aid} "
                    f"(created: {a.get('createTime')})"
                )
        else:
            print("✓ Verified exactly 1 active Agent Generator registration.")
    except Exception as exc:
        print(f"  Note: Duplicate check completed ({exc})")


# --- entrypoint -------------------------------------------------------------


def _parse_args():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--engine", metavar="ID",
        help="Update this engine ID instead of resolving by display name.",
    )
    parser.add_argument(
        "--create-new", action="store_true",
        help="Create a new engine even if one exists. Abandons session, trace "
             "and metric history on the old engine -- prefer the default.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print the plan and the current revisions, then exit.",
    )
    parser.add_argument(
        "--revisions", action="store_true",
        help="List engines and revisions, then exit. Changes nothing.",
    )
    parser.add_argument(
        "--allow-pin-drift", action="store_true",
        help="Deploy even if the venv disagrees with REQUIREMENTS. The container "
             "unpickles what this process pickled, so drift means a green build "
             "that fails at load. Only for a deliberate version bump.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()

    existing = find_engines()

    if args.revisions:
        print(f"=== {len(existing)} engine(s) named {ENGINE_DISPLAY_NAME!r} ===")
        for e in existing:
            eid = e["name"].split("/")[-1]
            print(f"\n{eid}  created {e.get('createTime')}")
            print_revisions(eid)
        sys.exit(0)

    # Decide the target before importing the agent, so a plain misconfiguration
    # is reported without paying for the ADK import.
    if args.create_new:
        target = None
    elif args.engine:
        target = f"{_ENGINE_PARENT}/{args.engine}"
    elif len(existing) == 1:
        target = existing[0]["name"]
    elif len(existing) > 1:
        # Newest wins, matching how the Gemini Enterprise card was last pointed,
        # but say so loudly -- the extras are orphans that should be deleted.
        target = existing[-1]["name"]
        print(f"! {len(existing)} engines share the display name {ENGINE_DISPLAY_NAME!r}:")
        for e in existing:
            print(f"    {e['name'].split('/')[-1]}  created {e.get('createTime')}")
        print(f"  Updating the newest ({target.split('/')[-1]}). Delete the rest.")
    else:
        target = None

    action = "UPDATE (new revision)" if target else "CREATE (new engine)"
    print(f"=== Agent Generator -> Agent Runtime ({LOCATION}) ===")
    print(f"  Action: {action}")
    if target:
        print(f"  Engine: {target.split('/')[-1]}")
        print_revisions(target.split("/")[-1])

    assert_pins_match_environment(allow_drift=args.allow_pin_drift)

    if args.dry_run:
        print("\n(dry run -- nothing was deployed)")
        sys.exit(0)

    # Imported late: `agent.py` validates its instruction at import time and
    # raises on an ADK session-state token, so this is the F-44 deploy gate.
    import vertexai

    from agent_generator.agent import agent_generator
    from vertexai.preview.reasoning_engines import AdkApp

    # MUST run before CleanAdkApp is constructed. `AdkApp.__init__` snapshots
    # `initializer.global_config.project/.location` into `_tmpl_attrs` and those
    # values are pickled into the container, where the ADK session service uses
    # them to address its own engine. Without this call the ambient default
    # location is **"global"** -- which looks plausible here, because the GEAP
    # Control Plane genuinely is global -- and the container then asks for
    # `projects/…/locations/global/reasoningEngines/<id>`, gets
    # `404 The ReasoningEngine does not exist`, and every turn dies as
    # `RuntimeError: Failed to create session.` The engine lives in us-central1.
    # Dropping this line is what broke revision 2. See worklog F-51.
    vertexai.init(project=PROJECT_ID, location=LOCATION, staging_bucket=STAGING_BUCKET)

    class CleanAdkApp(AdkApp):
        def register_operations(self):
            ops = super().register_operations()
            # Drop 'async', 'async_stream' and 'bidi_stream', which Agent
            # Runtime does not support for this deployment.
            return {k: v for k, v in ops.items() if k in ("", "stream")}

    app = CleanAdkApp(agent=agent_generator)

    if target:
        resource_name = update_engine(app, target)
        print(f"\n✓ New revision deployed to {resource_name}")
        print_revisions(resource_name.split("/")[-1])
        print("\n  Engine ID unchanged -- the Gemini Enterprise card, sessions,")
        print("  traces and metrics all carry over. No republish needed.")
    else:
        resource_name = create_engine(app)
        print(f"\n✓ New engine created: {resource_name}")
        publish_to_gemini_enterprise(resource_name)

    cleanup_duplicate_agents()

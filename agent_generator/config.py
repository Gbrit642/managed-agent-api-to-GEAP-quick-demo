"""Deployment identity, resolved from the environment at call time.

WHY THIS MODULE EXISTS
----------------------
The Factory is meant to be deployed into someone else's GCP project. Every
value below used to be a literal in `tools.py` / `deploy_to_agent_runtime.py`
naming one specific project, so a colleague running the code unchanged would
provision agents into *that* project and then wonder why nothing appeared in
theirs.

TWO RULES, BOTH LOAD-BEARING
----------------------------
1. **No default names a real project.** A missing variable raises with a
   message telling you which one. A hardcoded fallback would turn a
   config mistake into a silent cross-project write -- the single worst failure
   this layer can have.

2. **Read through the functions; never bind a value at import time.**
   `agent_generator/` ships into the Agent Runtime container via
   `extra_packages`, and the tool functions are cloudpickled from the
   workstation. A module-level `PROJECT = os.environ[...]` evaluated during
   deploy can travel inside the pickle and beat the container's own
   environment. Calling `project_id()` inside the tool body cannot.

WHAT IS **NOT** CONFIGURABLE
----------------------------
Locations are per-plane facts, not preferences (see ARCHITECTURE.md §2). Three
of the four are fixed and live here as constants so nobody "tidies" them into
a single variable:

    GEAP Control/Data plane .... global      always, no exceptions
    Agent Runtime / Registry ... us-central1 (Skill Registry + Cloud Run too)
    Session BigQuery ........... US
    Gemini Enterprise .......... global | us | eu   <- the ONLY variable one

The GE location is variable because it is chosen when the customer creates
their Gemini Enterprise app, and it is not ours to pick.
"""

import os


def _load_dotenv_once() -> None:
    """Populate os.environ from a repo-root .env, without overriding real env.

    Deliberately hand-rolled rather than pulling in python-dotenv: this module
    is shipped into the Agent Runtime container via `extra_packages`, and every
    dependency added here has to be pinned in the deploy REQUIREMENTS list too
    or the container fails to import it.

    Real environment variables always win, so `install.sh` exporting values (or
    Cloud Run / Agent Runtime injecting them) beats a stale .env on disk. In the
    container there is no .env at all and this is a no-op.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, ".env")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv_once()


# --- fixed per-plane locations (NOT configuration) ---------------------------

# GEAP Control Plane. `agents.create`, `interactions.create`, environments.
# Regionalising this yields confusing 400s (Control Plane is always "global").
GEAP_LOCATION = "global"

# Agent Runtime (reasoningEngines), Agent Registry, Skill Registry, Cloud Run.
REGIONAL_LOCATION = "us-central1"

# BigQuery session store dataset location.
BQ_LOCATION = "US"

# Where skill packages mount inside the sandbox. Absolute, under /workspace,
# or the mount is discarded with no error (worklog F-01).
SKILL_MOUNT_TARGET = "/workspace/.agent/skills"


# --- helpers -----------------------------------------------------------------


def _require(*names: str) -> str:
    """First non-empty environment variable among `names`, or a loud failure.

    Deliberately raises instead of returning a default. See rule 1 above.
    """
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    primary = names[0]
    raise RuntimeError(
        f"Required configuration {primary} is not set "
        f"(accepted: {', '.join(names)}). "
        "Populate .env and re-run install.sh, or export it before running "
        "this script directly. There is no default: a default would silently "
        "target the project this code was written in."
    )


# --- identity ----------------------------------------------------------------


def project_id() -> str:
    """The GCP project ID, e.g. `acme-agents-prod`."""
    return _require("FACTORY_PROJECT_ID", "GOOGLE_CLOUD_PROJECT")


def project_number() -> str:
    """The numeric project number, e.g. `123456789012`.

    Resource names must use the NUMBER, not the ID -- the ID form 404s when
    Gemini Enterprise routes to the agent.
    """
    return _require("FACTORY_PROJECT_NUMBER")


# --- Gemini Enterprise -------------------------------------------------------


def ge_location() -> str:
    """`global`, `us`, or `eu` -- wherever the customer's GE app was created."""
    value = _require("FACTORY_GE_LOCATION").lower()
    if value not in ("global", "us", "eu"):
        raise RuntimeError(
            f"FACTORY_GE_LOCATION={value!r} is not a Gemini Enterprise "
            "location. Valid values are: global, us, eu."
        )
    return value


def ge_app_id() -> str:
    """The GE engine ID, e.g. `gemini-enterprise-acme_1234567890123`."""
    return _require("FACTORY_GE_APP_ID")


def discoveryengine_host() -> str:
    """The Discovery Engine host that serves this GE location.

    MEASURED: calling the `us-` host with
    `locations/global` returns

        400 Incorrect API endpoint used. The current endpoint can only serve
        traffic from "us" region, but got "global" region from the API request.

    so this mapping is enforced server-side and cannot be papered over.
    `global` uses the bare host -- there is no `global-` prefix.
    """
    location = ge_location()
    if location == "global":
        return "https://discoveryengine.googleapis.com"
    return f"https://{location}-discoveryengine.googleapis.com"


def ge_engine_path() -> str:
    """Full GE engine resource path, project NUMBER form."""
    return (
        f"projects/{project_number()}/locations/{ge_location()}"
        f"/collections/default_collection/engines/{ge_app_id()}"
    )


# --- derived resources -------------------------------------------------------


def bridge_url() -> str:
    """Base URL of the deployed A2A bridge on Cloud Run.

    Chicken-and-egg: the A2A cards this code writes need the URL, but the URL
    does not exist until Cloud Run has deployed. install.sh therefore deploys
    the bridge first and exports this before the meta-agent deploy.
    """
    return _require("FACTORY_BRIDGE_URL").rstrip("/")


def staging_bucket() -> str:
    """GCS bucket backing the Agent Runtime deploy. Derived, not configured."""
    return f"gs://{project_id()}-reasoning-staging"


def skill_registry_host() -> str:
    """Skill Registry is an **aiplatform** collection, regional (worklog F-59).

    Not the Agent Registry -- that holds A2A service cards, which are not
    mountable.
    """
    return f"https://{REGIONAL_LOCATION}-aiplatform.googleapis.com/v1beta1"

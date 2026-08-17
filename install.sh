#!/usr/bin/env bash
#
# Managed Agent Factory -- one-shot installer.
#
# ASSUMED STARTING POINT, and nothing more:
#   * a GCP project with billing enabled
#   * a Gemini Enterprise app already created in it
#   * you are authenticated: `gcloud auth login && gcloud auth application-default login`
#
# This script does NOT inspect the project to decide what to do. It creates
# everything, unconditionally and idempotently. Re-running it is safe.
#
# Every command below was executed against genuinely clean projects (27 and 29
# enabled APIs, one service account each). Several steps exist ONLY because a
# live run failed first -- see the FAILURE MODES section at the bottom before
# deleting anything that looks redundant.
#
# Usage:
#   cp .env.example .env && $EDITOR .env     # fill in 2 values
#   ./install.sh
#   ./install.sh --skip-verify               # skip the end-to-end gate

set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

SKIP_VERIFY=0
CHECK_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --skip-verify) SKIP_VERIFY=1 ;;
    --check)       CHECK_ONLY=1 ;;
    -h|--help)
      sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) printf 'Unknown option: %s (try --help)\n' "$arg" >&2; exit 2 ;;
  esac
done

# --- output helpers -----------------------------------------------------------

step()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
ok()    { printf '    \033[32mok\033[0m   %s\n' "$*"; }
warn()  { printf '    \033[33mwarn\033[0m %s\n' "$*"; }
die()   { printf '\n\033[31mFAILED: %s\033[0m\n' "$*" >&2; exit 1; }

trap 'die "aborted at line $LINENO"' ERR

# --- 0a. preflight ------------------------------------------------------------
#
# Check the toolchain before touching the project. Every one of these failed for
# nobody on the machine this was written on and would fail for a colleague, which
# is the entire point of the exercise.

step "Preflight"

command -v gcloud >/dev/null 2>&1 || die \
  "gcloud not found. Install the Google Cloud CLI: https://cloud.google.com/sdk/docs/install"
command -v curl >/dev/null 2>&1 || die "curl not found."
ok "gcloud, curl"

ACCOUNT="$(gcloud config get-value account 2>/dev/null || true)"
[[ -n "$ACCOUNT" && "$ACCOUNT" != "(unset)" ]] || die \
  "Not logged in. Run: gcloud auth login"
ok "authenticated as $ACCOUNT"

# The Python SDKs use Application Default Credentials, which are SEPARATE from
# `gcloud auth login`. Having one and not the other is the classic half-set-up
# state: gcloud commands succeed and every Python step fails.
gcloud auth application-default print-access-token >/dev/null 2>&1 || die \
  "No Application Default Credentials. Run: gcloud auth application-default login
     (this is separate from 'gcloud auth login' -- the Python steps need both)"
ok "application-default credentials present"

# --- 0b. python environment ----------------------------------------------------
#
# A dedicated venv, always. The pins in requirements.txt are verified on Python
# 3.12, and -- more importantly -- `AdkApp` is PICKLED on this machine and
# unpickled inside the Agent Runtime container, so the workstation and the
# container must resolve the same SDK versions. Installing into whatever
# `python3` happens to be is how that skews (worklog F-52).

step "Preparing the Python environment"

# Pick the interpreter BEFORE creating the venv. `python3` on a modern machine is
# often newer than the pinned SDKs support -- the authoring workstation had 3.14
# while the pins are verified on 3.12 -- so an installer that just runs
# `python3 -m venv` builds an unusable venv and then refuses it. Search for a
# supported version instead of making the user go find one.
py_version() { "$1" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null; }
py_supported() { case "$(py_version "$1")" in 3.10|3.11|3.12|3.13) return 0;; *) return 1;; esac; }

BOOTSTRAP_PY=""
if [[ -n "${PYTHON:-}" ]]; then
  # An explicit choice is honoured even if unsupported -- but say so.
  command -v "$PYTHON" >/dev/null 2>&1 || die "PYTHON=$PYTHON not found."
  BOOTSTRAP_PY="$PYTHON"
  py_supported "$BOOTSTRAP_PY" || warn "PYTHON=$PYTHON is $(py_version "$PYTHON"); pins are verified on 3.12"
else
  # Prefer 3.12 (the verified version), then adjacent releases, then bare python3.
  for cand in python3.12 python3.11 python3.13 python3.10 python3; do
    command -v "$cand" >/dev/null 2>&1 || continue
    if py_supported "$cand"; then BOOTSTRAP_PY="$cand"; break; fi
  done
  [[ -n "$BOOTSTRAP_PY" ]] || die \
    "No supported Python found (need 3.10-3.13; 3.12 is the verified version).
     'python3' here is $(py_version python3 || echo unknown).
     Install Python 3.12 and re-run, or point at one explicitly:
       PYTHON=/path/to/python3.12 ./install.sh"
fi
ok "interpreter: $BOOTSTRAP_PY ($(py_version "$BOOTSTRAP_PY"))"

# Recreate the venv if it exists but runs an unsupported version -- otherwise a
# venv left over from an earlier attempt silently wins.
if [[ -x "$ROOT/.venv/bin/python" ]] && ! py_supported "$ROOT/.venv/bin/python"; then
  warn "existing .venv is python $(py_version "$ROOT/.venv/bin/python"); recreating"
  rm -rf "$ROOT/.venv"
fi

if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
  "$BOOTSTRAP_PY" -m venv "$ROOT/.venv" || die "Could not create $ROOT/.venv"
  ok "created .venv"
else
  ok ".venv exists"
fi

PY="$ROOT/.venv/bin/python"
# Put the venv first so `agents-cli` resolves to the pinned one, not a stray
# global install from a different version.
export PATH="$ROOT/.venv/bin:$PATH"

PYVER="$(py_version "$PY")"
[[ "$PYVER" == "3.12" ]] || warn "python $PYVER -- pins are verified on 3.12; continuing"
ok "python $PYVER"

"$PY" -m pip install --quiet --upgrade pip >/dev/null 2>&1 || true

# `--extra-index-url pypi.org` is not belt-and-braces, it is required on any
# machine with a corporate pip config. Measured on the authoring workstation:
# /Library/Application Support/pip/pip.conf sets a global index-url pointing at
# a private Artifact Registry, and pip then reports
#   ERROR: Could not find a version that satisfies google-agents-cli==1.0.0
#          (from versions: none)
# even though the package is on public PyPI. `pip config list` shows nothing --
# only `pip config debug` reveals the machine-wide file, so this is invisible
# unless you go looking (worklog F-82).
#
# EXTRA, not a replacement: an organisation that mirrors PyPI internally keeps
# working, and one that simply has an unrelated private index also works.
# Override wholesale with PIP_INDEX_URL if your org blocks pypi.org.
"$PY" -m pip install --quiet --extra-index-url https://pypi.org/simple \
  -r "$ROOT/requirements.txt" \
  || die "pip install failed.
     If your organisation blocks pypi.org, point pip at your mirror:
       PIP_INDEX_URL=https://<your-mirror>/simple ./install.sh
     The packages needed from PyPI are listed in requirements.txt."
ok "dependencies installed"

# agents-cli is a console script from google-agents-cli; the publish step shells
# out to the binary, not the module, so verify the entry point actually landed.
command -v agents-cli >/dev/null 2>&1 || die \
  "agents-cli not on PATH after install. Expected at $ROOT/.venv/bin/agents-cli"
ok "agents-cli $(agents-cli --version 2>&1 | tail -1)"

# --- 0c. configuration ---------------------------------------------------------

step "Reading .env"
[[ -f .env ]] || die "No .env. Run: cp .env.example .env  and fill in the two values."
set -a; . ./.env; set +a

[[ -n "${FACTORY_PROJECT_ID:-}"   ]] || die "FACTORY_PROJECT_ID is empty in .env"
[[ -n "${FACTORY_GE_APP_ID:-}"    ]] || die "FACTORY_GE_APP_ID is empty in .env"
[[ -n "${FACTORY_GE_LOCATION:-}"  ]] || die "FACTORY_GE_LOCATION is empty in .env (global | us | eu)"

case "$FACTORY_GE_LOCATION" in
  global|us|eu) ;;
  *) die "FACTORY_GE_LOCATION='$FACTORY_GE_LOCATION' must be one of: global, us, eu" ;;
esac

PROJECT="$FACTORY_PROJECT_ID"

# Locations are per-plane facts, not preferences. Do not "align" these.
#   GEAP Control/Data plane .... global
#   Runtime/Registry/Skills/Run  us-central1
#   BigQuery session store ..... US
#   Gemini Enterprise .......... from .env (global | us | eu)
REGION="us-central1"

# Derived, so the colleague never has to look up a 12-digit number. Resource
# names need the NUMBER -- the project-ID form 404s when GE routes to an agent.
step "Deriving project number"
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
[[ -n "$PROJECT_NUMBER" ]] || die "Could not read the project number for $PROJECT. Wrong project id, or no access?"
export FACTORY_PROJECT_NUMBER="$PROJECT_NUMBER"
ok "$PROJECT -> $PROJECT_NUMBER"

COMPUTE_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
RE_SA="service-${PROJECT_NUMBER}@gcp-sa-aiplatform-re.iam.gserviceaccount.com"
BRIDGE_SERVICE="qa-agent-a2a-bridge"
STAGING_BUCKET="gs://${PROJECT}-reasoning-staging"

# Confirm the Gemini Enterprise app really exists, at the location claimed, on
# the endpoint that serves that location. Getting this wrong is otherwise only
# discovered at the very last step, after ~20 minutes of provisioning, as
# `400 Incorrect API endpoint used` (worklog F-74).
case "$FACTORY_GE_LOCATION" in
  global) DE_HOST="https://discoveryengine.googleapis.com" ;;
  *)      DE_HOST="https://${FACTORY_GE_LOCATION}-discoveryengine.googleapis.com" ;;
esac
GE_PATH="projects/${PROJECT_NUMBER}/locations/${FACTORY_GE_LOCATION}/collections/default_collection/engines/${FACTORY_GE_APP_ID}"

# The ADC "quota project" is what Google client libraries bill API calls against,
# and it is INDEPENDENT of the project you are deploying into. A stale one is
# invisible until it bites: calls succeed if that other project happens to have
# the API enabled, and fail with `403 SERVICE_DISABLED` naming a consumer project
# you never mentioned if it does not. Found pointing at an unrelated project on
# the authoring workstation while deploying here (worklog F-83).
step "Checking ADC quota project"
ADC_FILE="${HOME}/.config/gcloud/application_default_credentials.json"
QUOTA="$("$PY" -c "
import json,sys
try: print(json.load(open('$ADC_FILE')).get('quota_project_id') or '')
except Exception: print('')
" 2>/dev/null)"
if [[ "$QUOTA" == "$PROJECT" ]]; then
  ok "quota project = $PROJECT"
elif [[ -z "$QUOTA" ]]; then
  warn "no ADC quota project set. If Python steps fail with 403 SERVICE_DISABLED, run:"
  warn "  gcloud auth application-default set-quota-project $PROJECT"
else
  warn "ADC quota project is '$QUOTA', not '$PROJECT'."
  warn "API calls will be billed/quota-checked against '$QUOTA', which can succeed"
  warn "or fail depending on what THAT project has enabled. To align it:"
  warn "  gcloud auth application-default set-quota-project $PROJECT"
fi

step "Checking the Gemini Enterprise app"
GE_CODE="$(curl -s -o /dev/null -w '%{http_code}' \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H "x-goog-user-project: ${PROJECT}" "${DE_HOST}/v1alpha/${GE_PATH}")"
case "$GE_CODE" in
  200) ok "found at ${FACTORY_GE_LOCATION} via ${DE_HOST#https://}" ;;
  400) die "The Gemini Enterprise endpoint rejected location '${FACTORY_GE_LOCATION}'.
     FACTORY_GE_LOCATION does not match where your app actually lives.
     Check the app's console URL and set global, us, or eu accordingly." ;;
  403) die "Permission denied reading the Gemini Enterprise app.
     $ACCOUNT needs access to ${PROJECT}." ;;
  404) die "No Gemini Enterprise app '${FACTORY_GE_APP_ID}' at location
     '${FACTORY_GE_LOCATION}' in ${PROJECT}.

     Check FACTORY_GE_LOCATION *before* FACTORY_GE_APP_ID. A wrong location
     usually lands here, not on a 400: each location has its own endpoint, and
     asking the 'us' endpoint for a 'us' app that does not exist is a perfectly
     valid request with no result. Only a location/endpoint MISMATCH gives 400.
     Verified: this exact 404 is what a global app looks like when you say 'us'.

     The location is in your app's console URL:
       .../gemini-enterprise/locations/<THIS>/engines/${FACTORY_GE_APP_ID}" ;;
  *)   die "Unexpected HTTP ${GE_CODE} reading the Gemini Enterprise app." ;;
esac

if [[ "$CHECK_ONLY" == "1" ]]; then
  printf '\n\033[1;32mPreflight passed.\033[0m Nothing was created.\n'
  printf '  project           %s (%s)\n' "$PROJECT" "$PROJECT_NUMBER"
  printf '  Gemini Enterprise %s @ %s\n' "$FACTORY_GE_APP_ID" "$FACTORY_GE_LOCATION"
  printf '\nRun ./install.sh to provision.\n\n'
  exit 0
fi

# --- 1. APIs ------------------------------------------------------------------

step "Enabling APIs (unconditional; idempotent)"
gcloud services enable \
  aiplatform.googleapis.com \
  agentregistry.googleapis.com \
  discoveryengine.googleapis.com \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  iam.googleapis.com \
  cloudresourcemanager.googleapis.com \
  bigquery.googleapis.com \
  storage.googleapis.com \
  --project="$PROJECT"
ok "10 APIs enabled"

# --- 2. service identities ----------------------------------------------------

# Enabling aiplatform does NOT create its service agent. Without this the IAM
# grants below fail with "service account does not exist" (worklog F-75b).
step "Creating the AI Platform service identity"
gcloud beta services identity create \
  --service=aiplatform.googleapis.com --project="$PROJECT" >/dev/null
ok "service-${PROJECT_NUMBER}@gcp-sa-aiplatform.iam.gserviceaccount.com"

# --- 3. IAM, phase 1 ----------------------------------------------------------

# NOTE the split. `gcp-sa-aiplatform-re` -- the Reasoning Engine agent, a
# DIFFERENT identity -- does not exist until the first engine does, so its
# grants are phase 2, after the deploy (worklog F-75c).
grant() {  # grant <member> <role>
  gcloud projects add-iam-policy-binding "$PROJECT" \
    --member="$1" --role="$2" --condition=None --quiet >/dev/null
}

step "Granting IAM to the runtime service account"
for ROLE in \
  roles/agentregistry.admin \
  roles/discoveryengine.admin \
  roles/discoveryengine.agentAdmin \
  roles/aiplatform.user \
  roles/bigquery.jobUser \
  roles/storage.objectAdmin \
  roles/logging.logWriter \
  roles/cloudbuild.builds.builder \
  roles/artifactregistry.writer \
  roles/run.admin \
  roles/iam.serviceAccountUser
do
  grant "serviceAccount:${COMPUTE_SA}" "$ROLE"
  ok "$ROLE"
done
# cloudbuild.builds.builder + artifactregistry.writer are the two that a clean
# project is missing; without them `gcloud run deploy --source` dies with
# "denied: Permission 'artifactregistry.repositories.uploadArtifacts'" after
# burning ten push retries (worklog F-75a).

# --- 4. storage ---------------------------------------------------------------

step "Creating the Agent Runtime staging bucket"
if gcloud storage buckets describe "$STAGING_BUCKET" --project="$PROJECT" >/dev/null 2>&1; then
  ok "$STAGING_BUCKET (exists)"
else
  gcloud storage buckets create "$STAGING_BUCKET" \
    --project="$PROJECT" --location="$REGION" --uniform-bucket-level-access >/dev/null
  ok "$STAGING_BUCKET"
fi

# --- 5. session store ---------------------------------------------------------

step "Creating the BigQuery session store"
BQ_PROJECT="$PROJECT" "$PY" -m a2a_bridge.setup_session_table
"$PY" - "$PROJECT" "$COMPUTE_SA" <<'PY'
import sys
from google.cloud import bigquery
project, sa = sys.argv[1], sys.argv[2]
client = bigquery.Client(project=project)
ds = client.get_dataset(f"{project}.managed_agent_ops")
entries = list(ds.access_entries)
if not any(e.entity_id == sa and e.role == "WRITER" for e in entries):
    entries.append(bigquery.AccessEntry("WRITER", "userByEmail", sa))
    ds.access_entries = entries
    client.update_dataset(ds, ["access_entries"])
    print("    ok   dataset WRITER granted to", sa)
else:
    print("    ok   dataset WRITER already granted")
PY

# --- 6. skills ----------------------------------------------------------------

step "Publishing seed skills to the Skill Registry"
"$PY" upload_skills.py

# --- 7. the A2A bridge --------------------------------------------------------

# Bootstrap ordering: the bridge serves A2A cards that contain its own URL, but
# Cloud Run cannot tell a container its own address. The URL is deterministic
# ({service}-{project-number}.{region}.run.app), so it is PREDICTED here, passed
# on the first deploy, and then PROBED. If the prediction is wrong the script
# falls back to the reported URL and redeploys -- rather than trusting either
# blindly. Measured: `status.url` reports the *legacy* hostname
# ({service}-{hash}-uc.a.run.app); both serve, but they are not the same string.
step "Deploying the A2A bridge to Cloud Run"
PREDICTED_URL="https://${BRIDGE_SERVICE}-${PROJECT_NUMBER}.${REGION}.run.app"

deploy_bridge() {  # deploy_bridge <bridge-url>
  gcloud run deploy "$BRIDGE_SERVICE" \
    --project="$PROJECT" --region="$REGION" --source=./a2a_bridge \
    --allow-unauthenticated --min-instances=0 --max-instances=3 --quiet \
    --set-env-vars="GOOGLE_CLOUD_PROJECT=${PROJECT},FACTORY_PROJECT_NUMBER=${PROJECT_NUMBER},FACTORY_BRIDGE_URL=$1" \
    >/dev/null
}

deploy_bridge "$PREDICTED_URL"

if curl -sf -o /dev/null --max-time 60 "${PREDICTED_URL}/healthz"; then
  BRIDGE_URL="$PREDICTED_URL"
  ok "$BRIDGE_URL (predicted URL confirmed)"
else
  BRIDGE_URL="$(gcloud run services describe "$BRIDGE_SERVICE" \
    --project="$PROJECT" --region="$REGION" --format='value(status.url)')"
  warn "predicted URL did not answer; using reported $BRIDGE_URL and redeploying"
  deploy_bridge "$BRIDGE_URL"
fi

export FACTORY_BRIDGE_URL="$BRIDGE_URL"

# Persist it: the meta-agent deploy below and any later re-run both need it.
if grep -q '^FACTORY_BRIDGE_URL=' .env; then
  # BSD sed (macOS) needs the empty -i argument; GNU sed accepts it too.
  sed -i.bak "s|^FACTORY_BRIDGE_URL=.*|FACTORY_BRIDGE_URL=${BRIDGE_URL}|" .env && rm -f .env.bak
else
  printf 'FACTORY_BRIDGE_URL=%s\n' "$BRIDGE_URL" >> .env
fi
ok "written to .env"

# The session store fails OPEN: a bridge that cannot reach BigQuery starts
# happily, logs backend=memory, and drops every session on the next cold start.
# That is worklog F-10 unfixed behind a green deploy, so it is checked, not assumed.
step "Verifying the session store bound to BigQuery (F-10)"
sleep 15
BACKEND="$(gcloud logging read \
  "resource.labels.service_name=\"${BRIDGE_SERVICE}\" AND jsonPayload.event=\"session_store.init\"" \
  --project="$PROJECT" --limit=1 --freshness=15m --format='value(jsonPayload.backend)' 2>/dev/null || true)"
if [[ "$BACKEND" == "bigquery" ]]; then
  ok "backend=bigquery"
else
  warn "backend='${BACKEND:-unknown}' -- expected 'bigquery'. F-10 may be live; check that"
  warn "google-cloud-bigquery is in a2a_bridge/requirements.txt (Cloud Run builds from THAT file)."
fi

# --- 8. the meta-agent --------------------------------------------------------

step "Deploying the Agent Generator to Agent Runtime and publishing to Gemini Enterprise"
"$PY" -m agent_generator.deploy_to_agent_runtime

# --- 9. IAM, phase 2 ----------------------------------------------------------

# Only reachable now: this identity is created by the platform when the first
# reasoningEngine appears, which step 8 just did.
step "Granting IAM to the Reasoning Engine service agent"
for ROLE in \
  roles/agentregistry.admin \
  roles/discoveryengine.admin \
  roles/discoveryengine.agentAdmin \
  roles/aiplatform.user
do
  grant "serviceAccount:${RE_SA}" "$ROLE"
  ok "$ROLE"
done

# --- 10. verification gate ------------------------------------------------------

if [[ "$SKIP_VERIFY" == "1" ]]; then
  step "Skipping verification (--skip-verify)"
else
  # Retries are mandatory, not defensive padding. Freshly granted IAM takes
  # minutes to reach the GEAP Data Plane, and until it does the API answers
  # `404 Requested entity was not found` -- which reads like a wrong resource
  # name, not like "wait". Worklog F-76.
  step "Verifying the Factory can create a working managed agent"
  "$PY" verify_install.py
fi

# --- done ---------------------------------------------------------------------

cat <<EOF

$(printf '\033[1;32mInstall complete.\033[0m')

  Project          $PROJECT ($PROJECT_NUMBER)
  Gemini Enterprise $FACTORY_GE_APP_ID  (location: $FACTORY_GE_LOCATION)
  A2A bridge       $BRIDGE_URL
  Session store    ${PROJECT}.managed_agent_ops.agent_sessions

Open Gemini Enterprise and talk to @Agent Generator to create your first agent.

EOF

# --- FAILURE MODES worth knowing ----------------------------------------------
#
# "denied: Permission 'artifactregistry.repositories.uploadArtifacts'"
#     The compute SA is missing roles/cloudbuild.builds.builder. Step 3 grants
#     it; if you see this, IAM had not propagated. Re-run the script.
#
# "404 Requested entity was not found" from a turn, while `agents.get` is 200
#     IAM propagation to the GEAP Data Plane, NOT a wrong resource name. This
#     surface substitutes 404 for 403. Wait a few minutes and retry.
#
# "400 Resource setup is in progress"
#     `agents.create` returns an operation; the agent is not addressable for a
#     little while afterwards. Expected, transient.
#
# "400 Incorrect API endpoint used"
#     FACTORY_GE_LOCATION does not match where the GE app actually lives.
#
# session_store.init backend=memory
#     google-cloud-bigquery missing from a2a_bridge/requirements.txt, or the
#     runtime SA lacks BigQuery roles. Sessions will not survive a cold start.

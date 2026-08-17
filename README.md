# Managed Agent Factory — quick demo installation

> **You are on the `quick-demo-installation` branch. This is the right one.**
> It is a pruned, self-contained copy: the installer, the meta-agent, the bridge,
> and nothing else. `main` is the development project — audit logs, demo scripts,
> IoT sample data — and is **not** installable.
>
> This README is self-contained. You should not need any other file.

Install an **agent factory** into your own GCP project. Afterwards, anyone in your
Gemini Enterprise can describe an agent in plain language, approve the plan, and get
a working agent they can talk to straight away — no code, no deployment.

```
you, in Gemini Enterprise chat
   │  "Create an agent that reviews contracts and flags risky clauses."
   ▼
@Agent Generator  ──────►  proposes a config, waits for your approval
   │
   ├─► provisions a Managed Agent   (Ubuntu sandbox, persistent /workspace)
   ├─► mounts your corporate skills from the Skill Registry
   └─► registers it back into Gemini Enterprise
   ▼
@Contract Summariser (A2A Bridge)   ← appears in the agent selector, ready to use
```

---

## 1. Before you start

You need **two** things in place. The installer creates everything else.

| | |
| :-- | :-- |
| A **GCP project** with **billing enabled** | the installer will not enable billing for you |
| A **Gemini Enterprise app** already created in it | create it in the console first if you have none |

On your machine: `gcloud`, `curl`, and **Python 3.12** (3.10–3.13 work; 3.12 is what
this is verified on). The installer builds its own virtualenv — don't make one.

Your account needs to enable APIs and grant IAM in the project — `roles/owner` on a
sandbox project is the simplest way.

### Find your two values

Open your Gemini Enterprise app in the console and read them off the URL:

```
https://console.cloud.google.com/gemini-enterprise/locations/GLOBAL/engines/GEMINI-ENTERPRISE-ACME_1234567890123/...
                                                    ▲                        ▲
                                          FACTORY_GE_LOCATION        FACTORY_GE_APP_ID
```

`FACTORY_GE_LOCATION` is one of `global`, `us`, or `eu`. **Get it right** — each
location is served by a different API endpoint, and the wrong one usually reports
*"app not found"* rather than *"wrong location"*, which sends you hunting the wrong
problem. `./install.sh --check` catches it in seconds.

---

## 2. Install

```bash
gcloud auth login
gcloud auth application-default login    # separate from the line above; both are needed

cp .env.example .env
$EDITOR .env                             # fill in the three values below

./install.sh --check                     # validates everything, creates nothing
./install.sh                             # ~25 minutes
```

`.env` — you fill in the top three, the installer writes the rest:

```bash
FACTORY_PROJECT_ID=your-project-id
FACTORY_GE_APP_ID=gemini-enterprise-acme_1234567890123
FACTORY_GE_LOCATION=global

FACTORY_PROJECT_NUMBER=                  # derived — leave blank
FACTORY_BRIDGE_URL=                      # derived — leave blank
```

**Always run `--check` first.** It verifies your toolchain, both sets of credentials,
and that the Gemini Enterprise app really exists where you said — in about ten
seconds, before anything is created.

### What to expect while it runs

Roughly 25 minutes, and **most of it is Google building containers**. Long silent
stretches are normal — it is not stuck.

| Phase | Roughly | What you'll see |
| :-- | :-- | :-- |
| Preflight, venv, dependencies | 1–2 min | steady output |
| APIs, IAM, bucket, BigQuery, skills | 2 min | one line each |
| **Building the A2A bridge** | **~7 min** | `Building Container...` then a long pause |
| **Building the meta-agent** | **~8 min** | almost no output |
| Verification | 2–10 min | `transient (n), waiting…` — see below |

The `transient (n), waiting 60s` lines during verification are **expected on a fresh
project**. Newly granted IAM takes several minutes to reach the agent platform, and
until it does the API answers `404`. The installer retries for up to 30 minutes; on a
brand-new project this typically clears after about 9 minutes.

Re-running `./install.sh` is safe at any time. It creates everything unconditionally
and does not inspect your project to decide what to do.

---

## 3. Try it

The installer finishes by creating a throwaway agent, checking it answers, and
deleting it. If that passed, you're done. Re-run that check any time:

```bash
.venv/bin/python verify_install.py
```

Then open Gemini Enterprise, pick **@Agent Generator** from the agent selector, and
ask for something:

> Create an agent called "Contract Summariser" that reads contracts and produces a
> risk summary. Mount the `analysis-integrity` and `structured-reporting` skills.

It proposes a configuration and waits. Approve it, and the new agent appears in the
selector as **@Contract Summariser (A2A Bridge)**.

**Give a new agent a minute or two before chatting to it.** Creation returns
immediately but provisioning continues in the background; the first message can
return *"Resource setup is in progress"* or a 404. Retry.

### The seed skills

Three domain-neutral skills are published for you, and generated agents can mount
any of them:

| Skill | What it enforces |
| :-- | :-- |
| `workspace-persistence` | use the persistent `/workspace`; never silently regenerate a missing file |
| `analysis-integrity` | compute figures, don't estimate them; label measured vs inferred |
| `structured-reporting` | lead with the finding; tables for comparison, prose for reasoning |

Add your own by dropping `seed_skills/<skill-id>/SKILL.md` and running
`.venv/bin/python upload_skills.py`. IDs must not begin with `gcp-` — that prefix is
reserved by Google.

---

## 4. ⚠️ Security — read before using this with real data

**The A2A bridge is deployed publicly, with no authentication.** `install.sh` runs
`gcloud run deploy --allow-unauthenticated`, and the bridge performs no token check.
This is a deliberate simplification to keep the install to one command.

What it means in practice:

- Anyone who can reach the URL can send messages to **any managed agent in your
  project** — using your quota, and an agent that can execute code.
- **The URL is not a secret.** It is
  `qa-agent-a2a-bridge-{PROJECT_NUMBER}.us-central1.run.app`, and project numbers are
  not confidential.
- Generated agents are created with unrestricted outbound network access.

**Use a sandbox project. Do not put confidential data through it.**

To close it: remove `--allow-unauthenticated` from `install.sh` and grant
`roles/run.invoker` only to the principals that need it. Gemini Enterprise must then
authenticate to the bridge — **that path is not verified here**, so allow time to
test it rather than assuming a one-line change.

---

## 5. If something goes wrong

**Read the logs, not the chat reply.** When a tool call fails, the model often
paraphrases the error into something reassuring. The logs are the record:

```bash
# the meta-agent: tool calls, agent provisioning
gcloud logging read 'resource.type="aiplatform.googleapis.com/ReasoningEngine"' \
  --project=YOUR_PROJECT --limit=30 --freshness=15m

# the bridge: every message sent to a generated agent
gcloud logging read 'resource.labels.service_name="qa-agent-a2a-bridge"' \
  --project=YOUR_PROJECT --limit=30 --freshness=15m
```

### Looks broken, isn't

| Symptom | Reality |
| :-- | :-- |
| `transient (n), waiting…` during install | IAM propagating. Expected on a new project. |
| A new agent returns `404` or *"Resource setup is in progress"* | Still provisioning. Wait a minute, retry. |
| **Add agent → Agent Registry** shows "No agents found" | That console browser needs an Agent Gateway, which this installer deliberately does not create. Your agents are attached directly and appear in the selector regardless — you never need that dialog. |
| Long silence during install | Container builds. See the timing table. |

### Actually broken

| Symptom | Cause and fix |
| :-- | :-- |
| `pip` cannot find `google-agents-cli` | Your machine has a pip config pointing at a private index. `pip config debug` shows it — note `pip config list` does **not**. Use `PIP_INDEX_URL=<your-mirror> ./install.sh`. |
| `400 Incorrect API endpoint used` | `FACTORY_GE_LOCATION` doesn't match where your app lives. |
| `No Gemini Enterprise app … not found` | Check the **location** before the app id — a wrong location gives this exact error. |
| `denied: … artifactregistry … uploadArtifacts` | IAM hadn't propagated when the build ran. Re-run `./install.sh`. |
| Bridge logs say `session_store.init backend=memory` | Conversations will be lost when Cloud Run scales to zero. Re-run the installer; if it persists, the runtime service account is missing its BigQuery roles. |
| Chat hangs on a tool, with no error | An exception inside a tool kills the response stream instead of failing the tool. Check the meta-agent logs for `Node execution failed with exception`. |

`install.sh` also carries a `FAILURE MODES` section at the bottom mapping error
strings to causes.

---

## 6. What gets created, and what it costs

| Service | Resource |
| :-- | :-- |
| Agent Runtime | the `Agent Generator` engine, published to your GE app |
| Cloud Run | `qa-agent-a2a-bridge` (scales to zero; `min-instances=0`) |
| Artifact Registry | `cloud-run-source-deploy` (build images) |
| Cloud Storage | `gs://<project>-reasoning-staging` |
| BigQuery | dataset `managed_agent_ops` + `agent_sessions` + 2 views (`US`) |
| Skill Registry | the three seed skills (`us-central1`) |
| IAM | 11 roles on the compute SA, 4 on the Agent Runtime service agent |
| APIs | 10 enabled |

**Cost.** Idle cost is low but not zero — the Cloud Run bridge scales to zero and the
BigQuery data is tiny, but the Agent Runtime engine and the stored build images
persist. Real spend comes from usage: model tokens and sandbox execution. Check the
billing page for your project after a day of use rather than trusting an estimate
here — this has not been measured over a full billing cycle.

Locations differ per component **on purpose**: the agent control plane is `global`,
runtime and registries are `us-central1`, BigQuery is `US`, and Gemini Enterprise is
wherever your app lives. They are not interchangeable — don't "align" them.

### Removing it

Deleting the whole project is cleanest. To remove just the Factory:

```bash
PROJECT=your-project-id
NUM=$(gcloud projects describe $PROJECT --format='value(projectNumber)')

# 1. Agents the Factory created — list first, then delete the ones you recognise
curl -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  "https://aiplatform.googleapis.com/v1beta1/projects/$NUM/locations/global/agents"

# 2. The bridge, the staging bucket, the session dataset
gcloud run services delete qa-agent-a2a-bridge --region=us-central1 --project=$PROJECT
gcloud storage rm -r gs://$PROJECT-reasoning-staging
bq --project_id=$PROJECT rm -r -f managed_agent_ops
```

The Agent Runtime engine and the Gemini Enterprise agent cards are removed from the
console: **Agent Runtime → Deployments**, and **Gemini Enterprise → your app →
Agents**.

---

## 7. How it works

```
Gemini Enterprise  (Discovery Engine — global | us | eu)
   ├─ @Agent Generator          → Agent Runtime engine (us-central1)
   └─ @<generated agent>        → A2A card
        └─ A2A bridge on Cloud Run (us-central1)   ← stateless adapter
             ├─► the Managed Agent + /workspace    (control plane: global)
             └─► BigQuery: which conversation, which sandbox
```

**Why the bridge exists.** A Managed Agent speaks the Interactions API, but a Gemini
Enterprise agent card can only be an ADK, A2A, Dialogflow, low-code or Google-managed
agent. A Managed Agent is none of those, so A2A is the only way in. The bridge is
multi-tenant — one service serves every agent the Factory will ever create, so a new
agent needs no new deployment.

**Where state lives.** The conversation and the `/workspace` filesystem are two
independent handles held by the platform; BigQuery stores the mapping, which is what
lets the bridge stay stateless and restart freely.

**How agents get data — and why the sandbox has no credentials.** The sandbox runs
with no credentials at all. That is Google's design, and it is what makes it safe to
run generated code in there. It does **not** block skills or data: those are mounted
by the control plane *before* the sandbox starts, using the agent's own platform
identity, so the sandbox simply wakes up with the files on disk. What an agent
**cannot** do is call a Google API itself at runtime — "go query BigQuery" will fail.
Deliver data as a mounted `gcs` source instead, or pass it in with the request.

---

## 8. Known limitations

- **No authentication on the bridge** — see §4.
- **Sessions are keyed globally.** Two people using the same generated agent at the
  same time share one conversation and one `/workspace`. Fine for a demo, not for a
  team.
- **Agents cannot reach your internal systems** on their own — see §7.
- Verified on Python 3.12, with Gemini Enterprise apps in `global` and `us`. `eu` is
  supported by the code but has not been tested.

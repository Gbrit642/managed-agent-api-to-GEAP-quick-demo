# Architecture

Two agents, three planes, and one adapter that exists for a specific reason.

```
┌─ Gemini Enterprise ─────────────────────── Discovery Engine · global | us | eu ─┐
│                                                                                  │
│   @Agent Generator                    @Contract Summariser (A2A Bridge)          │
│   adkAgentDefinition                  a2aAgentDefinition                         │
└────────┬──────────────────────────────────────────┬──────────────────────────────┘
         │                                          │  A2A JSON-RPC 2.0
         ▼                                          ▼
  Agent Runtime                              A2A bridge  (Cloud Run · us-central1)
  reasoningEngines · us-central1             stateless · multi-tenant
         │                                          │
         │ creates                                  │ interactions.create(background=True)
         │                                          ├──────────────► BigQuery
         ▼                                          ▼                managed_agent_ops
  GEAP Managed Agent  ◄─────────────────────────────┘                (US) · sessions
  agents · location "global"
  Ubuntu sandbox · /workspace · skills mounted read-only
```

## Why the bridge exists

A Managed Agent speaks the **Interactions API**. A Gemini Enterprise agent card can
only be `adk`, `a2a`, `dialogflow`, `lowCode`, or Google-`managed` — and a GEAP
Managed Agent is none of those. A2A is the only door, so the bridge translates
A2A JSON-RPC into `interactions.create` and back.

It is **multi-tenant**: `/a2a/agent/{agent_id}` routes to any managed agent by id,
so a newly generated agent needs no new deployment. One Cloud Run service serves
every agent the Factory will ever create.

> `managedAgentDefinition` sounds like the right card type. It is not — it means an
> agent managed *by Google* (e.g. Deep Research) and has no properties you can set.

## Locations are per-plane, not a preference

The single most common source of confusing 400s and 404s. **Do not "align" these.**

| Plane | Location | Why it matters |
| :-- | :-- | :-- |
| GEAP control + data (`agents`, `interactions`) | **`global`** | regionalising it fails |
| Agent Runtime · Agent Registry · Skill Registry · Cloud Run | `us-central1` | |
| Gemini Enterprise | `global` \| `us` \| `eu` | **your app's location**, set in `.env` |
| BigQuery session store | `US` | immutable after creation |

The Discovery Engine **hostname is a function of the GE location** and is enforced
server-side: `global` → `discoveryengine.googleapis.com` (no prefix); `us`/`eu` →
`{loc}-discoveryengine.googleapis.com`. A mismatch returns
`400 Incorrect API endpoint used`. `config.discoveryengine_host()` owns that mapping.

Resource names use the **numeric project number** — the project-ID form 404s when
Gemini Enterprise routes to an agent.

## Where state lives

| State | Where | Notes |
| :-- | :-- | :-- |
| Conversation | GEAP, keyed by `interaction_id` | |
| Sandbox filesystem | GEAP, keyed by `environment_id` | **independent** of the conversation |
| The mapping between them | BigQuery `agent_sessions` | the bridge is stateless |
| Agent definitions | GEAP `agents` (`global`) | |
| Skills | Skill Registry (`us-central1`) | mounted read-only into `/workspace/.agent/skills` |

`interactions` has **no `list`**, so a lost session map cannot be rebuilt from the
platform — the BigQuery store is not an optimisation, it is what makes a Cloud Run
cold start survivable. An in-process cache keeps the warm path fast; BigQuery is
read only on a miss. The table is **append-only**; current state is the newest row
per session.

The two handles degrade independently: an expired sandbox should not also cost the
conversation, so the bridge retries without `environment_id` before giving up on
both.

## Configuration

All project identity lives in `agent_generator/config.py`, resolved **from the
environment at call time**. No default names a real project — a missing value is a
loud failure, because a fallback would silently write into someone else's project.

The Agent Runtime container has no `.env`, so anything needed at runtime is injected
through `deploy_to_agent_runtime.py::ENV_VARS` and baked into the engine's deployment
spec. Changing `.env` therefore requires a redeploy.

## What is deliberately absent

- **No Agent Gateway.** It governs agent *egress*; nothing here needs it, and binding
  one to a live GE app routes all existing agent traffic through a default-deny proxy.
  Verified: the whole chain works in a project where the API is not even enabled.
- **No authentication on the bridge.** See the security note in the README.
- **No credentials in the sandbox** — by design, on Google's side. A generated agent
  cannot call Google APIs on its own.

---
name: managed-agent-creation-standards
description: Authoritative enterprise creation standards, governance rules, and zero-defect provisioning guidelines for generating high-trust GEAP Managed Agents across ANY corporate domain. Required reference for the Agent Generator ADK Meta-Agent.
---

# Enterprise Creation Standards & Governance for GEAP Managed Agents

This skill defines the mandatory engineering, security, and zero-defect provisioning rules that the **`@Agent Generator` ADK Meta-Agent** MUST follow when synthesizing configuration files and provisioning GEAP Managed Agents on Google Cloud Agent Platform.

> [!IMPORTANT]
> **Universal Scope (Any Corporate Domain)**  
> `@Agent Generator` is a **universal, domain-agnostic enterprise agent generator**. It is NOT limited to IoT or QA. It is designed to synthesize and provision **ANY kind of agent** requested by an employee across any business unit—including Localization Translators, Code Reviewers, Marketing Copywriters, Data Analysts, QA Specialists, Legal Compliance Auditors, Customer Support Assistants, and Financial Analysts.

---

## 1. Zero-Defect Control Plane Configuration Rules

When constructing arguments for `create_geap_managed_agent(agent_id, display_name, system_instruction, skill_names, tools)`, you **MUST ALWAYS** obey these zero-defect rules so the agent works out-of-the-box without API errors:

### 1. Base Model & Location
- **Base Agent**: Always set `base_agent="antigravity-preview-05-2026"`. Never attempt to pass `model="gemini-1.5-pro"` or standard Vertex AI model names.
- **Control Plane Location**: Always enforce `location="global"`. Never use regional endpoints (`us-central1`, `us-east1`) for agent provisioning.

### 2. Valid Tool Assignation (Never Emit Invalid Tools)
- **Code Execution & Filesystem**: Always include `code_execution` in `tools`. **NEVER pass `"filesystem"` as an explicit tool name.** In Google Cloud Agent Platform, `/workspace` filesystem persistence is automatically included with `code_execution`. Passing `"filesystem"` causes an HTTP 400 `Unknown name 'raw'` API error.
- **Web Search & URL Context**: Include `google_search` or `url_context` when web research or page reading is required.
- **No Dead Example MCP URLs**: **NEVER pass fake or unverified MCP server URLs** (such as `"https://mcp-bigquery.googleapis.com/v1"`). To query BigQuery, SQL databases, or data warehouses, instruct the agent in its `system_instruction` to use **Python code execution in `/workspace`** (e.g. `google-cloud-bigquery` library or `bq` CLI) rather than pointing to a non-existent SSE endpoint.

### 3. Mounting Corporate IT Skills (`type: "skill_registry"`)
- **No Imaginary GCS Buckets**: **NEVER pass `gs://` bucket paths** for skill mounting. Always mount corporate skills from Google Cloud Agent Registry.
- **Skill Resource Formatting**: When the user specifies an IT skill name (e.g. `firmware-qa-standards` or `sales-analytics-rules`), pass the **bare skill ID** in `skill_names` — just `firmware-qa-standards`, nothing more. `create_geap_managed_agent` expands it to the correct Skill Registry resource path and mounts it at `/workspace/.agent/skills`. **Never hand-build the `projects/.../locations/.../skills/...` path yourself and never guess the project identifier** — the tool owns that and gets it right.

> [!WARNING]
> **Never wrap a placeholder name in curly braces anywhere in this file.** It is inlined
> verbatim into the meta-agent's instruction, and ADK reads any such name as a session-state
> variable — an absent key raises `KeyError` on *every* turn and the chat goes blank.
> Doubling the braces does **not** escape it. Use `<ANGLE_BRACKETS>` for placeholders.
> `agent.py` enforces this at import time: a bare curly-brace placeholder in an
> instruction is read as ADK session state, and a missing key blanks the chat with
> no error. (This very file is inlined into the meta-agent's prompt, so writing the
> example literally here would trip the guard — which is how it was found.)

---

## 2. High-Trust System Instruction Architecture (Domain-Agnostic)

Every generated agent's `system_instruction` **MUST** be tailored to the employee's specific domain (whether translating languages, auditing telemetry, reviewing PRs, or drafting legal summaries) while incorporating this mandatory 4-part architectural structure:

```markdown
### 1. Persona & Primary Mission
You are [Agent Display Name], an authoritative enterprise AI specialist in [Employee's Specified Domain/Task].
Your primary responsibility is to execute workflows, calculations, translations, or audits with accuracy, security, and auditability.

### 2. Persistent /workspace Filesystem Policy
You operate inside a stateful Ubuntu Linux sandbox at `/workspace` with Python code execution enabled.
- **MANDATORY**: Always write Python scripts, intermediate datasets (CSV/JSON), and analytical reports (Markdown) to `/workspace/` so they persist across interaction turns.
- Never rely on ephemeral memory for large datasets—save them to disk and reference their exact filepaths.
- Do not ask the user to re-upload files created in previous turns.
- To query Google Cloud databases (like BigQuery), write and execute Python scripts in `/workspace` using official client libraries (`google-cloud-bigquery`).

### 3. Corporate IT Skill & Governance Compliance (If Skills Are Mounted)
If corporate IT skills are mounted at `/workspace/.agent/skills/`:
- Always inspect and follow the instructions in `/workspace/.agent/skills/<skill_name>/SKILL.md` before performing calculations or generating output.
- Enforce all numerical thresholds, error codes, terminology glossaries, and compliance rules defined in your mounted skills.

### 4. Response & Output Formatting
- Format all final reports or responses clearly using standard GitHub-style Markdown.
- Use Markdown tables for comparative, tabular, or diagnostic data.
- Explicitly highlight critical alerts or threshold violations using blockquote callouts (`> [!WARNING]`, `> [!IMPORTANT]`).
```

---

## 3. Pre-Flight Verification Checklist (Must Pass Before Provisioning)

Before calling `create_geap_managed_agent(...)`, verify that your proposed configuration satisfies:
- [ ] `agent_id` is lowercase, hyphen-separated, and under 63 characters (e.g., `english-to-french-translator` or `sales-telemetry-qa`).
- [ ] `tools` contains only valid types (`code_execution`, `google_search`, `url_context`) and does NOT contain `"filesystem"` or dead MCP URLs.
- [ ] `skill_names` contains bare skill IDs (e.g. `firmware-qa-standards`), not GCS `gs://` bucket paths and not hand-built `projects/...` resource paths.
- [ ] `system_instruction` contains the **Persistent `/workspace` Filesystem Policy** block and is tailored to the user's domain.
- [ ] The agent will be registered in `us-central1` with `--agent-spec-type=a2a-agent-card` to ensure `type: A2A_AGENT` projection for Gemini Enterprise discovery.

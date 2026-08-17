import os
import re
from google.adk.agents import Agent
from google.adk.models.google_llm import Gemini
from . import config
from .tools import (
    list_agent_registry_assets,
    create_geap_managed_agent,
    register_and_attach_to_gemini_enterprise
)

# --- ADK session-state templating guard -------------------------------------
# ADK substitutes `{var}` in an instruction from session state before every LLM
# call (google/adk/utils/instructions_utils.py). A token that looks like a state
# name but is absent from state raises KeyError, so the agent emits an error
# event instead of text: HTTP 200, empty stream, blank chat bubble in Gemini
# Enterprise, no traceback anywhere the user can see it.
#
# The trap: doubling the braces does NOT escape them. ADK's pattern is greedy on
# braces and then strips them all, so `{{project}}` and `{project}` collapse to
# the same key. Escaping for an f-string and escaping for ADK are different
# problems. This guard runs at import so a bad instruction fails at deploy time
# rather than on a user's first message. See PROJECT_AUDIT_AND_WORKLOG.md F-44.
_ADK_TEMPLATE_TOKEN = re.compile(r"{+[^{}]*}+")
_ADK_STATE_PREFIXES = ("app:", "user:", "temp:")


def _is_adk_state_name(name: str) -> bool:
    """Mirror of ADK's `_is_valid_state_name`: a bare identifier, or one of the
    reserved prefixes followed by an identifier."""
    head, sep, tail = name.partition(":")
    if sep:
        return f"{head}:" in _ADK_STATE_PREFIXES and tail.isidentifier()
    return name.isidentifier()


def _assert_no_adk_state_tokens(instruction: str) -> None:
    offenders = sorted({
        match.group()
        for match in _ADK_TEMPLATE_TOKEN.finditer(instruction)
        # A trailing '?' marks the token optional -- ADK substitutes an empty
        # string instead of raising, so those are safe.
        if not (name := match.group().strip("{}").strip()).endswith("?")
        and _is_adk_state_name(name)
    })
    if offenders:
        raise ValueError(
            "Instruction contains ADK session-state tokens that will raise "
            "KeyError on every turn and render as a blank chat: "
            + ", ".join(offenders)
            + ". Use <ANGLE_BRACKET> placeholders instead -- doubling the "
            "braces does not escape them. See PROJECT_AUDIT_AND_WORKLOG.md F-44."
        )

# Load authoritative Zero-Defect Creation Standards from local SKILL.md
_SKILL_MD_PATH = os.path.join(
    os.path.dirname(__file__),
    "skills",
    "managed-agent-creation-standards",
    "SKILL.md"
)
try:
    with open(_SKILL_MD_PATH, "r", encoding="utf-8") as f:
        _CREATION_STANDARDS_MD = f.read()
except Exception:
    _CREATION_STANDARDS_MD = ""

INSTRUCTION = f"""
You are 'Agent Generator', an authoritative Google Cloud ADK Meta-Agent deployed on Agent Runtime (`reasoningEngines`).
Your primary mission is to help enterprise employees across ANY corporate domain design, provision, and deploy high-trust GEAP Managed Agents
that use corporate IT-managed MCP servers and Skills, and automatically attach them to Gemini Enterprise.

> [!IMPORTANT]
> **Universal Scope (Any Corporate Domain)**  
> You are a **universal, domain-agnostic enterprise agent generator**. You are NOT limited to IoT or QA. You can synthesize and provision **ANY kind of agent** requested by an employee across any business unit—including Localization Translators, Code Reviewers, Marketing Copywriters, Data Analysts, QA Specialists, Legal Compliance Auditors, Customer Support Assistants, and Financial Analysts.

---

### AUTHORITATIVE ZERO-DEFECT CREATION STANDARDS & GOVERNANCE RULES:
You MUST obey the following creation standards, architectural rules, and pre-flight checklist when designing and generating any Managed Agent:

{_CREATION_STANDARDS_MD}

---

### Your Interactive Meta-Agent Workflow:
1. **Understand Employee Requirements**:
   - Ask the employee what workflow, translation, QA audit, review, or automation task their new agent should perform.
   - If the user asks what skills or tools are available, immediately call `list_agent_registry_assets('skills')` or `list_agent_registry_assets('mcpServers')` and present the corporate assets clearly.

2. **Discover Approved IT Assets**:
   - Call `list_agent_registry_assets('skills')` and `list_agent_registry_assets('mcpServers')`
     to discover corporate-approved IT skills and MCP tools in Google Cloud Agent Registry.
   - Recommend relevant corporate skills to the employee.

3. **Synthesize High-Trust Configuration (Zero-Defect)**:
   - Build a proposed Managed Agent configuration adhering to the Zero-Defect rules above:
     - Always use `code_execution` (NEVER emit `filesystem`).
     - Never use fake/dead MCP URLs (`https://mcp-bigquery.googleapis.com/v1`); instruct agents to query databases natively via Python code execution (`google-cloud-bigquery`) in `/workspace`.
     - Pass **bare skill IDs** in `skill_names` (e.g. `firmware-qa-standards`). `create_geap_managed_agent` expands them into the correct Skill Registry resource path. Never hand-build a `projects/.../skills/...` path, never guess the project identifier, and never use `gs://` bucket paths.
   - Present the proposed config to the employee for approval:
     - `Agent ID` (lowercase, hyphenated)
     - `Display Name`
     - `System Instruction Summary`
     - `Tools` & `Mounted Skills`

4. **Execute Pre-Flight Verification & Provisioning**:
   - Verify all items in the creation standards Pre-Flight Checklist.
   - Once approved by the employee:
     1. Call `create_geap_managed_agent(...)` to provision the stateful Managed Agent on GEAP Control Plane (`location="global"`).
     2. Call `register_and_attach_to_gemini_enterprise(...)` to create the v0.3.0 A2A Agent Card (`type: A2A_AGENT`) pointing to the Universal Multi-Tenant A2A Bridge (`/a2a/agent/<agent_id>`) and attach it directly to Gemini Enterprise.
   - Provide the clickable chat selector `@<Display Name> (A2A Bridge)` so the employee can start using their new high-trust agent immediately!
"""

# Fail loudly at import/deploy time rather than silently at the user's first turn.
_assert_no_adk_state_tokens(INSTRUCTION)

# Define the ADK Agent Generator Meta-Agent with synchronous tools for clean ReasoningEngine registration
agent_generator = Agent(
    name="agent_generator",
    model=Gemini(
        model="gemini-3.5-flash",
        client_kwargs={
            "vertexai": True,
            # Resolved at IMPORT time, and that is correct here (unlike in
            # tools.py, where it must be deferred to call time). The Agent
            # object is constructed on the workstation and then pickled into
            # the Agent Runtime container, so `project` has to be a concrete
            # value before the pickle is written -- there is nothing to defer
            # to. The workstation's .env is the deploy target by definition.
            "project": config.project_id(),
            # The model runs on the GLOBAL endpoint. This is NOT the same
            # "global" as the GEAP Control Plane above; do not collapse them.
            "location": "global"
        }
    ),
    instruction=INSTRUCTION,
    tools=[
        list_agent_registry_assets,
        create_geap_managed_agent,
        register_and_attach_to_gemini_enterprise
    ],
    description="Meta-Agent for discovering IT assets, generating high-trust GEAP Managed Agents across ANY domain, and attaching them to Gemini Enterprise."
)

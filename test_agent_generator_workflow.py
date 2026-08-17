import json
import os
import unittest
from unittest.mock import patch, MagicMock

# Project identity used to be hardcoded in agent_generator/tools.py, so this
# suite inherited it for free. It is now read from the environment, which means
# an offline test run would otherwise depend on a populated .env and -- for the
# bridge URL -- on a bridge having actually been deployed.
#
# Pin hermetic values BEFORE importing anything from agent_generator: `config`
# loads .env on import, and `agent.py` resolves the project at import time to
# build the Gemini client. Anything already set (a real .env, or CI) wins, so
# this only fills the gaps.
from agent_generator import config  # noqa: E402  (must precede the env pins)

for _key, _fallback in (
    ("FACTORY_PROJECT_ID", "test-project"),
    ("FACTORY_PROJECT_NUMBER", "000000000000"),
    ("FACTORY_GE_APP_ID", "gemini-enterprise-test_0000000000000"),
    ("FACTORY_GE_LOCATION", "global"),
    ("FACTORY_BRIDGE_URL", "https://bridge.test.invalid"),
):
    if not os.environ.get(_key):
        os.environ[_key] = _fallback

from agent_generator.tools import (  # noqa: E402
    list_agent_registry_assets,
    create_geap_managed_agent,
    register_and_attach_to_gemini_enterprise,
)

UNIVERSAL_BRIDGE_URL = config.bridge_url()
from agent_generator.agent import agent_generator


class TestAgentGeneratorWorkflow(unittest.TestCase):
    """Verifies the core tools, A2A card schema, and SkillToolset integration of Agent Generator."""

    def test_list_agent_registry_assets_invalid_type(self):
        res = list_agent_registry_assets("invalid_type")
        data = json.loads(res)
        self.assertIn("error", data)

    @patch("google.auth.default")
    @patch("urllib.request.urlopen")
    def test_list_agent_registry_assets_success(self, mock_urlopen, mock_auth):
        mock_creds = MagicMock()
        mock_creds.token = "fake-token"
        mock_auth.return_value = (mock_creds, None)

        # Mountable skills come from the **aiplatform** plane under a `skills`
        # key -- NOT the Agent Registry `services` collection this test used to
        # mock. Pointing the lister at `services` is exactly worklog F-59, the
        # bug that made the Factory mount its own `-a2a` service cards.
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "skills": [
                {
                    "name": "projects/example-project/locations/us-central1/skills/firmware-qa-standards",
                    "displayName": "Firmware QA Standards",
                    "description": "Corporate sensor jitter thresholds."
                }
            ]
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        res = list_agent_registry_assets("skills", "us-central1")
        data = json.loads(res)
        self.assertEqual(data.get("asset_type"), "skills")
        self.assertEqual(data.get("count"), 1)
        self.assertEqual(data["items"][0]["id"], "firmware-qa-standards")
        self.assertTrue(data.get("mountable"))

        # The URL actually fetched must be the aiplatform skills collection.
        url = mock_urlopen.call_args[0][0]
        url = getattr(url, "full_url", url)
        self.assertIn("aiplatform.googleapis.com", url)
        self.assertTrue(url.endswith("/locations/us-central1/skills"))
        self.assertNotIn("agentregistry", url)

    @patch("google.auth.default")
    @patch("urllib.request.urlopen")
    def test_agent_registry_services_are_not_mountable(self, mock_urlopen, mock_auth):
        """`services` is a real collection, but nothing in it can be mounted.

        The LLM must be told so explicitly, or it repeats F-59 and passes an
        `-a2a` service id as a skill.
        """
        mock_creds = MagicMock()
        mock_creds.token = "fake-token"
        mock_auth.return_value = (mock_creds, None)

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "services": [
                {
                    "name": "projects/example-project/locations/us-central1/services/battery-drain-qa-a2a",
                    "displayName": "Battery Drain QA Agent (A2A Bridge)",
                }
            ]
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        data = json.loads(list_agent_registry_assets("services", "us-central1"))
        self.assertEqual(data["items"][0]["id"], "battery-drain-qa-a2a")
        self.assertFalse(data.get("mountable"))

        url = mock_urlopen.call_args[0][0]
        url = getattr(url, "full_url", url)
        self.assertIn("agentregistry.googleapis.com", url)

    # `create_geap_managed_agent` pre-flights every requested skill against the
    # live Skill Registry (worklog F-60). Patching only `client` left that call
    # UNMOCKED, so this test quietly made a real network request and passed only
    # because the hardcoded project happened to contain `firmware-qa-standards`.
    # Against any other project it returns SKILL_NOT_FOUND -- correctly. The
    # registry is mocked here so the test asserts the config-building logic it
    # claims to, offline.
    @patch("agent_generator.tools.list_registry_skills")
    @patch("agent_generator.tools.client")
    def test_create_geap_managed_agent_config(self, mock_client, mock_list_skills):
        mock_list_skills.return_value = [{
            "id": "firmware-qa-standards",
            "displayName": "firmware-qa-standards",
            "description": "Firmware QA thresholds and output policy.",
            "resourceName": (
                f"projects/{config.project_id()}/locations/us-central1"
                "/skills/firmware-qa-standards"
            ),
        }]
        mock_agent = MagicMock()
        mock_agent.name = "projects/example-project/locations/global/agents/sensor-jitter-qa"
        mock_client.agents.create.return_value = mock_agent

        system_prompt = (
            "### 1. Persona & Primary Mission\n"
            "You are Sensor Jitter QA Specialist.\n\n"
            "### 2. Persistent /workspace Filesystem Policy\n"
            "Always write CSVs and Markdown reports to /workspace/.\n\n"
            "### 3. Corporate IT Skill Compliance\n"
            "Read /workspace/.agent/skills/firmware-qa-standards/SKILL.md.\n\n"
            "### 4. Output Formatting\nUse Markdown tables."
        )

        res = create_geap_managed_agent(
            agent_id="sensor-jitter-qa",
            display_name="Sensor Jitter QA Specialist",
            system_instruction=system_prompt,
            skill_names=["firmware-qa-standards"],
            tools=["code_execution", "filesystem"]
        )

        data = json.loads(res)
        self.assertEqual(data.get("status"), "PROVISIONED")
        self.assertEqual(data.get("agent_id"), "sensor-jitter-qa")
        self.assertIn("firmware-qa-standards", data.get("mounted_skills"))

        # Verify Control Plane parameters passed to client.agents.create
        mock_client.agents.create.assert_called_once()
        _, kwargs = mock_client.agents.create.call_args
        self.assertEqual(kwargs.get("base_agent"), "antigravity-preview-05-2026")
        self.assertEqual(kwargs.get("id"), "sensor-jitter-qa")
        self.assertEqual(kwargs["base_environment"]["type"], "remote")
        # Measured Session 10: the target is SHARED across skills and must be
        # absolute under /workspace, or the Control Plane drops the mount
        # without an error (worklog F-01). Each skill lands as its own
        # subdirectory *under* this target, so the target itself carries no
        # skill name.
        self.assertEqual(
            kwargs["base_environment"]["sources"][0]["target"],
            "/workspace/.agent/skills"
        )
        # sources are rejected outright without egress on the same environment.
        self.assertTrue(kwargs["base_environment"].get("network"))

    @patch("google.auth.default")
    @patch("urllib.request.urlopen")
    def test_register_and_attach_to_gemini_enterprise_card_schema(
        self,
        mock_urlopen,
        mock_auth
    ):
        mock_creds = MagicMock()
        mock_creds.token = "fake-token"
        mock_auth.return_value = (mock_creds, None)

        # Mock two urlopen calls: 1 for Agent Registry create, 2 for Gemini Enterprise attach
        mock_resp_1 = MagicMock()
        mock_resp_1.read.return_value = json.dumps({"name": "projects/example-project/locations/us-central1/services/sensor-jitter-qa-a2a"}).encode("utf-8")
        mock_resp_2 = MagicMock()
        mock_resp_2.read.return_value = json.dumps({
            "name": "projects/123456789012/locations/us/collections/default_collection/engines/gemini-enterprise-test_1234567890123/assistants/default_assistant/agents/12345",
            "state": "ENABLED"
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.side_effect = [mock_resp_1, mock_resp_2]

        res = register_and_attach_to_gemini_enterprise(
            agent_id="sensor-jitter-qa",
            display_name="Sensor Jitter QA Specialist",
            description="Analyzes sensor jitter metrics in /workspace.",
            skill_tags=["qa", "firmware", "iot"]
        )

        data = json.loads(res)
        self.assertEqual(data.get("status"), "ATTACHED_TO_GEMINI_ENTERPRISE")
        self.assertEqual(data.get("agent_id"), "sensor-jitter-qa")
        self.assertEqual(data.get("state"), "ENABLED")
        self.assertEqual(
            data.get("a2a_bridge_url"),
            f"{UNIVERSAL_BRIDGE_URL}/a2a/agent/sensor-jitter-qa"
        )

        # Assert the A2A card that was actually SENT to the Agent Registry.
        #
        # This used to read `/tmp/sensor-jitter-qa_a2a_card.json`, a debug artefact
        # the tool no longer writes -- so the test failed on a missing file while
        # the behaviour it cared about went unchecked. Reading the request body is
        # both correct and stronger: it verifies the v0.3.0 contract on the wire,
        # which is what Gemini Enterprise actually validates.
        registry_call = mock_urlopen.call_args_list[0][0][0]
        sent = json.loads(registry_call.data.decode("utf-8"))
        self.assertEqual(sent["agentSpec"]["type"], "A2A_AGENT_CARD")

        card = sent["agentSpec"]["content"]
        self.assertEqual(card["protocolVersion"], "0.3.0")
        self.assertEqual(card["defaultInputModes"], ["text"])
        self.assertEqual(card["defaultOutputModes"], ["text"])
        self.assertEqual(card["skills"][0]["tags"], ["qa", "firmware", "iot"])
        self.assertEqual(card["url"], f"{UNIVERSAL_BRIDGE_URL}/a2a/agent/sensor-jitter-qa")

    def test_agent_generator_toolset_mount(self):
        """Agent Generator exposes exactly the three IT tools, on the global endpoint."""
        self.assertEqual(agent_generator.name, "agent_generator")
        self.assertEqual(getattr(agent_generator.model, "model", agent_generator.model), "gemini-3.5-flash")
        # The MODEL runs on the global endpoint. Not the same "global" as the GEAP
        # control plane -- both are correct, and they are not interchangeable.
        self.assertEqual(agent_generator.model.client_kwargs["location"], "global")
        # Three, not four. The old `4` predates the removal of a SkillToolset and
        # contradicted this test's own docstring, which always said three.
        self.assertEqual(
            [getattr(t, "__name__", type(t).__name__) for t in agent_generator.tools],
            ["list_agent_registry_assets",
             "create_geap_managed_agent",
             "register_and_attach_to_gemini_enterprise"],
        )


if __name__ == "__main__":
    unittest.main()

"""Regression tests for F-44 — ADK session-state templating in the meta-agent instruction.

ADK substitutes `{var}` in an agent instruction from session state before every
LLM call (`google/adk/utils/instructions_utils.py`). A token that looks like a
state name but is absent from state raises `KeyError`, so the agent emits an
error event instead of text. The transport still returns HTTP 200 with a
well-formed empty stream, which Gemini Enterprise renders as a blank chat
bubble — no traceback, no error surfaced to the user.

That bug shipped to production and cost several debugging sessions. These tests
lock the fix in place:

  1. the guard mirrors ADK's own rule for what counts as a state name, and
  2. the real assembled instruction — `agent.py` plus the inlined `SKILL.md` —
     contains no such tokens.

Test 2 is the one that matters day to day: `SKILL.md` is the governance policy
and is edited far more often than `agent.py`, but it is inlined verbatim at
import, so a stray placeholder in Markdown bricks the deployed agent.

Offline and fully safe — no network, no GCP, no auth.
"""

import os
import re
import unittest

for _key, _fallback in (
    ("FACTORY_PROJECT_ID", "test-project"),
    ("FACTORY_PROJECT_NUMBER", "000000000000"),
    ("FACTORY_GE_APP_ID", "gemini-enterprise-test_0000000000000"),
    ("FACTORY_GE_LOCATION", "global"),
    ("FACTORY_BRIDGE_URL", "https://bridge.test.invalid"),
):
    if not os.environ.get(_key):
        os.environ[_key] = _fallback

from agent_generator.agent import (
    INSTRUCTION,
    _ADK_TEMPLATE_TOKEN,
    _assert_no_adk_state_tokens,
    _is_adk_state_name,
)


class TestAdkStateTokenGuard(unittest.TestCase):
    """The guard must match ADK's behaviour exactly — no stricter, no looser."""

    def test_bare_identifier_is_rejected(self):
        with self.assertRaises(ValueError):
            _assert_no_adk_state_tokens("mount projects/{project}/locations/us")

    def test_doubling_the_braces_does_not_escape(self):
        # The original bug. `{{project}}` is correct Python f-string escaping and
        # renders a literal `{project}` -- but even the doubled form is caught by
        # ADK, whose pattern is greedy on braces and then strips all of them.
        with self.assertRaises(ValueError):
            _assert_no_adk_state_tokens("path {{project}} here")

    def test_reserved_state_prefixes_are_rejected(self):
        for token in ("{app:tenant}", "{user:name}", "{temp:draft}"):
            with self.subTest(token=token):
                with self.assertRaises(ValueError):
                    _assert_no_adk_state_tokens(token)

    def test_optional_suffix_is_allowed(self):
        # ADK substitutes an empty string for `{var?}` rather than raising.
        _assert_no_adk_state_tokens("path {project?} here")

    def test_non_identifiers_pass_through(self):
        # ADK returns these verbatim, so they are harmless.
        for token in ('{"type": "code_execution"}', "{project-id}", "{a b}", "{}"):
            with self.subTest(token=token):
                _assert_no_adk_state_tokens(token)

    def test_angle_bracket_placeholders_are_allowed(self):
        _assert_no_adk_state_tokens("projects/<PROJECT_NUMBER>/skills/<SKILL_NAME>")

    def test_error_names_every_offender(self):
        with self.assertRaises(ValueError) as ctx:
            _assert_no_adk_state_tokens("{project} and {skill_name}")
        self.assertIn("{project}", str(ctx.exception))
        self.assertIn("{skill_name}", str(ctx.exception))

    def test_guard_mirrors_adk_is_valid_state_name(self):
        """Fails if a future ADK upgrade changes the rule out from under us."""
        try:
            from google.adk.utils.instructions_utils import _is_valid_state_name
        except ImportError:  # pragma: no cover - private API, may move
            self.skipTest("ADK's _is_valid_state_name is not importable")
        for name in ("project", "skill_name", "app:x", "user:y", "temp:z",
                     "project-id", "a b", "", "1abc", "app:", "a:b:c"):
            with self.subTest(name=name):
                self.assertEqual(_is_adk_state_name(name), _is_valid_state_name(name))

    def test_guard_uses_adk_regex(self):
        self.assertEqual(_ADK_TEMPLATE_TOKEN.pattern, r"{+[^{}]*}+")


class TestDeployedInstruction(unittest.TestCase):
    """The assembled instruction is what actually ships to Agent Runtime."""

    def test_instruction_has_no_state_tokens(self):
        # Guards agent.py AND the inlined SKILL.md in one assertion.
        _assert_no_adk_state_tokens(INSTRUCTION)

    def test_instruction_inlined_the_skill_file(self):
        # If the read in agent.py silently failed, the instruction would still
        # pass the token check -- but the governance policy would be missing.
        self.assertIn("ZERO-DEFECT", INSTRUCTION)
        self.assertIn("Pre-Flight", INSTRUCTION)
        self.assertGreater(len(INSTRUCTION), 5000)

    def test_no_brace_tokens_at_all(self):
        """Stricter than required, and deliberately so.

        Nothing in this instruction needs runtime templating, so any brace token
        is more likely a mistake than an intent. Relax this if templating is ever
        genuinely wanted; the check above is the one enforcing correctness.
        """
        found = sorted({m.group() for m in _ADK_TEMPLATE_TOKEN.finditer(INSTRUCTION)})
        self.assertEqual(found, [], f"unexpected brace tokens: {found}")


if __name__ == "__main__":
    unittest.main(verbosity=2)

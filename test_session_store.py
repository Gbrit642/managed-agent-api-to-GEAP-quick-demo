"""Offline tests for the A2A bridge's durable session store (worklog F-10).

Fully mocked — no GCP, no network, safe to run anywhere:

    python3 -m unittest -v test_session_store

The test that matters is `test_cold_start_recovers_state`: an L1 cache miss that
still returns the interaction and environment ids is, by definition, state that
survived the process which created it. That is F-10.

The rest guard the properties that make the store safe to leave in the request
path: it fails open on every BigQuery error, it never raises out of `record()`,
and `manifest_from_steps` reports "I did not look" as `None` rather than
inventing an F-01 regression.
"""

import unittest
from unittest import mock

from a2a_bridge import session_store as ss

AGENT = "projects/123456789012/locations/global/agents/unit-test-agent"
SESSION = "unit-test-session"


def _fake_bq_client():
    """A bigquery.Client stand-in. Query returns nothing until a test says otherwise."""
    client = mock.MagicMock()
    client.query.return_value.result.return_value = []
    client.insert_rows_json.return_value = []      # [] == every row accepted
    return client


def _bq_store(client=None):
    """Build a BigQuerySessionStore against a mocked client, with no credentials."""
    client = client or _fake_bq_client()
    with mock.patch("google.cloud.bigquery.Client", return_value=client):
        store = ss.BigQuerySessionStore(table_fqn="p.d.t")
    return store, client


# --- workspace manifest -------------------------------------------------------

class TestManifestFromSteps(unittest.TestCase):
    """The manifest is derived from the step trace, never from the model's prose."""

    @staticmethod
    def _final(steps):
        return mock.MagicMock(steps=steps)

    def test_skills_dir_present_is_true_when_an_ls_shows_it(self):
        final = self._final([
            {"type": "function_call", "name": "run_command",
             "args": {"command": "ls -laR /workspace/.agent"}},
            {"type": "function_result", "name": "run_command",
             "result": {"Output": "/workspace/.agent/skills:\nfirmware-qa-standards\n"}},
        ])
        m = ss.manifest_from_steps(final, mounted_skills=["firmware-qa-standards"])
        self.assertTrue(m["skills_dir_present"])
        self.assertEqual(m["commands"], ["ls -laR /workspace/.agent"])
        self.assertEqual(m["mounted_skills_expected"], ["firmware-qa-standards"])
        self.assertEqual(m["source"], "step_trace")

    def test_skills_dir_present_is_false_when_an_ls_does_not_show_it(self):
        """This is the F-01 regression signal, and it must only fire on evidence."""
        final = self._final([
            {"type": "function_call", "name": "run_command",
             "args": {"command": "ls -la /workspace"}},
            {"type": "function_result", "name": "run_command",
             "result": {"Output": "total 0\ndrwxr-xr-x 2 workspaceuser 4096 .\n"}},
        ])
        m = ss.manifest_from_steps(final)
        self.assertIs(m["skills_dir_present"], False)

    def test_skills_dir_present_is_none_when_the_turn_never_looked(self):
        """Tri-state. A quiet turn must not manufacture a fake F-01 regression."""
        m = ss.manifest_from_steps(self._final([]))
        self.assertIsNone(m["skills_dir_present"])
        self.assertEqual(m["steps_seen"], 0)
        self.assertIn("no filesystem activity", m["note"])

    def test_file_tool_calls_are_recorded(self):
        final = self._final([
            {"type": "function_call", "name": "create_file",
             "args": {"path": "/workspace/report.md"}},
        ])
        m = ss.manifest_from_steps(final)
        self.assertIn({"op": "create_file", "path": "/workspace/report.md"},
                      m["files_touched"])

    def test_reads_the_real_geap_step_shape(self):
        """GEAP emits `arguments`/`CommandLine`, not `args`/`command`.

        Captured from a live battery-drain-qa trace, Session 11. Reading only
        the `args` spelling recorded `commands: []` on every turn and left the
        F-01 detector blind (worklog F-62).
        """
        final = self._final([
            {"type": "function_call", "name": "run_command", "id": "xlxt6upj",
             "arguments": {"CommandLine": "ls -la /workspace/.agent/skills",
                           "Cwd": "/workspace", "WaitMsBeforeAsync": 2000}},
            {"type": "function_result", "name": "run_command", "call_id": "xlxt6upj",
             "result": {"Output": "[STDOUT]\n/workspace/.agent/skills:\nfirmware-qa-standards\n",
                        "ExitCode": 0}},
        ])
        m = ss.manifest_from_steps(final)
        self.assertEqual(m["commands"], ["[/workspace] ls -la /workspace/.agent/skills"])
        self.assertTrue(m["skills_dir_present"])

    def test_a_failed_ls_is_absence_not_presence(self):
        """The error text contains the path, so a substring test inverts.

        `ls: cannot access '/workspace/.agent/skills': No such file or
        directory` mentions the directory precisely because it is missing.
        Counting that as a successful mount would have hidden the Session 11
        F-59 bug from the very detector built to catch it.
        """
        final = self._final([
            {"type": "function_call", "name": "run_command", "id": "a1",
             "arguments": {"CommandLine": "ls -la /workspace/.agent/skills",
                           "Cwd": "/workspace"}},
            {"type": "function_result", "name": "run_command", "call_id": "a1",
             "result": {"Output": "[STDERR]\nls: cannot access "
                                  "'/workspace/.agent/skills': No such file or directory\n",
                        "ExitCode": 2}},
        ])
        m = ss.manifest_from_steps(final)
        self.assertIs(m["skills_dir_present"], False)
        self.assertEqual(m["failed_listings"][0]["exit_code"], 2)
        # and the phantom path must not be recorded as an observed file
        self.assertEqual([f for f in m["files_touched"] if f["op"] == "observed"], [])

    def test_never_raises_on_a_malformed_trace(self):
        """A telemetry helper must not be able to fail a turn."""
        self.assertIsNone(ss.manifest_from_steps(mock.MagicMock(steps=[object()])))


class TestClip(unittest.TestCase):

    def test_truncates_and_reports_the_original_length(self):
        with mock.patch.object(ss, "MAX_TEXT_CHARS", 10), \
             mock.patch.object(ss, "CAPTURE_TEXT", True):
            text, chars, truncated = ss._clip("x" * 25)
        self.assertEqual(len(text), 10)
        self.assertEqual(chars, 25)
        self.assertTrue(truncated)

    def test_capture_off_keeps_the_count_and_drops_the_text(self):
        """SESSION_STORE_CAPTURE_TEXT=0 is the privacy switch: counts, no content."""
        with mock.patch.object(ss, "CAPTURE_TEXT", False):
            text, chars, truncated = ss._clip("customer data")
        self.assertIsNone(text)
        self.assertEqual(chars, 13)
        self.assertFalse(truncated)


# --- in-memory store ----------------------------------------------------------

class TestInMemorySessionStore(unittest.TestCase):

    def test_roundtrip(self):
        s = ss.InMemorySessionStore()
        s.put(AGENT, SESSION, "int-1", "env-1", 3)
        self.assertEqual(s.get(AGENT, SESSION), ("int-1", "env-1", 3))
        self.assertEqual(s.size(), 1)

    def test_unknown_session_is_a_clean_miss(self):
        self.assertEqual(ss.InMemorySessionStore().get(AGENT, "nope"), (None, None, 0))

    def test_tolerates_the_historical_value_shapes(self):
        """A warm process that survives a code change must degrade, not throw."""
        s = ss.InMemorySessionStore()
        s._map[(AGENT, "bare")] = "int-legacy"          # pre-F-53 bare string
        s._map[(AGENT, "pair")] = ("int-x", "env-x")    # pre-F-10 2-tuple
        self.assertEqual(s.get(AGENT, "bare"), ("int-legacy", None, 0))
        self.assertEqual(s.get(AGENT, "pair"), ("int-x", "env-x", 0))


# --- BigQuery store: the F-10 behaviour ---------------------------------------

class TestBigQuerySessionStoreReads(unittest.TestCase):

    def test_l1_hit_does_not_touch_bigquery(self):
        """The warm path must keep its pre-F-10 latency."""
        store, client = _bq_store()
        store.put(AGENT, SESSION, "int-1", "env-1", 1)
        self.assertEqual(store.get(AGENT, SESSION), ("int-1", "env-1", 1))
        client.query.assert_not_called()

    def test_cold_start_recovers_state(self):
        """THE F-10 TEST. Empty L1 — as after a cold start — still returns both ids."""
        store, client = _bq_store()
        client.query.return_value.result.return_value = [
            {"interaction_id": "int-99", "environment_id": "env-99", "turn_index": 4}
        ]
        self.assertEqual(store.size(), 0)                       # nothing cached

        self.assertEqual(store.get(AGENT, SESSION), ("int-99", "env-99", 4))
        client.query.assert_called_once()

        # and L1 is warmed, so the rest of this instance's life is free
        store.get(AGENT, SESSION)
        client.query.assert_called_once()

    def test_recovery_query_is_parameterised_and_bounded(self):
        """No string interpolation of user input, and a lookback that prunes partitions."""
        store, client = _bq_store()
        store.get(AGENT, SESSION)
        sql = client.query.call_args[0][0]
        self.assertIn("@agent", sql)
        self.assertIn("@session", sql)
        self.assertIn("TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)", sql)
        self.assertIn("ORDER BY ts DESC", sql)
        self.assertIn("LIMIT 1", sql)
        params = {p.name: p.value
                  for p in client.query.call_args[1]["job_config"].query_parameters}
        self.assertEqual(params["agent"], AGENT)
        self.assertEqual(params["session"], SESSION)
        self.assertEqual(params["days"], ss.LOOKBACK_DAYS)

    def test_a_new_session_is_queried_once_not_every_turn(self):
        store, _ = _bq_store()
        for _ in range(5):
            self.assertEqual(store.get(AGENT, "brand-new"), (None, None, 0))
        self.assertEqual(store._client.query.call_count, 1)
        self.assertEqual(store.stats()["known_absent"], 1)

    def test_a_failing_query_fails_open(self):
        """A broken lookup means a fresh session — the pre-F-10 outcome — not a 500."""
        store, client = _bq_store()
        client.query.side_effect = RuntimeError("BigQuery is having a day")
        self.assertEqual(store.get(AGENT, SESSION), (None, None, 0))


class TestBigQuerySessionStoreWrites(unittest.TestCase):

    def test_record_appends_the_row(self):
        store, client = _bq_store()
        store.record(session_id=SESSION, agent_id="a", interaction_id="int-1")
        store.close()                                  # drains the write pool
        client.insert_rows_json.assert_called_once()
        table, rows = client.insert_rows_json.call_args[0]
        self.assertEqual(table, "p.d.t")
        self.assertEqual(rows[0]["session_id"], SESSION)
        self.assertEqual(store.stats()["writes_ok"], 1)

    def test_per_row_rejections_are_counted_not_swallowed(self):
        """insert_rows_json reports row errors in its RETURN value; it does not raise.

        Missing this is how a telemetry table ends up quietly empty.
        """
        store, client = _bq_store()
        client.insert_rows_json.return_value = [
            {"index": 0, "errors": [{"reason": "invalid", "message": "bad JSON column"}]}
        ]
        store.record(session_id=SESSION)
        store.close()
        self.assertEqual(store.stats()["writes_failed"], 1)
        self.assertEqual(store.stats()["writes_ok"], 0)

    def test_a_throwing_insert_never_reaches_the_turn(self):
        store, client = _bq_store()
        client.insert_rows_json.side_effect = RuntimeError("permission denied")
        store.record(session_id=SESSION)               # must not raise
        store.close()
        self.assertEqual(store.stats()["writes_failed"], 1)


# --- backend selection --------------------------------------------------------

class TestBuildSessionStore(unittest.TestCase):

    def test_memory_backend_when_asked(self):
        with mock.patch.object(ss, "SESSION_STORE_BACKEND", "memory"):
            self.assertIsInstance(ss.build_session_store(), ss.InMemorySessionStore)

    def test_bigquery_backend_by_default(self):
        with mock.patch.object(ss, "SESSION_STORE_BACKEND", "bigquery"), \
             mock.patch("google.cloud.bigquery.Client", return_value=_fake_bq_client()):
            self.assertEqual(ss.build_session_store().backend, "bigquery")

    def test_falls_open_to_memory_when_bigquery_is_unavailable(self):
        """The bridge must start even with no telemetry.

        This is also the silent-misconfiguration path called out in
        a2a_bridge/requirements.txt: a container built without
        google-cloud-bigquery lands here, starts green, and leaves F-10 live.
        """
        with mock.patch.object(ss, "SESSION_STORE_BACKEND", "bigquery"), \
             mock.patch("google.cloud.bigquery.Client",
                        side_effect=ImportError("no google-cloud-bigquery")):
            store = ss.build_session_store()
        self.assertIsInstance(store, ss.InMemorySessionStore)
        self.assertEqual(store.backend, "memory")


if __name__ == "__main__":
    unittest.main(verbosity=2)

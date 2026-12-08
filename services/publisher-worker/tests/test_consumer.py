import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


WORKER_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKER_ROOT))

import consumer  # noqa: E402


class PublisherConsumerTests(unittest.TestCase):
    def test_ignores_unrelated_events(self) -> None:
        with patch("consumer.execute_publication_attempt") as execute:
            consumer._handle({"event_type": "visionflow.workflow_run.state_changed.v1", "payload": '{"to_state":"APPROVED"}'})
        execute.assert_not_called()

    def test_ignores_publishing_state_event_because_attempt_owns_the_lease(self) -> None:
        with patch("consumer.execute_publication_attempt") as execute:
            consumer._handle({"event_type": "visionflow.workflow_run.state_changed.v1", "payload": '{"to_state":"PUBLISHING","workflow_run_id":"run-1","organization_id":"org-1"}'})
        execute.assert_not_called()

    def test_ignores_publishing_audit_event_without_execution_payload(self) -> None:
        consumer._handle({"event_type": "visionflow.workflow_run.state_changed.v1", "payload": '{"to_state":"PUBLISHING","workflow_run_id":"run-1"}'})

    def test_executes_a_tenant_scoped_publication_attempt(self) -> None:
        with patch("consumer.execute_publication_attempt") as execute_attempt:
            consumer._handle({"event_type": "visionflow.publication_attempt.requested.v1", "payload": '{"publication_attempt_id":"attempt-1","organization_id":"org-1"}'})
        execute_attempt.assert_called_once_with("attempt-1", "org-1")

    def test_rejects_publication_attempt_without_organization(self) -> None:
        with self.assertRaisesRegex(ValueError, "tenant-scoped"):
            consumer._handle({"event_type": "visionflow.publication_attempt.requested.v1", "payload": '{"publication_attempt_id":"attempt-1"}'})

    def test_busy_lease_keeps_event_pending_without_charging_a_retry(self) -> None:
        client = Mock()
        with patch("consumer._handle", side_effect=consumer.PublicationLeaseActive):
            consumer._process(client, "1-0", {})
        self.assertEqual(client.mock_calls, [])

    def test_terminal_receipt_failure_preserves_event_for_reclaim(self) -> None:
        client = Mock()
        client.incr.return_value = consumer.MAX_ATTEMPTS
        event = {"event_type": "visionflow.publication_attempt.requested.v1",
                 "payload": '{"publication_attempt_id":"attempt-1","organization_id":"org-1"}'}
        with patch("consumer._handle", side_effect=RuntimeError), patch(
            "consumer.record_publication_attempt_failure", side_effect=OSError,
        ) as record:
            consumer._process(client, "1-0", event)
        record.assert_called_once_with("attempt-1", "org-1", "RUNTIMEERROR")
        client.xack.assert_not_called()
        client.pipeline.assert_not_called()


if __name__ == "__main__":
    unittest.main()

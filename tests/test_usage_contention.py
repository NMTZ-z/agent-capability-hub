"""Multi-process first-write idempotency for the disposable usage database."""
import multiprocessing
from pathlib import Path
import tempfile
import unittest

from ach.feedback import UsageStore, record_usage_report
from ach.registry.indexer import index_library
from ach.registry.store import CapabilityStore
from tests.test_planning import write_formal_skill


def _report_same_event(root, event_id, gate, output):
    try:
        gate.wait(timeout=10)
        output.put(record_usage_report(
            Path(root), capability_id="quill", capability_type="skill",
            agent="pilot-agent", usage_mode="pilot", outcome="success", event_id=event_id,
        ))
    except Exception as error:
        output.put({"ok": False, "status": "exception", "reason": type(error).__name__ + ": " + str(error)})


class UsageContentionTests(unittest.TestCase):
    def test_simultaneous_first_reports_are_idempotent_across_processes(self):
        with tempfile.TemporaryDirectory(prefix="ach-usage-contention-") as temporary:
            root = Path(temporary)
            write_formal_skill(root, "quill")
            with CapabilityStore(root / "registry/capabilities.db") as catalog:
                catalog.rebuild(index_library(root))

            count, event_id = 10, "simultaneous-first-write"
            context = multiprocessing.get_context("spawn")
            gate, output = context.Barrier(count), context.Queue()
            workers = [context.Process(
                target=_report_same_event,
                args=(str(root), event_id, gate, output),
            ) for _ in range(count)]
            try:
                for worker in workers:
                    worker.start()
                results = [output.get(timeout=20) for _ in workers]
            finally:
                for worker in workers:
                    worker.join(timeout=20)
                for worker in workers:
                    if worker.is_alive():
                        worker.terminate()
                        worker.join(timeout=5)
                output.close()
                output.join_thread()

            self.assertTrue(all(worker.exitcode == 0 for worker in workers))
            self.assertEqual(sum(result.get("ok") is True and result["status"] == "recorded"
                                 for result in results), 1, results)
            self.assertEqual(sum(result.get("ok") is True and result["status"] == "duplicate"
                                 for result in results), count - 1, results)
            self.assertFalse([result for result in results if result.get("ok") is not True], results)
            with UsageStore(root / "registry/usage.db") as store:
                self.assertIsNotNone(store.get(event_id))
                self.assertEqual(store.metrics()["events"], 1)

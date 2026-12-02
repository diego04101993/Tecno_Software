"""Local supervisor tests. Only Docker I/O, the ledger and ingress are substituted."""

from contextlib import nullcontext, redirect_stderr
from datetime import datetime, timezone
from io import StringIO
import json
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from edge_boot import ColdStart
from gates import DockerProbe
from release_state import Stop
from routectl import BLUE_PAIR
from test_legacy_blue import BOOT_ID
from test_legacy_epoch import EpochWire


SECRET = "sensitive-fixture-value-must-not-appear"


class LegacyBlueDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.ready = {}
        self.rows = []
        for number, role in enumerate(("api", "frontend"), 1):
            identity = {"container_id": str(number) * 64, "image_id": "sha256:" + str(number + 2) * 64,
                        "pid": number, "started_at": "2026-11-26T10:00:00.000000000Z", "restart_count": 0}
            self.ready[role] = {"identity": identity}
            self.rows.append({
                "Id": identity["container_id"], "Image": identity["image_id"], "RestartCount": 0,
                "Config": {"Env": ["PASSWORD=" + SECRET]},
                "State": {"Pid": number, "StartedAt": identity["started_at"], "Running": True,
                          "Status": "running", "OOMKilled": False, "Paused": False, "Restarting": False,
                          "Dead": False, "Health": {"Status": "healthy", "Log": [{"Output": SECRET}]}},
            })
        self.state = {"routing": {"active": dict(BLUE_PAIR), "generation": 22},
                      "slots": {"BLUE": {"ready": self.ready}},
                      "legacy_blue": {"runtime_epochs": {"api": {"boot_id": BOOT_ID}}}}
        context = [{"Endpoints": {"docker": {"Host": "unix:///qa.sock"}}}]
        with patch.object(DockerProbe, "_json", return_value=context):
            probe = DockerProbe({})
        self.boot = Mock(return_value=BOOT_ID)
        probe.legacy_engine_boot_id = self.boot
        self.wire = EpochWire()
        self.wire.admitted = True
        self.store = Mock()
        self.store.load.return_value = self.state
        self.monitor = ColdStart(SimpleNamespace(
            probe=probe, edge=self.wire, store=self.store, _locked=nullcontext))
        self.docker = self.enterContext(patch("gates.subprocess.run"))
        self.docker.side_effect = self.inspect
        self.output = StringIO()

    def inspect(self, argv, **kwargs):
        expected_ids = [self.ready[role]["identity"]["container_id"] for role in ("api", "frontend")]
        self.assertEqual(argv, ["docker", "--context", "default", "container", "inspect", *expected_ids])
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.rows).encode())

    def rejected(self, code, *, inspect_reads=1):
        previous_reads = self.docker.call_count
        with redirect_stderr(self.output), self.assertRaises(Stop) as caught:
            self.monitor.monitor_legacy_blue()
        self.assertEqual(str(caught.exception), code)
        self.assertFalse(self.wire.admitted)
        self.assertEqual(self.docker.call_count, previous_reads + inspect_reads)
        raw = self.output.getvalue()
        self.assertNotIn(SECRET, raw)
        self.assertNotIn('"Config"', raw)
        self.assertNotIn('"Log"', raw)
        event = json.loads(raw)
        self.assertEqual(event["event"], "legacy_blue_monitor_closed")
        self.assertEqual(event["code"], code)
        self.assertEqual(event["generation"], 22)
        self.assertEqual(event["slot"], "BLUE")
        self.assertTrue(event["stage"])
        return event

    def test_last_complete_pass_and_first_mismatch_are_from_the_original_cycles(self):
        begin = datetime.now(timezone.utc)
        self.monitor.monitor_legacy_blue()
        self.state["routing"]["active"] = {"api": "GREEN", "frontend": "BLUE"}
        self.monitor.monitor_legacy_blue()
        self.state["routing"]["active"] = dict(BLUE_PAIR)
        self.monitor.monitor_legacy_blue()
        end = datetime.now(timezone.utc)
        self.assertEqual(self.docker.call_count, 2)
        # Docker's response order need not match READY order.
        self.rows.reverse()
        self.rows[0]["State"]["Health"]["Status"] = "unhealthy"
        event = self.rejected("LEGACY_BLUE_DRIFT")
        self.assertEqual((event["sequence"], event["last_success"]["sequence"]), (3, 2))
        when = datetime.fromisoformat(event["last_success"]["utc"].replace("Z", "+00:00"))
        self.assertLessEqual(begin, when)
        self.assertLessEqual(when, end)
        self.assertIsInstance(event["last_success"]["monotonic_ns"], int)
        self.assertEqual((event["role"], event["field"], event["expected"], event["observed"]),
                         ("frontend", "State.Health.Status", "healthy", "unhealthy"))
        self.monitor.monitor_legacy_blue()
        self.assertEqual(self.docker.call_count, 3)

    def test_absent_health_status_identifies_key_and_role(self):
        del self.rows[0]["State"]["Health"]["Status"]
        event = self.rejected("LEGACY_BLUE_DRIFT")
        self.assertEqual(event["sequence"], 1)
        self.assertIsNone(event["last_success"])
        self.assertEqual((event["role"], event["field"], event["expected"], event["observed"]),
                         ("api", "State.Health.Status", "healthy", {"missing": True}))
        self.assertEqual(event["error_class"], "KeyError")

    def test_absent_paused_is_distinct_from_false(self):
        del self.rows[1]["State"]["Paused"]
        event = self.rejected("LEGACY_BLUE_DRIFT")
        self.assertEqual((event["role"], event["field"], event["expected"], event["observed"]),
                         ("frontend", "State.Paused", False, {"missing": True}))

    def test_unreadable_docker_preserves_reattest_code_and_exception_class(self):
        self.docker.side_effect = subprocess.TimeoutExpired([SECRET], 15, stderr=SECRET.encode())
        event = self.rejected("STOP_REATTEST_REQUIRED")
        self.assertIsNone(event["role"])
        self.assertEqual(event["error_class"], "TimeoutExpired")

    def test_invalid_json_is_distinct_from_a_docker_timeout(self):
        self.docker.side_effect = None
        self.docker.return_value = subprocess.CompletedProcess([], 0, stdout=b"{" + SECRET.encode())
        event = self.rejected("LEGACY_BLUE_DRIFT")
        self.assertEqual(event["error_class"], "JSONDecodeError")
        self.assertIsNone(event["role"])

    def test_pid_drift_wins_before_unhealthy(self):
        self.rows[1]["State"].update(Pid=9234, Health={"Status": "starting"})
        event = self.rejected("STOP_REATTEST_REQUIRED")
        self.assertEqual((event["role"], event["field"], event["expected"], event["observed"]),
                         ("frontend", "State.Pid", 2, 9234))

    def test_missing_member_of_epoch_tuple_preserves_original_error_code(self):
        self.rows[0]["State"]["Pid"] = 9235
        del self.rows[0]["State"]["StartedAt"]
        event = self.rejected("LEGACY_BLUE_DRIFT")
        self.assertEqual((event["role"], event["field"], event["error_class"]),
                         ("api", "State.StartedAt", "KeyError"))

    def test_first_rejected_flag_is_reported(self):
        self.rows[0]["State"].update(Running=False, Status="exited", OOMKilled=True)
        event = self.rejected("LEGACY_BLUE_DRIFT")
        self.assertEqual((event["role"], event["field"], event["expected"], event["observed"]),
                         ("api", "State.Running", True, False))

    def test_untrusted_guard_values_cannot_leak_into_the_journal(self):
        self.rows[0]["State"]["Health"]["Status"] = {"private": SECRET}
        event = self.rejected("LEGACY_BLUE_DRIFT")
        self.assertEqual(event["field"], "State.Health.Status")
        self.assertEqual(event["error_class"], "TypeError")
        self.assertNotIn("private", self.output.getvalue())

    def test_additional_inspect_fields_are_neither_a_rejection_nor_diagnostic_data(self):
        self.rows[0]["State"]["ExtraDiagnosticData"] = {"contents": SECRET}
        self.rows[1]["CustomerData"] = SECRET
        self.monitor.monitor_legacy_blue()
        self.assertTrue(self.wire.ingress_open())
        self.rows[0]["State"]["Health"]["Status"] = "unhealthy"
        self.rejected("LEGACY_BLUE_DRIFT")
        self.assertNotIn("ExtraDiagnosticData", self.output.getvalue())
        self.assertNotIn("CustomerData", self.output.getvalue())

    def test_wrong_inspect_cardinality_precedes_container_fields(self):
        self.rows = [{}]
        event = self.rejected("LEGACY_BLUE_DRIFT")
        self.assertEqual((event["field"], event["expected"], event["observed"]),
                         ("container_count", 2, 1))

    def test_replaced_container_id_reports_exact_set_from_inspect(self):
        original = [row["Id"] for row in self.rows]
        self.rows[1]["Id"] = "f" * 64
        event = self.rejected("LEGACY_BLUE_DRIFT")
        self.assertEqual(event["field"], "Id")
        self.assertCountEqual(event["expected"], original)
        self.assertCountEqual(event["observed"], [original[0], self.rows[1]["Id"]])
        self.assertEqual(event["role"], "frontend")

    def test_changed_host_boot_reports_both_ids_before_inspecting_docker(self):
        different_boot = "d754351e-67a3-40af-824d-363cb597db89"
        self.boot.return_value = different_boot
        event = self.rejected("STOP_REATTEST_REQUIRED", inspect_reads=0)
        self.assertEqual((event["field"], event["expected"], event["observed"]),
                         ("boot_id", BOOT_ID, different_boot))
        self.boot.assert_called_once_with()

    def test_failed_diagnostic_write_happens_after_close_and_preserves_code(self):
        self.rows[0]["State"]["Pid"] += 10
        admission_during_write = []

        def fail_write(_):
            admission_during_write.append(self.wire.ingress_open())
            raise OSError("QA journal unavailable")

        sink = Mock()
        sink.write.side_effect = fail_write
        with redirect_stderr(sink), self.assertRaises(Stop) as caught:
            self.monitor.monitor_legacy_blue()
        self.assertEqual(str(caught.exception), "STOP_REATTEST_REQUIRED")
        self.assertTrue(admission_during_write)
        self.assertFalse(any(admission_during_write))
        self.assertFalse(self.wire.ingress_open())
        self.assertEqual(self.docker.call_count, 1)

    def test_supervisor_continues_with_closed_admission_when_journal_stays_broken(self):
        self.rows[1]["State"]["Health"]["Status"] = "unhealthy"
        self.monitor.controller.probe.legacy_blue_endpoint = "qa-fixture"
        sink = Mock()
        sink.write.side_effect = BrokenPipeError("QA journal closed")
        token = (BOOT_ID + "\n").encode()
        with (redirect_stderr(sink), patch.object(self.wire, "boot_token", return_value=token) as boot,
              patch.object(self.monitor, "_supervise_boot") as startup,
              patch("edge_boot.sleep", side_effect=[None, StopIteration])):
            with self.assertRaises(StopIteration):
                self.monitor.supervise()
        startup.assert_called_once_with(token)
        self.assertEqual(boot.call_count, 2)
        self.assertEqual(self.docker.call_count, 1)
        self.store.load.assert_called_once_with()
        self.assertFalse(self.wire.ingress_open())
        diagnostic, alarm = [call.args[0] for call in sink.write.call_args_list]
        self.assertEqual(json.loads(diagnostic)["code"], "LEGACY_BLUE_DRIFT")
        self.assertEqual(alarm, "INGRESS_READY=NO LEGACY_BLUE_DRIFT")


if __name__ == "__main__":
    unittest.main()

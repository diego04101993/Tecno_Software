"""Recover the committed Edge configuration while ingress is closed."""

import copy
import json
import re
import sys
from pathlib import Path
from time import monotonic, monotonic_ns, sleep

from gates import legacy_blue_failure_detail
from release_state import ROLES, Stop, decode, digest, edge_config_revision, now, require, validate_hash, validate_release
from routectl import ADMIN_ADDRESS, BLUE_PAIR, RouteConfig


BOOTSTRAP = decode(Path(__file__).with_name("edge-bootstrap.json").read_bytes())
require(BOOTSTRAP == {"admin": {"config": {"persist": False}, "listen": ADMIN_ADDRESS}},
        "UNSAFE_EDGE_BOOTSTRAP")

INGRESS_GUARD = {
    "match": [{"not": [{"file": {"root": "/run/bgv2", "try_files": ["/ingress-ready"]}}]}],
    "handle": [{"handler": "static_response", "status_code": 503}],
    "terminal": True,
}


def validate_ingress_guard(config):
    for name in ("public", "redirect"):
        require(config["apps"]["http"]["servers"][name]["routes"][0] == INGRESS_GUARD,
                "EDGE_INGRESS_GUARD_MISSING")


def gated_config(config):
    result = copy.deepcopy(config)
    for name in ("public", "redirect"):
        result["apps"]["http"]["servers"][name]["routes"].insert(0, copy.deepcopy(INGRESS_GUARD))
    return result


def preview_config(config):
    result = copy.deepcopy(config)
    result["admin"]["config"] = {"persist": False}
    http = result["apps"]["http"]
    for name in ("public", "redirect"):
        del http["servers"][name]
    # The initial legacy handoff starts Edge while the historical ingress
    # still owns the shared certificate store. Private previews must not
    # acquire, renew or write any public certificate in that interval.
    if RouteConfig(config).targets["api", "BLUE"] != "backend-blue:8000":
        result["storage"] = {"module": "file_system", "root": "/config/preview-tls"}
        result["apps"]["pki"] = {"certificate_authorities": {"local": {"install_trust": False}}}
        result["apps"]["tls"] = {"automation": {"policies": [{"issuers": [{"module": "internal"}]}]}}
    return result


from generation_interlock import generation_allowed

class ColdStart:
    def __init__(self, controller):
        self.controller = controller
        self.edge = controller.edge
        self.store = controller.store
        self._blue_sequence = 0
        self._last_blue_success = None

    def _config(self, config):
        result = RouteConfig(config, self.edge.hosts)
        validate_ingress_guard(result.config)
        return result

    def _baseline(self, config):
        baseline = self._config(config)
        require(baseline.generation == 0 and baseline.active == BLUE_PAIR, "BASELINE_CONFIG_MISMATCH")
        return baseline

    def _load(self, config, etag, *, on_patch=None):
        status = self.edge.patch(config, etag)
        require(status != 412, "EDGE_ETAG_COLLISION")
        require(200 <= status < 300, "EDGE_BOOT_LOAD_REJECTED")
        if on_patch is not None:
            on_patch()
        effective, new_etag = self.edge.raw_effective()
        require(effective == config, "EDGE_BOOT_EFFECTIVE_MISMATCH")
        return new_etag

    def preview(self, config):
        with generation_allowed(self.controller):
            return self._authorized_preview(config)

    def _authorized_preview(self, config):
        baseline = self._baseline(config)
        with self.controller._locked():
            require(self.store.load(allow_missing=True) is None, "ALREADY_INITIALIZED")
            self.edge.close_ingress()
            effective, etag = self.edge.raw_effective()
            staged = preview_config(baseline.config)
            require(effective in (BOOTSTRAP, staged), "STOP_AMBIGUOUS")
            if effective != staged:
                self._load(staged, etag)
            return {"ingress_ready": False, "preview": "BLUE", "baseline_hash": baseline.hash}

    def initialize(self, config, release, receipts_by_role, baseline_hash):
        with generation_allowed(self.controller):
            return self._authorized_initialize(config, release, receipts_by_role, baseline_hash)

    def _authorized_initialize(self, config, release, receipts_by_role, baseline_hash):
        baseline = self._baseline(config)
        validate_release(release)
        validate_hash(baseline_hash)
        require(baseline.hash == baseline_hash, "BASELINE_CONFIG_MISMATCH")
        require(isinstance(receipts_by_role, dict) and set(receipts_by_role) == set(ROLES),
                "READY_RECEIPTS_REQUIRED")
        with self.controller._locked():
            require(self.store.load(allow_missing=True) is None, "ALREADY_INITIALIZED")
            self.edge.close_ingress()
            effective, _ = self.edge.raw_effective()
            require(effective == preview_config(config), "EDGE_PRIVATE_PREVIEW_REQUIRED")
            state = self.controller._initial_state(release, receipts_by_role, baseline.hash)
            self.controller._verify_route_bindings(state, baseline)
            self.controller._verify_targets(state, BLUE_PAIR, route_config=baseline)
            self.store.seal_config(baseline.config)
            self.store.save(state)
            return state

    def _read_autosave(self):
        try:
            raw = self.edge.read_autosave()
        except FileNotFoundError:
            return None
        return self._parse_autosave(raw)

    def _parse_autosave(self, raw):
        if raw is None:
            return None
        try:
            saved = decode(raw)
        except Stop as exc:
            require(str(exc) in ("INVALID_JSON", "DUPLICATE_JSON_KEY", "INVALID_JSON_CONSTANT"),
                    "STOP_AMBIGUOUS")
            return None
        try:
            return self._config(saved)
        except (Stop, KeyError, IndexError, TypeError):
            # Parseable but unknown config is evidence, not a missing file.
            raise Stop("STOP_AMBIGUOUS") from None

    def _committed(self, state):
        routing = state["routing"]
        config = self._config(self.store.load_config(routing["config_hash"]))
        require(config.generation == routing["generation"] and config.active == routing["active"],
                "STOP_AMBIGUOUS")
        self.controller._require_legacy_binding(state, config)
        self.controller._verify_route_bindings(state, config)
        return config

    def _reconcile_journal(self, state, committed, saved):
        pending = state["pending"]
        if pending is None:
            if saved is None or saved.hash == committed.hash:
                return "COMMITTED"
            route_ancestors = {row["intent"]["previous_hash"] for row in state["history"] if "intent" in row}
            config_ancestors = {row["event"]["previous_hash"] for row in state["history"]
                                if "event" in row and row["result"] == "COMMITTED"}
            older_route = saved.generation < committed.generation and saved.hash in (route_ancestors | config_ancestors)
            older_config = (saved.generation == committed.generation and saved.active == committed.active
                            and saved.hash in config_ancestors)
            require((older_route or older_config) and self.store.load_config(saved.hash) == saved.config,
                    "STOP_AMBIGUOUS")
            return "RESTORED_COMMITTED"
        require(pending.get("event", {}).get("type") not in ("EDGE_TOPOLOGY_ADOPT", "EDGE_TOPOLOGY_RESTORE"), "STOP_AMBIGUOUS")
        with generation_allowed(self.controller):
            return self._permitted_pending(state, saved, committed, pending)

    def _permitted_pending(self, state, saved, committed, pending):
        if "event" in pending:
            return self._reconcile_edge_config_journal(state, saved)
        intent = pending["intent"]
        if pending["stage"] in ("PREPARED", "REJECTED"):
            require(saved is None or saved.hash == committed.hash, "STOP_AMBIGUOUS")
            self.controller._record(state, "ROLLED_BACK")
            return "ROLLBACK"
        require(pending["stage"] == "DISPATCHED" and saved is not None and saved.hash == intent["next_hash"]
                and saved.generation == intent["generation"] and saved.active == intent["to_slot"]
                and self.store.load_config(saved.hash) == saved.config, "STOP_AMBIGUOUS")
        try:
            self.controller._verify_promotion(state, intent["operation"], saved.active)
            self.controller._verify_route_bindings(state, saved)
        except Stop:
            self.controller._record(state, "COMMITTED_FAILED")
            raise Stop("SWITCH_IDENTITY_CHECK_FAILED") from None
        self.controller._record(state, "COMMITTED")
        return "COMMIT"

    def _reconcile_edge_config_journal(self, state, saved):
        from release_state import TOPOLOGY_EVENTS
        require(state["pending"]["event"]["type"] not in TOPOLOGY_EVENTS, "STOP_AMBIGUOUS")
        previous, candidate = self.controller._sealed_edge_config_event(state)
        require(saved is not None, "STOP_AMBIGUOUS")
        effective, etag = self.edge.raw_effective()
        effective_hash = digest(effective)
        pending = state["pending"]
        start_boot = pending["event"]["edge_boot_id"]
        current_boot = self.controller._edge_boot_id()
        fresh_bootstrap = (effective_hash == digest(BOOTSTRAP) and start_boot is not None
                           and current_boot is not None and current_boot != start_boot)
        before_dispatch = pending["stage"] in ("PREPARED", "REJECTED")
        if saved.hash == previous.hash and (fresh_bootstrap or before_dispatch and effective_hash == previous.hash):
            # A proven new Caddy boot cannot apply a PATCH left in the old process.
            self.controller._record_edge_config(state, "ROLLED_BACK")
            return "ROLLBACK"
        require(pending["stage"] == "DISPATCHED" and saved.hash == candidate.hash
                and (fresh_bootstrap or effective_hash == candidate.hash), "STOP_AMBIGUOUS")
        if fresh_bootstrap:
            self._load(candidate.config, etag)
        return self.controller._reconcile_edge_config(state, must_commit=True)["result"]

    def recover(self, expected_boot=None):
        with self.controller._locked():
            if expected_boot is not None:
                require(self.edge.boot_token() == expected_boot, "EDGE_BOOT_CHANGED")
            self.edge.close_ingress()
            state = self.store.load()
            from topology_event import verify_native_endpoint
            verify_native_endpoint(self.edge, state)
            committed = self._committed(state)
            saved = self._read_autosave()
            legacy = state.get("legacy_blue")
            if legacy is not None and state["pending"] is not None:
                require(self.controller.probe.legacy_engine_boot_id() == legacy["runtime_epochs"]["api"]["boot_id"],
                        "LEGACY_BLUE_REATTEST_SCOPE_NOT_SAFE")
            outcome = self._reconcile_journal(state, committed, saved)
            desired = self._committed(state)
            effective, etag = self.edge.raw_effective()
            staged = preview_config(committed.config)
            expected = (BOOTSTRAP, staged, committed.config, desired.config)
            require(effective in expected, "STOP_AMBIGUOUS")
            reattestation = self.controller.reattest_legacy_blue_after_host_reboot(state)
            self.controller._verify_targets(state, desired.active, route_config=desired)
            if legacy is not None and effective == staged:
                # Retire the scratch CA and its in-memory certs before loading
                # the same SNI names from historical storage. Admission stays closed.
                etag = self._load(BOOTSTRAP, etag)
                effective = BOOTSTRAP
            if effective != desired.config:
                self._load(desired.config, etag)
            require(self.edge.persisted().hash == desired.hash, "EDGE_BOOT_AUTOSAVE_MISMATCH")
            require(self.store.load() == state, "EDGE_BOOT_STATE_CHANGED")
            self.edge.open_ingress(desired.hash)
            result = {"ingress_ready": True, "generation": desired.generation, "result": outcome}
            if "edge_config_revision" in state:
                result["edge_config_revision"] = edge_config_revision(state)
            if reattestation is not None:
                result["legacy_blue_reattest"] = reattestation
            return result

    def close(self):
        with self.controller._locked():
            self.edge.close_ingress()
        return {"ingress_ready": False}

    @staticmethod
    def _write_blue_notice(message):
        # Both the diagnostic and the existing one-line alarm use the journal.
        # A closed or broken stderr must not terminate the supervisor after a rejection.
        try:
            print(message, file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass

    def monitor_legacy_blue(self):
        """Close an admitted legacy pair if Docker restarts it on the same boot."""
        with self.controller._locked():
            if not self.edge.ingress_open():
                return
            generation = None
            stage = "load_state"
            try:
                state = self.store.load()
                if state["routing"]["active"] != BLUE_PAIR:
                    return
                generation = state["routing"]["generation"]
                stage = "ready"
                legacy = state["legacy_blue"]
                self.controller.probe.verify_legacy_runtime_running(state["slots"]["BLUE"]["ready"],
                                                                    legacy["runtime_epochs"]["api"])
            except (Stop, OSError, KeyError) as exc:
                self.edge.close_ingress()
                self._blue_sequence += 1
                code = str(exc) if isinstance(exc, Stop) else "LEGACY_BLUE_MONITOR_FAILED"
                reattest = code == "SLOT_READ_ONLY_INSPECTION_FAILED"
                if reattest:
                    code = "STOP_REATTEST_REQUIRED"
                try:
                    detail = legacy_blue_failure_detail(exc, stage)
                    event = {"event": "legacy_blue_monitor_closed", "slot": "BLUE", "generation": generation,
                             "sequence": self._blue_sequence, "last_success": self._last_blue_success,
                             "utc": now(), "monotonic_ns": monotonic_ns(), "code": code, **detail}
                    self._write_blue_notice(json.dumps(event, allow_nan=False))
                except Exception:
                    # Best effort, after closing. A journal failure must not replace the guard error.
                    pass
                if reattest:
                    raise Stop(code) from None
                raise
            self._blue_sequence += 1
            self._last_blue_success = {"sequence": self._blue_sequence, "generation": generation,
                                       "utc": now(), "monotonic_ns": monotonic_ns()}

    def supervise(self):
        """Run on the host across Edge process boots, never admitting an uncertain generation."""
        seen = None
        while True:
            try:
                boot = self.edge.boot_token()
                require(re.fullmatch(rb"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\n", boot),
                        "INVALID_EDGE_BOOT_ID")
            except (OSError, Stop):
                sleep(1)
                continue
            if boot != seen:
                seen = boot
                try:
                    self._supervise_boot(boot)
                except Stop as exc:
                    print(f"INGRESS_READY=NO {exc}", file=sys.stderr, flush=True)
                except OSError:
                    print("INGRESS_READY=NO EDGE_BOOT_IO_FAILED", file=sys.stderr, flush=True)
            if getattr(self.controller.probe, "legacy_blue_endpoint", None) is not None:
                try:
                    self.monitor_legacy_blue()
                except Stop as exc:
                    if str(exc) != "ROUTECTL_WRITER_LOCKED":
                        self._write_blue_notice(f"INGRESS_READY=NO {exc}")
                except (OSError, KeyError):
                    self._write_blue_notice("INGRESS_READY=NO LEGACY_BLUE_MONITOR_FAILED")
            sleep(1)

    def _supervise_boot(self, boot):
        admin_deadline = monotonic() + 30
        recovery_deadline = monotonic() + 120
        while monotonic() < recovery_deadline and self.edge.boot_token() == boot:
            try:
                self.edge.raw_effective()
            except Stop as exc:
                require(str(exc) == "EDGE_READ_FAILED", str(exc))
                require(monotonic() < admin_deadline, "EDGE_ADMIN_START_TIMEOUT")
                sleep(0.5)
                continue
            # A service restarted after verified admission does not interrupt
            # normal runtime routing. A new Edge boot removes this marker.
            if self.edge.ingress_open():
                return
            try:
                result = self.recover(expected_boot=boot)
            except Stop as exc:
                if str(exc) not in ("ROUTECTL_WRITER_LOCKED", "LEGACY_BLUE_REBOOT_SERVICES_STARTING"):
                    raise
                sleep(0.5)
                continue
            reattestation = result.get("legacy_blue_reattest")
            event = f" {reattestation}" if reattestation is not None else ""
            print(f"INGRESS_READY=YES GENERATION={result['generation']} "
                  f"EDGE_CONFIG_REVISION={result.get('edge_config_revision', 0)}{event}", flush=True)
            return
        raise Stop("EDGE_BOOT_CHANGED" if self.edge.boot_token() != boot else "EDGE_CLOSED_RECOVERY_TIMEOUT")

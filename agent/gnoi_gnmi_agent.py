import json
import sys
import os
import time
import logging
from concurrent import futures
import grpc

# PROJECT_DIR is the repo root (parent of agent/).
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Make proto/ a top-level import root. gnmi_pb2.py internally does
# "from github.com.openconfig... import gnmi_ext_pb2", which only resolves
# if proto/ itself is on sys.path (so that github/ is a top-level package
# and gnmi_ext_pb2 lives under github/com/openconfig/gnmi/proto/gnmi_ext/).
sys.path.insert(0, PROJECT_DIR)
sys.path.insert(0, os.path.join(PROJECT_DIR, "proto"))

# Standard ONF gNMI stubs (top-level, because proto/ is on sys.path).
import gnmi_pb2
import gnmi_pb2_grpc

# Custom gNOI switching stubs (also top-level from proto/).
import quantum_gnoi_switching_pb2
import quantum_gnoi_switching_pb2_grpc

# Driver lives in the repo root, importable via PROJECT_DIR.
from driver.gnoi_driver import OpticalMatrixDriver

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')


# ---------------------------------------------------------------------------
# Standard ONF gNMI service implementation
#
# This server speaks the standard gNMI 0.9.0 protocol as generated from
# openconfig/gnmi v0.9.1 gnmi.proto. It is wire-compatible with gnmic and
# with the standard gNMI client used by the terminal benchmark
# (tests/gnmi_daemon.py).
#
# Leaves, as in the model plugin of onos-config:
#     /switching/state                 "enabled" or "disabled"
#     /switching/rate-pattern          configuration:holding_us,...@start_time_ns or "none"
#     /switching/rate-pattern-status   read only, in JSON
# ---------------------------------------------------------------------------
class QuantumGnmiServicer(gnmi_pb2_grpc.gNMIServicer):
    def __init__(self, driver):
        self.driver = driver
        # Advertise our models and encodings. Using the standard enums so
        # gnmic and pygnmi display them correctly instead of raw ASCII codes.
        self.supported_models = [
            gnmi_pb2.ModelData(
                name="openconfig-interfaces",
                organization="OpenConfig working group",
                version="2017-07-14",
            ),
            gnmi_pb2.ModelData(
                name="controller-quantum-switching",
                organization="Quantum SDN Project",
                version="2027-01-01",
            ),
        ]
        self.supported_encodings = [
            gnmi_pb2.Encoding.JSON,
            gnmi_pb2.Encoding.JSON_IETF,
            gnmi_pb2.Encoding.PROTO,
        ]

    # -- Capabilities ------------------------------------------------------
    def Capabilities(self, request, context):
        logging.info("gNMI Capabilities request")
        return gnmi_pb2.CapabilityResponse(
            supported_models=self.supported_models,
            supported_encodings=self.supported_encodings,
            gNMI_version="0.9.0",
        )

    # -- Get ---------------------------------------------------------------
    def _read(self, leaf):
        if leaf == "state":
            return gnmi_pb2.TypedValue(string_val="enabled" if self.driver.state else "disabled")
        if leaf == "rate-pattern":
            return gnmi_pb2.TypedValue(string_val=self.driver.rate_pattern.text)
        if leaf == "rate-pattern-status":
            status = self.driver.pattern_status()
            return gnmi_pb2.TypedValue(json_ietf_val=json.dumps({
                k.replace("_", "-"): v if isinstance(v, bool) else str(v)
                for k, v in status.items() if k != "pattern"}).encode())
        return None

    def Get(self, request, context):
        state = gnmi_pb2.Path(elem=[gnmi_pb2.PathElem(name="switching"),
                                    gnmi_pb2.PathElem(name="state")])
        updates = []
        for path in request.path or [state]:
            val = self._read(path.elem[-1].name if path.elem else "")
            if val is None:
                context.abort(grpc.StatusCode.NOT_FOUND, "unknown path")
            updates.append(gnmi_pb2.Update(path=path, val=val))
        return gnmi_pb2.GetResponse(notification=[gnmi_pb2.Notification(
            timestamp=time.time_ns(), update=updates)])

    # -- Set ---------------------------------------------------------------
    def Set(self, request, context):
        values = {p.elem[-1].name: {"state": "disabled", "rate-pattern": "none"}.get(p.elem[-1].name)
                  for p in request.delete if p.elem}
        for u in list(request.replace) + list(request.update):
            values[u.path.elem[-1].name if u.path.elem else ""] = u.val.string_val.strip()
        logging.info(f"gNMI Set {values}")
        state, pattern = values.pop("state", None), values.pop("rate-pattern", None)
        if values or state not in (None, "enabled", "disabled"):
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "unknown path or value")

        # A rate pattern includes connecting. Otherwise, the state is set.
        try:
            if pattern not in (None, "none") or (pattern and state is None):
                self.driver.set_pattern(*self.driver.rate_pattern.parse_text(pattern))
            elif state and not self.driver.set_state(state == "enabled", pattern is None):
                context.abort(grpc.StatusCode.INTERNAL, "hardware failure, see the log of the node")
        except (ValueError, RuntimeError, OSError) as e:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(e))

        return gnmi_pb2.SetResponse(
            response=[gnmi_pb2.UpdateResult(op=gnmi_pb2.UpdateResult.DELETE, path=p)
                      for p in request.delete] +
                     [gnmi_pb2.UpdateResult(op=gnmi_pb2.UpdateResult.UPDATE, path=u.path)
                      for u in list(request.replace) + list(request.update)],
            timestamp=time.time_ns())


# ---------------------------------------------------------------------------
# Custom gNOI switching service
# ---------------------------------------------------------------------------
class QuantumGnoiSwitchingServicer(quantum_gnoi_switching_pb2_grpc.QuantumGnoiSwitchingServiceServicer):
    def __init__(self, driver):
        self.driver = driver

    def SetCrossConnect(self, request, context):
        target_state = request.state
        logging.info(f"gNOI SetCrossConnect(state={target_state})")
        success = self.driver.set_state(target_state, request.keep_pattern)
        if success:
            msg = f"Successfully set crossconnect to {target_state}"
        else:
            msg = "Hardware error: Failed to trigger MEMS matrix."

        return quantum_gnoi_switching_pb2.CrossConnectResponse(
            success=success,
            message=msg,
        )

    def GetCrossConnectStatus(self, request, context):
        logging.info("gNOI GetCrossConnectStatus")
        return quantum_gnoi_switching_pb2.StatusResponse(
            is_connected=self.driver.state,
            switch_type=self.driver.config.get("switch_type", "Unknown"),
        )

    def SetRatePattern(self, request, context):
        received = time.time_ns()
        start = 0
        try:
            slots = [(s.configuration, s.holding_ns) for s in request.slots]
            start = self.driver.set_pattern(slots, request.start_time_ns)
            success, msg = True, "Rate pattern stored" if slots else "Rate pattern stopped"
        except (ValueError, RuntimeError, OSError) as e:
            success, msg = False, str(e)
        logging.info(f"gNOI SetRatePattern({len(request.slots)} slots): {msg}")
        return quantum_gnoi_switching_pb2.RatePatternResponse(
            success=success,
            message=msg,
            received_time_ns=received,
            start_time_ns=start,
            replied_time_ns=time.time_ns(),
        )

    def GetRatePatternStatus(self, request, context):
        return quantum_gnoi_switching_pb2.RatePatternStatus(**self.driver.pattern_status())

def serve():
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    driver = OpticalMatrixDriver()

    # Register the standard gNMI servicer
    gnmi_pb2_grpc.add_gNMIServicer_to_server(
        QuantumGnmiServicer(driver), server
    )
    # Register the custom gNOI switching servicer
    quantum_gnoi_switching_pb2_grpc.add_QuantumGnoiSwitchingServiceServicer_to_server(
        QuantumGnoiSwitchingServicer(driver), server
    )

    port = "50051"
    server.add_insecure_port(f"[::]:{port}")
    server.start()
    logging.info(f"Unified standard gNMI + custom gNOI agent on port {port}")

    try:
        while True:
            time.sleep(86400)
    except KeyboardInterrupt:
        logging.info("Shutting down gRPC server...")
        server.stop(0)
        driver.release()


if __name__ == "__main__":
    serve()

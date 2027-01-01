import sys
import os

# Path resolution for root modules
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import time
import socket
import threading
import logging
import paramiko
from lxml import etree
from xml.sax.saxutils import escape

sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "proto"))
import grpc
import quantum_gnoi_switching_pb2 as pb2
import quantum_gnoi_switching_pb2_grpc as pb2_grpc

# Configure Logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - NETCONF Agent - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

NETCONF_DELIMITER = b"]]>]]>"

# The gRPC agent owns the pins and the state of the switch, so this agent only
# passes the requests to it. The three protocols then see the same state.
local_agent = pb2_grpc.QuantumGnoiSwitchingServiceStub(grpc.insecure_channel("localhost:50051"))

class NetconfServer(paramiko.ServerInterface):
    def check_channel_request(self, kind, chanid):
        if kind == 'session':
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_auth_password(self, username, password):
        if username == 'sdn' and password == 'quantum':
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_subsystem_request(self, channel, name):
        if name == 'netconf':
            return True
        return False

def handle_netconf_session(channel):
    """Handles NETCONF capability exchange and incoming XML framing."""
    hello_msg = """<hello xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">
  <capabilities>
    <capability>urn:ietf:params:netconf:base:1.0</capability>
    <capability>urn:quantum:sdn:netconf-switch?module=quantum-netconf-switch&amp;revision=2027-01-01</capability>
  </capabilities>
  <session-id>101</session-id>
</hello>"""
    
    channel.send(hello_msg.encode('utf-8') + NETCONF_DELIMITER)
    buffer = b""

    while True:
        try:
            data = channel.recv(4096)
            if not data:
                break
            
            buffer += data
            if NETCONF_DELIMITER in buffer:
                requests = buffer.split(NETCONF_DELIMITER)
                for req in requests[:-1]:
                    if req.strip():
                        process_rpc(channel, req)
                buffer = requests[-1]
                
        except Exception as e:
            logger.error(f"Session error: {e}")
            break
            
    channel.close()

STATUS_LEAVES = ("running", "start_time_ns", "changes", "mean_delay_ns", "max_delay_ns",
                 "missed", "received_time_ns", "replied_time_ns")


def send_error(channel, message_id, message):
    reply = f"""<rpc-reply message-id="{message_id}" xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">
    <rpc-error>
        <error-type>application</error-type>
        <error-tag>operation-failed</error-tag>
        <error-severity>error</error-severity>
        <error-message>{escape(message)}</error-message>
    </rpc-error>
</rpc-reply>"""
    channel.send(reply.encode('utf-8') + NETCONF_DELIMITER)


def process_rpc(channel, xml_data):
    """Parses incoming RPCs and executes them in the gRPC agent."""
    try:
        root = etree.fromstring(xml_data)
        message_id = root.get('message-id', '1')

        if root.tag.endswith('hello'):
            logger.info("Received client <hello> capabilities.")
            return

        # 1. Match <get> using local-name() to bypass ncclient namespaces
        if len(root.xpath('//*[local-name()="get"]')) > 0:
            logger.info("Executing <get> RPC to fetch hardware state.")
            
            try:
                current = local_agent.GetCrossConnectStatus(pb2.StatusRequest(), timeout=5)
                pattern_xml = ""
                if b"rate-pattern" in xml_data:
                    status = local_agent.GetRatePatternStatus(pb2.StatusRequest(), timeout=5)
                    pattern_xml = f"<rate-pattern>{status.pattern}</rate-pattern><rate-pattern-status>" + "".join(
                        f"<{k.replace('_', '-')}>{str(getattr(status, k)).lower()}</{k.replace('_', '-')}>"
                        for k in STATUS_LEAVES) + "</rate-pattern-status>"
            except grpc.RpcError as e:
                send_error(channel, message_id, f"gRPC agent: {e.code().name}")
                return

            reply = f"""<rpc-reply message-id="{message_id}" xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">
    <data>
        <netconf-switch xmlns="urn:quantum:sdn:netconf-switch">
            <switch-state>{'true' if current.is_connected else 'false'}</switch-state>
            <switch-type>{escape(current.switch_type)}</switch-type>
            {pattern_xml}
        </netconf-switch>
    </data>
</rpc-reply>"""
            channel.send(reply.encode('utf-8') + NETCONF_DELIMITER)
            return

        # 2. Match <set-netconf-switch> using local-name()
        set_switch_nodes = root.xpath('//*[local-name()="set-netconf-switch"]')
        if len(set_switch_nodes) > 0:
            set_cc = set_switch_nodes[0]
            state_nodes = set_cc.xpath('.//*[local-name()="state"]')
            state_val = state_nodes[0].text.strip().lower() == 'true' if (len(state_nodes) > 0 and state_nodes[0].text) else False
            
            logger.info(f"Executing set-netconf-switch RPC with state: {state_val}")
            keep = (set_cc.findtext("{*}keep-pattern") or "false").strip() == "true"
            try:
                r = local_agent.SetCrossConnect(
                    pb2.CrossConnectRequest(state=state_val, keep_pattern=keep), timeout=5)
            except grpc.RpcError as e:
                r = pb2.CrossConnectResponse(success=False, message=f"gRPC agent: {e.code().name}")

            reply = f"""<rpc-reply message-id="{message_id}" xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">
    <success>{'true' if r.success else 'false'}</success>
    <message>{escape(r.message)}</message>
</rpc-reply>"""
            channel.send(reply.encode('utf-8') + NETCONF_DELIMITER)
            return

        # 2b. Match <set-rate-pattern>
        pattern_nodes = root.xpath('//*[local-name()="set-rate-pattern"]')
        if len(pattern_nodes) > 0:
            received = time.time_ns()
            node = pattern_nodes[0]
            request = pb2.RatePatternRequest(
                start_time_ns=int(node.findtext("{*}start-time-ns") or 0),
                sent_time_ns=int(node.findtext("{*}sent-time-ns") or 0))
            for slot in node.iterfind("{*}slot"):
                request.slots.add(configuration=int(slot.findtext("{*}configuration")),
                                  holding_ns=int(slot.findtext("{*}holding-ns")))
            try:
                r = local_agent.SetRatePattern(request, timeout=5)
            except grpc.RpcError as e:
                r = pb2.RatePatternResponse(success=False, message=f"gRPC agent: {e.code().name}")
            logger.info(f"Executing set-rate-pattern RPC: {r.message}")
            reply = f"""<rpc-reply message-id="{message_id}" xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">
    <success>{'true' if r.success else 'false'}</success>
    <message>{escape(r.message)}</message>
    <received-time-ns>{received}</received-time-ns>
    <start-time-ns>{r.start_time_ns}</start-time-ns>
    <replied-time-ns>{time.time_ns()}</replied-time-ns>
</rpc-reply>"""
            channel.send(reply.encode('utf-8') + NETCONF_DELIMITER)
            return
        
        # 3. Match <close-session> for graceful disconnects
        if len(root.xpath('//*[local-name()="close-session"]')) > 0:
            logger.info("Received <close-session>. Closing gracefully.")
            reply = f"""<rpc-reply message-id="{message_id}" xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">
    <ok/>
</rpc-reply>"""
            channel.send(reply.encode('utf-8') + NETCONF_DELIMITER)
            return

        # 4. Default fallback response
        send_error(channel, message_id, "Operation not implemented on this edge node.")

    except etree.XMLSyntaxError:
        logger.error("Malformed XML received.")

def serve_client(client, host_key):
    """SSH negotiation and session, in the thread of the client."""
    try:
        transport = paramiko.Transport(client)
        transport.add_server_key(host_key)
        transport.start_server(server=NetconfServer())
        channel = transport.accept(20)
        if channel is not None:
            handle_netconf_session(channel)
        transport.close()
    except Exception as e:
        logger.error(f"SSH negotiation failed: {e}")


def start_server(host='0.0.0.0', port=8300):
    """Starts the SSH listener for NETCONF subsystem connections."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(10)
        logger.info(f"Quantum NETCONF Agent listening on SSH Port {port}...")
    except Exception as e:
        logger.critical(f"Failed to bind port {port}: {e}")
        sys.exit(1)

    # Modern ECDSA key generation
    host_key = paramiko.ECDSAKey.generate()

    while True:
        client, addr = sock.accept()
        logger.info(f"Incoming NETCONF connection from {addr[0]}")
        threading.Thread(target=serve_client, args=(client, host_key), daemon=True).start()

if __name__ == '__main__':
    start_server(port=8300)

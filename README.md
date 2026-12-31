# QuantumNodeSwitchingSDNoperation
Project to develop the quantum node operation in SDN switching

# Quantum Node Switching: SDN Operation Agent

This repository contains the node-level execution agent and hardware-abstraction code for the **Quantum-SDN Switching Architecture**. It is designed to run on a BeagleBone Black (BBB) acting as the local controller for physical optical circuit switches.

This project works in tandem with the central control plane repository: [QuantumSwitchingSDNarchitecture](https://github.com/marcjofreProf/QuantumSwitchingSDNarchitecture.git), which houses the µONOS, ETSI OSM, and Kubernetes deployments; and the operations and service repository: [QuantumServiceOperationSDNarchitecture](https://github.com/marcjofreProf/QuantumServiceOperationSDNarchitecture.git), which supports operations and services for users.

## Architecture & Concept

To achieve dynamic quantum path provisioning without control-plane bottlenecks, this node agent features a **dual-protocol architecture**, supporting both high-speed operations and standard interoperability:

1. **Fast-Path gNMI and gNOI (gRPC Network Operations Interface):** Bypasses legacy protocols to communicate directly with the µONOS SDN controller. It receives binary-serialized Protocol Buffers (Protobufs) representing operational state changes with near-zero software latency.
2. **Standard NETCONF/YANG:** Hosts a parallel standard SSH/XML server utilizing YANG data models, ensuring full interoperability with traditional SDN orchestrators (like ETSI OSM or OpenDaylight).
3. **Node Processing (BBB):** The lightweight agents on the BeagleBone Black translate incoming network commands (from either gNOI or NETCONF) into TTL logic levels via the device's GPIO pins.
4. **Physical Switching:** An opto-decoupled interface safely steps the TTL signals to drive high-speed MEMS or solid-state optical matrix switches.

This circuit-switched data plane achieves physical switching delays ranging from **< 20 milliseconds down to sub-millisecond speeds**, ensuring quantum states pass through without measurement or degradation.

## Hardware Requirements
* **Compute:** BeagleBone Black (Debian Linux).
* **Interface:** Custom or COTS Opto-Isolator / Optocoupler board (to protect the BBB from voltage spikes and map 3.3V GPIO to the switch's required logic levels).
* **Switching:** MEMS or Solid-State Optical Matrix Switch (TTL controllable).

## Repository Structure
* `/agent/` - The core gNOI server (Go/Python) listening for µONOS commands.
* `/driver/` - Hardware abstraction layer (HAL) for BBB GPIO pin manipulation (using `libgpiod`).
* `/proto/` - Local copies of the gNOI/gNMI protocol buffer definitions.
* `/yang/` - Local copies of the NETCONF YANG data models.
* `/systemd/` - Daemons to run agents as a persistent background service.

### Accelerated gRPC Installation (Pre-built Wheels)

Building heavy C++ Python libraries like `grpcio` and `protobuf` from source directly on the BeagleBone Black (ARM32v7, 512MB RAM) is incredibly slow - taking up to 12 hours - and requires generating massive temporary swap partitions to prevent memory crashes.

To solve this, this repository uses a **host-based cross-compilation** strategy. By leveraging Docker and QEMU on a standard desktop/laptop, we emulate the BBB's 32-bit Debian Buster environment and compile Python Wheels (`.whl` files) in a fraction of the time.

** Good news: This has already been done!**
The pre-compiled wheel binaries are already stored in the `./builds` directory of this repository. When you run `bootstrap-node.sh` on the BBB, it will automatically detect these local files and install them in seconds. If needed to re-compile them, execute ./BBBgrpcioCrossLinkingBuild.sh in folder builds.

#### Rebuilding the Wheels (For Maintainers)
If you need to update the version of gRPC or rebuild the wheels for any reason, you can do so on any Linux/macOS/WSL machine with Docker installed:

1. Ensure Docker is running on your host machine.
2. Navigate to the `builds` directory:
   ```bash
   cd builds
   sudo chmod +x ./BBBgrpcioCrossLinkingBuild.sh
   ./BBBgrpcioCrossLinkingBuild.sh

### Rate Patterns
The gNOI operation `SetRatePattern` stores a list of configurations of the optical switch with their holding times, and the time at which the pattern starts. `driver/rate_pattern_runner` repeats the pattern locally, without the controller, following the system clock of the node. The previous pattern remains active until the new one starts. Without a start time, the new pattern starts at the next pattern period.

The same pattern can be sent with three protocols:
- **gNOI:** `SetRatePattern`.
- **gNMI:** leaf `/switching/rate-pattern`, with the text `configuration:holding_us,...@start_time_ns`. The text `none` stops the pattern.
- **NETCONF:** `set-rate-pattern`, defined in `yang/quantum-netconf-switch.yang`. The NETCONF agent passes the pattern to the gRPC agent, which owns the pins.

On the BB AI-64 the pins are read from `driver/pin_switching_mappings.ai64.json`.

The section `rate_pattern` of `driver/pin_switching_mappings.bbb.json` sets the address pins, the TTL levels of each configuration, the switching time and the maximum switching rate. The levels must match the truth table of the driver of the optical switch.

| Signal | Pin | GPIO |
|---|---|---|
| Address bit 0 | P8_10 | 68 |
| Address bit 1 | P8_9 | 69 |
| Enable | P8_11 | 45 |
| Marker (20 us pulse at the start of each period) | P8_12 | 44 |

Build after any change (also done by `bootstrap-node.sh`):
```bash
gcc -O2 -o driver/rate_pattern_runner driver/rate_pattern_runner.c -lgpiod -lpthread
sudo setcap cap_sys_nice,cap_ipc_lock+ep driver/rate_pattern_runner
```

### Hardware Loopback Test BBB
Run from repo home directory:
```bash
./test/test_manual_switching_hardware.py
```

Probe: **P8_12** (gpiochip1:12). Trigger rising edge ~1.5 V, ~20 ms/div.
Expected: 4 strobe pulses per run (~50 ms HIGH each), from `driver/pin_switching_mappings.bbb.json`.

Pinmux: not required on tested BBB image. If P8_12 stays silent:

    config-pin p8.12 gpio

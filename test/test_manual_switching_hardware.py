#!/usr/bin/env python3
import sys
import os
import time

# --- Path Resolution ---
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from driver.gnoi_driver import OpticalMatrixDriver


def describe_pin(pin_spec):
    """Human-readable chip:line for logging."""
    if pin_spec is None:
        return "(not configured)"
    if isinstance(pin_spec, dict):
        return f"{pin_spec['chip']}:{pin_spec['line']}"
    return f"gpiochip{pin_spec // 32}:{pin_spec % 32} (raw {pin_spec})"


def run_hardware_test():
    print("==================================================")
    print("   Quantum SDN: Universal Hardware Test Sequence   ")
    print("==================================================\n")

    # --------------------------------------------------
    # Hardware driver, common to gNMI, gNOI and NETCONF
    # --------------------------------------------------
    print(">>> Testing the hardware driver (OpticalMatrixDriver)...")
    gnoi_driver = None
    all_ok = True
    try:
        gnoi_driver = OpticalMatrixDriver()

        print("  Resolved pins:")
        print(f"    port_A_in   -> {describe_pin(gnoi_driver.port_a_pin)}")
        print(f"    port_B_out  -> {describe_pin(gnoi_driver.port_b_pin)}")
        print(f"    enable_pin  -> {describe_pin(gnoi_driver.enable_pin)}")
        print(f"    strobe_pin  -> {describe_pin(gnoi_driver.strobe_pin)}")

        print("  [A] Engaging MEMS Crossconnect (ON)...")
        ok_on = gnoi_driver.trigger_crossconnect(True)
        print(f"  [A] driver returned: {ok_on}")
        all_ok = all_ok and ok_on
        time.sleep(1)

        print("  [B] Disengaging MEMS Crossconnect (OFF)...")
        ok_off = gnoi_driver.trigger_crossconnect(False)
        print(f"  [B] driver returned: {ok_off}")
        all_ok = all_ok and ok_off
        time.sleep(2)

        if all_ok:
            print("  [SUCCESS] Hardware driver completed.")
        else:
            print("  [FAIL] Hardware driver reported at least one hardware failure.")

    except Exception as e:
        print(f"  [ERROR] Hardware test failed: {e}")
        all_ok = False
    finally:
        if gnoi_driver:
            print("  Releasing GPIO resources...")
            try:
                gnoi_driver.release()
            except Exception:
                pass

    print("\n==================================================")
    if all_ok:
        print("   Universal Hardware Test Sequence Complete      ")
    else:
        print("   Test Sequence Finished With Failures           ")
    print("==================================================")


if __name__ == "__main__":
    run_hardware_test()

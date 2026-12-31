import logging
import os
import subprocess
import threading
import time

RUNNER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rate_pattern_runner")


class RatePatternDriver:
    """Checks rate patterns and hands them to rate_pattern_runner."""

    def __init__(self, config):
        self.logger = logging.getLogger("RatePatternDriver")
        self.config = config
        self.process = None
        self.text = "none"  # Last pattern stored, as in set_text
        self.lock = threading.Lock()

    @staticmethod
    def _split(pin_spec):
        """Same pin numbering as the other drivers (BBB integer or AI-64 dict)."""
        if isinstance(pin_spec, dict):
            return pin_spec["chip"], pin_spec["line"]
        return "gpiochip%d" % (pin_spec // 32), pin_spec % 32

    def _line(self, name):
        pin = self.config.get(name)
        return "-" if pin is None else "%s:%d" % self._split(pin)

    def _ask(self, command):
        self.process.stdin.write(command + "\n")
        self.process.stdin.flush()
        reply = self.process.stdout.readline().strip()
        if not reply:
            raise RuntimeError("rate_pattern_runner stopped")
        return reply

    def _start(self):
        if self.process is not None and self.process.poll() is None:
            return
        pins = [self._split(p) for p in self.config["address_pins"]]
        if len({chip for chip, _ in pins}) != 1:
            raise ValueError("address_pins must be on the same gpiochip")
        address = "%s:%s" % (pins[0][0], ",".join(str(line) for _, line in pins))
        self.process = subprocess.Popen(
            [RUNNER, str(int(1e9 / self.config["max_switching_rate_hz"])), address,
             self._line("enable_pin"), self._line("marker_pin")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, universal_newlines=True)
        reply = self.process.stdout.readline().strip()
        if reply != "READY":
            self.process.wait()
            raise RuntimeError(reply or "rate_pattern_runner did not start")

    def set_pattern(self, slots, start_time_ns):
        """slots: list of (configuration, holding_ns). Returns the start time."""
        if not self.config:
            raise ValueError("no rate_pattern section in the pin mapping file")
        switching_ns = int(self.config["switching_time_us"] * 1000)
        words = []
        for configuration, holding_ns in slots:
            levels = self.config["configurations"].get(str(configuration))
            if levels is None:
                raise ValueError("unknown configuration %d" % configuration)
            level = sum(bit << i for i, bit in enumerate(levels))
            words += [str(level), str(holding_ns + switching_ns)]
        with self.lock:
            self._start()
            reply = self._ask("PATTERN %d %d %s" % (start_time_ns, len(slots), " ".join(words)))
        if not reply.startswith("OK "):
            raise ValueError(reply)
        start = int(reply.split()[1])
        self.text = "%s@%d" % (",".join(
            "%d:%s" % (c, ("%.3f" % (h / 1000)).rstrip("0").rstrip(".")) for c, h in slots), start)
        return start

    def set_text(self, text):
        """Pattern as "configuration:holding_us,...@start_time_ns" (gNMI leaf).

        "none" stops the pattern. onos-config sends the stored value again after
        a reconnection, so a start time in the past means the next period.
        """
        if text == "none":
            self.stop()
            return 0
        body, _, start = text.partition("@")
        slots = []
        for slot in body.split(","):
            configuration, holding_us = slot.split(":")
            slots.append((int(configuration), round(float(holding_us) * 1000)))
        start = int(start or 0)
        if start < time.time_ns() + 10000000:
            start = 0
        return self.set_pattern(slots, start)

    def status(self):
        """running, start_ns, changes, mean_late_ns, max_late_ns, missed."""
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                return [0] * 6
            return [int(v) for v in self._ask("STATUS").split()]

    def stop(self):
        self.text = "none"
        with self.lock:
            if self.process is not None:
                self.process.stdin.close()
                self.process.wait()
                self.process.stdout.close()
                self.process = None

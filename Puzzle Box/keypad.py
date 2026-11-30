#!/usr/bin/env python3
"""SparkFun Qwiic Keypad (I2C) controlling two active-HIGH MOSFET inputs.

Enter a code followed by #. Press * to clear the entered digits.
Each valid code produces a one-second HIGH pulse on its output.
Entering 8888* at any time (regardless of prior digits) triggers a puzzle box
reset via launch.py.

Wiring: keypad on I2C bus 1 (GPIO2 = SDA, GPIO3 = SCL), default address 0x4B.
MOSFET inputs on BCM GPIO 13 and 26.
"""

import os
import signal
import time
from gpiozero import OutputDevice
from gpiozero.exc import GPIOZeroError

try:
    from smbus2 import SMBus
except ImportError:  # fall back to python3-smbus from apt
    from smbus import SMBus

# I2C settings for the SparkFun Qwiic Keypad.
I2C_BUS = 1  # /dev/i2c-1, the Pi's built-in I2C on GPIO2/GPIO3
KEYPAD_ADDRESS = 0x4B
REG_ID = 0x00            # Qwiic Keypad returns its configured I2C address (0x4B)
REG_BUTTON = 0x03        # oldest unread key press (ASCII), 0 if none
REG_UPDATE_FIFO = 0x06   # write 1 to advance to the next queued key
EXPECTED_ID = 0x4B

# BCM GPIO numbering (not physical header pin numbers).
MOSFET_1_PIN = 13
MOSFET_2_PIN = 26

CODE_1 = "344297267760"  # Replace with your first code.
CODE_2 = "2001"  # Replace with your second code.
RESET_DIGITS = "8888"
RESET_FLAG_PATH = "/tmp/puzzle_box_reset.flag"
PULSE_SECONDS = 1.0
POLL_INTERVAL = 0.02
MAX_CODE_LENGTH = 12

STAR_KEYS = {"*", " "}
HASH_KEYS = {"#", "\n", "\r"}


def trigger_reset():
    """Notify launch.py to reset the puzzle box state."""
    print("Reset sequence 8888* entered: triggering puzzle reset", flush=True)
    try:
        with open(RESET_FLAG_PATH, "w", encoding="utf-8") as fh:
            fh.write("8888*\n")
    except OSError as err:
        print(f"Warning: failed to write reset flag: {err}", flush=True)

    pid_str = os.environ.get("PUZZLE_LAUNCHER_PID")
    if pid_str and pid_str.isdigit():
        try:
            os.kill(int(pid_str), signal.SIGUSR1)
        except ProcessLookupError:
            pass


def read_key(bus):
    """Return the next queued key as a character, or None if none is waiting."""
    bus.write_byte_data(KEYPAD_ADDRESS, REG_UPDATE_FIFO, 0x01)
    time.sleep(0.002)
    value = bus.read_byte_data(KEYPAD_ADDRESS, REG_BUTTON)
    return chr(value) if value else None


def init_output(pin):
    """Create an OutputDevice, retrying briefly if lgpio reports the pin busy."""
    for attempt in range(5):
        try:
            return OutputDevice(pin, active_high=True, initial_value=False)
        except Exception as err:
            if attempt == 4:
                print(f"Warning: could not claim GPIO {pin}: {err}", flush=True)
                return None
            time.sleep(0.2)
    return None


def main():
    if CODE_1 == CODE_2:
        raise ValueError("CODE_1 and CODE_2 must be different")

    bus = SMBus(I2C_BUS)
    try:
        device_id = bus.read_byte_data(KEYPAD_ADDRESS, REG_ID)
        if device_id != EXPECTED_ID:
            print(f"Warning: keypad ID is 0x{device_id:02X}, expected 0x{EXPECTED_ID:02X}",
                  flush=True)
    except OSError as err:
        bus.close()
        raise SystemExit(f"Can't reach keypad at 0x{KEYPAD_ADDRESS:02X}: {err}\n"
                         "Check wiring and that I2C is enabled (i2cdetect -y 1).")

    mosfet_1 = init_output(MOSFET_1_PIN)
    mosfet_2 = init_output(MOSFET_2_PIN)

    outputs = {}
    pulse_end = {}
    if mosfet_1 is not None:
        outputs[CODE_1] = mosfet_1
        pulse_end[mosfet_1] = None
    if mosfet_2 is not None:
        outputs[CODE_2] = mosfet_2
        pulse_end[mosfet_2] = None

    entered = ""
    trailing_digits = ""

    # Discard any presses queued before the script started.
    try:
        while read_key(bus) is not None:
            pass
    except OSError:
        pass

    print("Keypad ready. Enter code then #; * clears.", flush=True)
    try:
        while True:
            now = time.monotonic()
            for output, deadline in list(pulse_end.items()):
                if deadline is not None and now >= deadline:
                    try:
                        output.off()
                    except GPIOZeroError:
                        pass
                    pulse_end[output] = None

            try:
                # Drain every key press queued since the last poll.
                while True:
                    key = read_key(bus)
                    if key is None:
                        break

                    if key in STAR_KEYS:
                        if trailing_digits == RESET_DIGITS:
                            entered = ""
                            trailing_digits = ""
                            trigger_reset()
                        else:
                            entered = ""
                            trailing_digits = ""
                            print("Input cleared", flush=True)
                    elif key in HASH_KEYS:
                        trailing_digits = ""
                        output = outputs.get(entered)
                        if output is not None:
                            try:
                                output.on()
                                pulse_end[output] = time.monotonic() + PULSE_SECONDS
                                print("Valid code: MOSFET output HIGH for 1 second", flush=True)
                            except GPIOZeroError as err:
                                print(f"Warning: MOSFET toggle failed: {err}", flush=True)
                        else:
                            print("Invalid code", flush=True)
                        entered = ""
                    else:
                        trailing_digits = (trailing_digits + key)[-len(RESET_DIGITS):]
                        if len(entered) < MAX_CODE_LENGTH:
                            entered += key
            except OSError as err:
                # Loose connector or bus glitch: report it and keep running.
                print(f"I2C error: {err}", flush=True)
                time.sleep(0.5)

            time.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        print("Stopping keypad controller", flush=True)
    finally:
        for dev in (mosfet_1, mosfet_2):
            if dev is not None:
                try:
                    dev.off()
                except Exception:
                    pass
                try:
                    dev.close()
                except Exception:
                    pass
        bus.close()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Run keypad at boot; start wave_match only when the microswitch is first pressed.
After 15 minutes without a switch press, wave_match is stopped and the display is
blanked again until the next press.

The display is blanked with DPMS (wlopm) instead of removing the output with
wlr-randr, so pygame/SDL (running via XWayland) never loses its output and
crashes with BadRROutput.

Setup: sudo apt install wlopm
"""

import os
import re
import signal
import subprocess
import sys
import time
from gpiozero import DigitalInputDevice

DISPLAY_OUTPUT = "DSI-1"
GPIO_PIN = 24
INACTIVITY_TIMEOUT = 15 * 60
WAVE_MATCH_PATH = "/home/hericus/Desktop/alignmentindustries/Puzzle Box/wave_match.py"
KEYPAD_PATH = "/home/hericus/Desktop/alignmentindustries/Puzzle Box/keypad.py"
READY_FILE = "/tmp/wave_match_ready"  # wave_match creates this after its first frame
READY_TIMEOUT = 10  # seconds to wait for it before turning the display on anyway


def ensure_display_env():
    """Find the desktop session when launched from SSH or a bare terminal.

    wlopm and pygame need XDG_RUNTIME_DIR / WAYLAND_DISPLAY (and DISPLAY for XWayland).
    Children inherit os.environ, so setting them here covers everything we start.
    """
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    os.environ["XDG_RUNTIME_DIR"] = runtime_dir
    if not os.environ.get("WAYLAND_DISPLAY"):
        try:
            sockets = sorted(n for n in os.listdir(runtime_dir)
                             if n.startswith("wayland-") and not n.endswith(".lock"))
        except OSError:
            sockets = []
        os.environ["WAYLAND_DISPLAY"] = sockets[0] if sockets else "wayland-0"
        print(f"WAYLAND_DISPLAY was not set; using {os.environ['WAYLAND_DISPLAY']}", flush=True)
    os.environ.setdefault("DISPLAY", ":0")


def set_display(enabled):
    command = ["wlopm", "--on" if enabled else "--off", DISPLAY_OUTPUT]
    try:
        subprocess.run(command, check=True, timeout=10)
        print(f"Display {'on' if enabled else 'off'}", flush=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
        print(f"Display command failed: {exc}", file=sys.stderr, flush=True)
        return False


def start_app(name, path):
    env = dict(os.environ, WAVE_MATCH_READY_FILE=READY_FILE, LAUNCHER_PID=str(os.getpid()))
    process = subprocess.Popen([sys.executable, path], start_new_session=True, env=env)
    print(f"Started {name} (PID {process.pid})", flush=True)
    return (name, process)


def stop_apps(processes):
    # Each application has its own process group, including ordinary child processes.
    for name, process in processes:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            print(f"Stopping {name} (PID {process.pid})", flush=True)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 3
    for name, process in processes:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    # Kill any remaining members of the original process groups, even if the
    # direct Python process has already exited.
    for name, process in processes:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.poll() is None:
            process.wait()


def force_kill_wave_match():
    """Force-kill only processes whose command line names this wave_match.py."""
    pattern = re.escape(WAVE_MATCH_PATH) + r"(?:\s|$)"
    result = subprocess.run(["pkill", "-9", "-f", pattern], check=False)
    # pkill returns 1 if no matching process remains; that is not an error.
    if result.returncode not in (0, 1):
        print(f"Warning: targeted pkill failed (code {result.returncode})", file=sys.stderr, flush=True)
    else:
        print("Targeted force-kill for wave_match.py completed", flush=True)


def main():
    global reset_requested
    ensure_display_env()
    processes = []
    display_enabled = True
    wave_running = False
    display_wait_since = None  # set while waiting for wave_match's first frame
    with DigitalInputDevice(GPIO_PIN, pull_up=True, bounce_time=0.1) as trigger:
        previous_state = trigger.is_active
        last_press = None
        try:
            # Only the keypad runs at startup; wave_match waits for the microswitch.
            processes = [start_app("keypad.py", KEYPAD_PATH)]
            if set_display(False):
                display_enabled = False
            print("Waiting for microswitch press to start wave_match.py", flush=True)
            while True:
                current_state = trigger.is_active
                now = time.monotonic()

                if current_state and not previous_state:
                    last_press = now
                    if not wave_running:
                        # Start the game with the display still off; it is switched on
                        # below once the first frame has been drawn (no desktop flash).
                        try:
                            os.remove(READY_FILE)
                        except FileNotFoundError:
                            pass
                        processes.append(start_app("wave_match.py", WAVE_MATCH_PATH))
                        wave_running = True
                        if not display_enabled:
                            display_wait_since = now
                        print("Microswitch pressed: wave_match.py started", flush=True)
                    else:
                        if not display_enabled and display_wait_since is None and set_display(True):
                            display_enabled = True
                        print("Microswitch pressed: inactivity timer reset", flush=True)
                previous_state = current_state

                if display_wait_since is not None and (
                        os.path.exists(READY_FILE) or now - display_wait_since >= READY_TIMEOUT):
                    if set_display(True):
                        display_enabled = True
                    display_wait_since = None

                manual_reset = reset_requested
                reset_requested = False
                timed_out = wave_running and last_press is not None and now - last_press >= INACTIVITY_TIMEOUT
                if wave_running and (timed_out or manual_reset):
                    print("Reset code entered: resetting" if manual_reset
                          else "15 minutes without a press: resetting", flush=True)
                    if set_display(False):
                        display_enabled = False
                    force_kill_wave_match()
                    stop_apps(processes)
                    processes = [start_app("keypad.py", KEYPAD_PATH)]
                    wave_running = False
                    display_wait_since = None
                    last_press = None
                    # Ignore a switch held down during the reset until released.
                    previous_state = trigger.is_active
                    print("Reset complete; waiting for next microswitch press", flush=True)

                for name, process in processes:
                    if process.poll() is not None:
                        raise RuntimeError(f"{name} exited unexpectedly (code {process.returncode})")
                time.sleep(0.05)
        finally:
            stop_apps(processes)
            # On intentional exit or failure, restore the display for troubleshooting.
            if not display_enabled:
                set_display(True)


reset_requested = False


def _request_reset(signum, frame):
    global reset_requested
    reset_requested = True  # sent by keypad.py on the reset code; handled in main()


def _terminate(signum, frame):
    raise KeyboardInterrupt  # lets main()'s finally block stop the apps and restore the display


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _terminate)  # sent by keypad.py on the exit code
    signal.signal(signal.SIGUSR1, _request_reset)  # sent by keypad.py on the reset code
    try:
        main()
    except KeyboardInterrupt:
        print("Launcher stopped", flush=True)
    except Exception as exc:
        print(f"Launcher error: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)

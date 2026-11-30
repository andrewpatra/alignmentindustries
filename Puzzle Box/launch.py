#!/usr/bin/env python3
"""Run keypad at boot; start wave_match only when the microswitch is first pressed.
After 15 minutes without a switch press, wave_match is stopped and the display is
blanked again until the next press.

The display is blanked with DPMS (wlopm) instead of removing the output with
wlr-randr, so pygame/SDL (running via XWayland) never loses its output and
crashes with BadRROutput.

Setup: sudo apt install wlopm
"""

import glob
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


def _wayland_env():
    """Ensure Wayland/XDG runtime variables are present even under boot services."""
    env = os.environ.copy()
    uid = os.geteuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    if "WAYLAND_DISPLAY" not in env:
        runtime_dir = env["XDG_RUNTIME_DIR"]
        if os.path.isdir(runtime_dir):
            sockets = sorted(
                name for name in os.listdir(runtime_dir)
                if name.startswith("wayland-") and not name.endswith(".lock")
            )
            if sockets:
                env["WAYLAND_DISPLAY"] = sockets[0]
            else:
                env["WAYLAND_DISPLAY"] = "wayland-0"
    return env


def _try_backlight(enabled):
    """Fallback backlight control via sysfs if wlopm is unavailable or fails."""
    bl_paths = sorted(glob.glob("/sys/class/backlight/*/bl_power"))
    if not bl_paths:
        return False
    # In Linux backlight sysfs: 0 = unblank/on, 4 = power off
    val = "0\n" if enabled else "4\n"
    changed = False
    for path in bl_paths:
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(val)
            changed = True
        except OSError:
            continue
    return changed


def set_display(enabled):
    """Attempt to power the display on/off; only report 'off' if a method succeeds."""
    env = _wayland_env()
    command = ["wlopm", "--on" if enabled else "--off", DISPLAY_OUTPUT]
    try:
        subprocess.run(command, env=env, check=True, timeout=10)
        print(f"Display {'on' if enabled else 'off'}", flush=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
        print(f"wlopm failed ({exc}); trying backlight fallback", file=sys.stderr, flush=True)

    if _try_backlight(enabled):
        print(f"Display {'on' if enabled else 'off'} (via backlight)", flush=True)
        return True

    state_label = "on" if enabled else "off"
    print(
        f"Warning: could not confirm display {state_label} on {DISPLAY_OUTPUT}; "
        f"check WAYLAND_DISPLAY/XDG_RUNTIME_DIR or backlight permissions.",
        file=sys.stderr,
        flush=True,
    )
    return False


def start_app(name, path):
    process = subprocess.Popen([sys.executable, path], start_new_session=True)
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
    processes = []
    display_enabled = True
    wave_running = False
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
                    if not display_enabled and set_display(True):
                        display_enabled = True
                    if not wave_running:
                        processes.append(start_app("wave_match.py", WAVE_MATCH_PATH))
                        wave_running = True
                        print("Microswitch pressed: wave_match.py started", flush=True)
                    else:
                        print("Microswitch pressed: inactivity timer reset", flush=True)
                previous_state = current_state

                if wave_running and last_press is not None and now - last_press >= INACTIVITY_TIMEOUT:
                    print("15 minutes without a press: resetting", flush=True)
                    if set_display(False):
                        display_enabled = False
                    force_kill_wave_match()
                    stop_apps(processes)
                    processes = [start_app("keypad.py", KEYPAD_PATH)]
                    wave_running = False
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


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Launcher stopped", flush=True)
    except Exception as exc:
        print(f"Launcher error: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)

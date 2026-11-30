#!/usr/bin/env python3
"""Run keypad at boot; start wave_match only when the microswitch is first pressed.
After 15 minutes without a switch press, wave_match is stopped and the display is
blanked again until the next press.

When the microswitch is pressed, wave_match is launched first while keeping the
display blanked during startup (or for a brief startup grace period), then the
display is turned on once the game is up.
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
STARTUP_BLANK_SECONDS = 2.0  # keep display dark briefly while wave_match starts
WAVE_MATCH_PATH = "/home/hericus/Desktop/alignmentindustries/Puzzle Box/wave_match.py"
KEYPAD_PATH = "/home/hericus/Desktop/alignmentindustries/Puzzle Box/keypad.py"


def _build_env():
    env = os.environ.copy()
    uid = os.geteuid()
    runtime_dir = env.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("XDG_RUNTIME_DIR", runtime_dir)
    if "WAYLAND_DISPLAY" not in env and os.path.isdir(runtime_dir):
        sockets = sorted(
            name for name in os.listdir(runtime_dir)
            if name.startswith("wayland-") and not name.endswith(".lock")
        )
        if sockets:
            env["WAYLAND_DISPLAY"] = sockets[0]
    return env


def _try_wlopm(enabled, env):
    command = ["wlopm", "--on" if enabled else "--off", DISPLAY_OUTPUT]
    try:
        res = subprocess.run(
            command,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode == 0 and "failed" not in (res.stderr or "").lower():
            return True
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        print(f"wlopm note: {detail}", file=sys.stderr, flush=True)
        return False
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        print(f"wlopm unavailable: {exc}", file=sys.stderr, flush=True)
        return False


def _try_backlight(enabled):
    """Fallback using /sys/class/backlight/*/bl_power (0=on, 4=off)."""
    bl_power_files = sorted(glob.glob("/sys/class/backlight/*/bl_power"))
    if not bl_power_files:
        return False
    target = "0\n" if enabled else "4\n"
    ok = False
    for path in bl_power_files:
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(target)
            ok = True
        except OSError as exc:
            print(f"Backlight write failed ({path}): {exc}", file=sys.stderr, flush=True)
    return ok


def set_display(enabled):
    env = _build_env()
    if _try_wlopm(enabled, env) or _try_backlight(enabled):
        print(f"Display {'on' if enabled else 'off'}", flush=True)
        return True
    print(
        f"Display {'on' if enabled else 'off'} skipped (power control unsupported or blocked)",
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
    unblank_at = None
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
                        processes.append(start_app("wave_match.py", WAVE_MATCH_PATH))
                        wave_running = True
                        # Keep display blanked briefly while wave_match initializes
                        if not display_enabled:
                            unblank_at = now + STARTUP_BLANK_SECONDS
                        print("Microswitch pressed: wave_match.py starting", flush=True)
                    else:
                        if not display_enabled and set_display(True):
                            display_enabled = True
                        print("Microswitch pressed: inactivity timer reset", flush=True)
                previous_state = current_state

                # Turn display on once the startup grace period has elapsed
                if unblank_at is not None and now >= unblank_at:
                    unblank_at = None
                    if not display_enabled and set_display(True):
                        display_enabled = True

                if wave_running and last_press is not None and now - last_press >= INACTIVITY_TIMEOUT:
                    print("15 minutes without a press: resetting", flush=True)
                    unblank_at = None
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

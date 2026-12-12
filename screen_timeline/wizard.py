"""Interactive settings for the Termux menu: capture, destinations, detection."""

from __future__ import annotations

import copy
import getpass
import shutil
import subprocess
import time
from typing import Any, Callable

from .android import DeviceError, adb_connect, adb_devices, adb_pair, find_device, pairing_candidates
from .config import Config, ConfigError, config_path, load, save, validate
from .sinks import SECRET_OPTIONS, SINK_TYPES, Option, SinkError, build_sinks, validate_sink_options


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        return default
    return answer or default


def _ask_secret(prompt: str, has_value: bool) -> str | None:
    """Read a credential without echo. Empty input keeps the stored value."""
    hint = " [keep current]" if has_value else ""
    try:
        answer = getpass.getpass(f"{prompt}{hint}: ").strip()
    except EOFError:
        return None
    return answer or None


def _ask_yes(prompt: str, default: bool) -> bool:
    answer = _ask(f"{prompt} ({'Y/n' if default else 'y/N'})").lower()
    if not answer:
        return default
    return answer in ("y", "yes")


def _ask_number(prompt: str, default: float, parse: Callable[[str], float]) -> float:
    while True:
        answer = _ask(prompt, f"{default:g}")
        try:
            return parse(answer)
        except ValueError:
            print("  Please enter a number.")


def _apply(config: Config, change: Callable[[Config], None]) -> bool:
    """Apply a change to a copy first, and keep it only if the result is valid."""
    trial = copy.deepcopy(config)
    change(trial)
    problems = validate(trial)
    if problems:
        print("  Not changed:")
        for problem in problems:
            print(f"    - {problem}")
        return False
    change(config)
    return True


def setup_adb(config: Config) -> bool:
    """Reach the phone however it can be reached, pairing only when needed."""
    if shutil.which("adb") is None:
        print("adb is not installed. Run: pkg install android-tools")
        return False
    print(
        "\nADB lets Termux record this phone's screen. The recorder finds the connection again "
        "on its own, so this setup is normally needed once per phone.\n"
        "  1. Settings > About phone: tap 'Build number' seven times to unlock Developer options.\n"
        "  2. Settings > System > Developer options: turn on 'Wireless debugging' (needs Wi-Fi).\n"
        "  3. Keep Termux and that settings page side by side (split screen), because the\n"
        "     pairing code is only valid while its dialog is visible.\n"
    )

    print("  Searching for a way to reach this phone ...")
    serial = ""
    try:
        serial, attempts = find_device("")
    except DeviceError as error:
        print(f"  {error}")
    else:
        tried = ", ".join(reached.target for reached in attempts[:-1])
        print(f"  Reached the phone at {serial}" + (f" after trying {tried}." if tried else "."))

    if not serial:
        if not _ask_yes("Pair now (needed once per phone)", True):
            return False
        code = _ask("  Six-digit pairing code from 'Pair device with pairing code'")
        paired = False
        try:
            ports = pairing_candidates()
        except DeviceError:
            ports = []
        for port in ports:
            try:
                adb_pair(port.rsplit(":", 1)[1], code)
                print(f"  Paired through the announced port {port}.")
                paired = True
                break
            except DeviceError as error:
                print(f"  {port}: {error}")
        if not paired:
            port = _ask("  Pairing port (the number after the colon in that dialog)")
            try:
                adb_pair(port, code)
                print("  Paired.")
            except DeviceError as error:
                print(f"  {error}")
                return False
        try:
            serial, _ = find_device("")
            print(f"  Connected to {serial}.")
        except DeviceError as error:
            print(f"  {error}")
            port = _ask("  Connect port (under 'IP address & Port' on the Wireless debugging page)")
            if not port.isdigit():
                print("  The port must be a number.")
                return False
            try:
                adb_connect(f"localhost:{port}")
                serial, _ = find_device(f"localhost:{port}")
            except DeviceError as connect_error:
                print(f"  Could not connect: {connect_error}")
                return False
            print(f"  Connected to {serial}.")

    if not serial.endswith(":5555") and _ask_yes(
        "Switch ADB to the fixed port 5555 until the next reboot? Reconnecting then works without\n"
        "mDNS discovery. Any device on the same network that you have authorised before could\n"
        "connect to that port as well",
        True,
    ):
        try:
            subprocess.run(
                ["adb", "-s", serial, "tcpip", "5555"],
                capture_output=True, timeout=20, stdin=subprocess.DEVNULL, check=False,
            )
            time.sleep(2.5)
            fixed = "localhost:5555"
            if adb_connect(fixed) and adb_devices().get(fixed) == "device":
                subprocess.run(
                    ["adb", "disconnect", serial],
                    capture_output=True, timeout=10, stdin=subprocess.DEVNULL, check=False,
                )
                serial = fixed
                print("  Now connected on localhost:5555.")
            else:
                print("  The fixed port did not come up, keeping the current connection.")
        except (OSError, subprocess.TimeoutExpired, DeviceError) as error:
            print(f"  Could not switch ports: {error}")
    config.capture.method = "adb"
    config.capture.adb_serial = serial
    print(f"ADB is ready. Device: {serial}")
    return True


def test_destinations(config: Config) -> bool:
    sinks = build_sinks(config.sinks)
    if not sinks:
        print("No destination is enabled. Files stay in the session folder on the phone.")
        return True
    all_ok = True
    for sink in sinks:
        try:
            print(f"  {sink.name} ({sink.type_name}): OK, {sink.check()}")
        except SinkError as error:
            all_ok = False
            print(f"  {sink.name} ({sink.type_name}): FAILED, {error}")
        except Exception as error:  # noqa: BLE001 - show any failure of a connectivity test
            all_ok = False
            print(f"  {sink.name} ({sink.type_name}): FAILED, {type(error).__name__}: {error}")
    return all_ok


def _describe_sink(entry: dict[str, Any]) -> str:
    cls = SINK_TYPES[entry["type"]]
    state = "on " if entry.get("enabled", True) else "off"
    details = []
    for key in cls.OPTIONS:
        value = entry.get(key)
        if value in ("", None, [], 0) or key in SECRET_OPTIONS:
            continue
        if cls.OPTIONS[key].required:
            details.append(str(value) if not isinstance(value, list) else ", ".join(value))
    return f"[{state}] {entry['name']}: {cls.label}" + (f" -> {' '.join(details)}" if details else "")


def _prompt_option(key: str, spec: Option, current: Any) -> Any:
    label = f"  {key} ({spec.help})" if spec.help else f"  {key}"
    if key in SECRET_OPTIONS:
        answer = _ask_secret(label, bool(current))
        return current if answer is None else answer
    if spec.kind is bool:
        return _ask_yes(label, bool(current))
    if spec.kind is int:
        return int(_ask_number(label, float(current), lambda text: float(int(text))))
    if spec.kind is list:
        answer = _ask(label + ", separated by commas", ", ".join(current or []))
        return [part.strip() for part in answer.split(",") if part.strip()]
    return _ask(label, str(current or ""))


def _edit_sink(entry: dict[str, Any]) -> dict[str, Any] | None:
    cls = SINK_TYPES[entry["type"]]
    updated = dict(entry)
    for key, spec in cls.OPTIONS.items():
        updated[key] = _prompt_option(key, spec, entry.get(key, spec.default))
    problems = validate_sink_options(updated)
    if problems:
        print("  Not saved:")
        for problem in problems:
            print(f"    - {problem}")
        return None
    return updated


def _destinations_menu(config: Config) -> None:
    type_names = list(SINK_TYPES)
    while True:
        print("\nDestinations (every stored file goes to each enabled one):")
        if not config.sinks:
            print("  none. Files stay in the session folder on the phone.")
        for index, entry in enumerate(config.sinks, 1):
            print(f"  {index}) {_describe_sink(entry)}")
        print("  a) add   e) edit   t) turn on/off   r) remove   c) check all   b) back")
        choice = _ask("Choice", "b").lower()
        if choice == "b":
            return
        if choice == "c":
            test_destinations(config)
            continue
        if choice == "a":
            for index, name in enumerate(type_names, 1):
                print(f"  {index}) {SINK_TYPES[name].label}")
            picked = _ask("Kind")
            if not picked.isdigit() or not 1 <= int(picked) <= len(type_names):
                continue
            type_name = type_names[int(picked) - 1]
            taken = {entry["name"] for entry in config.sinks}
            suggestion = type_name
            counter = 2
            while suggestion in taken:
                suggestion = f"{type_name}{counter}"
                counter += 1
            name = _ask("  Short name", suggestion).lower()
            if not name:
                print("  A name is required.")
                continue
            if name in taken:
                # The name is the delivery queue's identity, so a duplicate
                # would merge two destinations' queues into one.
                print(f"  '{name}' is already in use. Pick another name.")
                continue
            created = _edit_sink({"name": name, "type": type_name, "enabled": True})
            if created is not None and _apply(config, lambda c, e=created: c.sinks.append(dict(e))):
                print(f"  Added {name}.")
            continue
        if choice in ("e", "t", "r"):
            picked = _ask("Number")
            if not picked.isdigit() or not 1 <= int(picked) <= len(config.sinks):
                continue
            position = int(picked) - 1
            if choice == "r":
                removed = config.sinks.pop(position)
                print(f"  Removed {removed['name']}. Files still queued for it are discarded on the next start.")
            elif choice == "t":
                entry = config.sinks[position]
                entry["enabled"] = not entry.get("enabled", True)
                print(f"  {entry['name']} is now {'on' if entry['enabled'] else 'off'}.")
            else:
                edited = _edit_sink(config.sinks[position])
                if edited is not None:
                    _apply(config, lambda c, e=edited, p=position: c.sinks.__setitem__(p, dict(e)))


def _capture_menu(config: Config) -> None:
    capture = config.capture
    print(
        "\nCapture method:\n"
        "  1) adb   wireless debugging, works without root (Android 11 or newer)\n"
        "  2) root  uses su on a rooted phone\n"
    )
    choice = _ask("Method", "1" if capture.method != "root" else "2")
    method = {"1": "adb", "2": "root"}.get(choice)
    if method is None:
        return
    _apply(config, lambda c: setattr(c.capture, "method", method))
    size = _ask("Capture size as WIDTHxHEIGHT, empty for the full screen resolution", capture.size)
    _apply(config, lambda c: setattr(c.capture, "size", size))
    megabits = _ask_number("Video bit rate in Mbit/s", capture.bit_rate / 1_000_000, float)
    _apply(config, lambda c: setattr(c.capture, "bit_rate", int(megabits * 1_000_000)))
    touches = _ask_yes("Show a dot where the screen is touched", capture.show_touches)
    log_touches = _ask_yes("Log every touch with position and time", capture.log_touch_events)
    battery = _ask_number(
        "Stop recording cleanly at this battery percentage while discharging (0 keeps recording to the end)",
        capture.battery_stop_percent, lambda t: float(int(t)),
    )

    def change(c: Config) -> None:
        c.capture.show_touches = touches
        c.capture.log_touch_events = log_touches
        c.capture.battery_stop_percent = int(battery)

    _apply(config, change)


def _detection_menu(config: Config) -> None:
    detection = config.detection
    print(
        "\nDetection. Times are milliseconds. Press Enter to keep a value.\n"
        "  A screenshot is kept when the screen changed and then stood still for the settle time.\n"
        "  During continuous change one sample is kept per sample interval."
    )
    settle = int(_ask_number("Settle time", detection.settle_ms, lambda t: float(int(t))))
    burst = int(_ask_number("Sample interval during continuous change", detection.burst_interval_ms, lambda t: float(int(t))))
    sensitivity = _ask_number(
        "Smallest change that counts, in percent of the screen", detection.min_change_settled * 100, float
    )
    top = _ask_number("Ignore this much at the top (status bar), in percent of the height", detection.ignore_top * 100, float)
    bottom = _ask_number("Ignore this much at the bottom, in percent of the height", detection.ignore_bottom * 100, float)
    drop = _ask_yes("Remove short detours and notification banners automatically", detection.drop_transients)
    brief = int(_ask_number("Longest detour that is removed", detection.brief_detour_max_ms, lambda t: float(int(t))))
    banner = int(_ask_number("Longest banner that is removed", detection.banner_max_ms, lambda t: float(int(t))))

    def change(c: Config) -> None:
        c.detection.settle_ms = settle
        c.detection.burst_interval_ms = burst
        c.detection.min_change_settled = sensitivity / 100.0
        c.detection.min_change_burst = max(c.detection.min_change_burst, sensitivity / 100.0)
        c.detection.ignore_top = top / 100.0
        c.detection.ignore_bottom = bottom / 100.0
        c.detection.drop_transients = drop
        c.detection.brief_detour_max_ms = brief
        c.detection.banner_max_ms = banner

    _apply(config, change)


def _output_menu(config: Config) -> None:
    output, storage = config.output, config.storage
    image_format = _ask("\nImage format (jpg, webp, png)", output.image_format).lower()
    quality = int(_ask_number("Quality 1-100 (jpg and webp)", output.quality, lambda t: float(int(t))))
    max_width = int(_ask_number("Largest image width in pixels, 0 for full size", output.max_width, lambda t: float(int(t))))
    data_dir = _ask("Folder for session bundles", storage.data_dir)
    recycle = _ask_yes(
        "Delete a file from the phone once every destination has confirmed it", storage.recycle == "auto"
    )
    resume = _ask_yes(
        "After a reboot, recover the interrupted session and record again", storage.resume_on_boot
    )

    def change(c: Config) -> None:
        c.output.image_format = image_format
        c.output.quality = quality
        c.output.max_width = max_width
        c.storage.data_dir = data_dir
        c.storage.recycle = "auto" if recycle else "never"
        c.storage.resume_on_boot = resume

    _apply(config, change)


def run_wizard() -> int:
    try:
        config = load()
    except ConfigError as error:
        print(f"The settings file {config_path()} has problems:")
        for problem in error.problems:
            print(f"  - {problem}")
        if not _ask_yes("Start again from default settings", False):
            return 2
        config = Config()
    while True:
        capture, detection, output = config.capture, config.detection, config.output
        enabled = [entry["name"] for entry in config.sinks if entry.get("enabled", True)]
        print(
            f"\nScreen Timeline settings ({config_path()})\n"
            f"  1) Capture: {capture.method}"
            + (f", device {capture.adb_serial or 'auto'}" if capture.method == "adb" else "")
            + f", {capture.size or 'full resolution'}\n"
            f"  2) Destinations: {', '.join(enabled) if enabled else 'none (files stay on the phone)'}\n"
            f"  3) Detection: settle {detection.settle_ms} ms, sample every {detection.burst_interval_ms} ms, "
            f"remove transients: {'yes' if detection.drop_transients else 'no'}\n"
            f"  4) Images and storage: {output.image_format} quality {output.quality}, {config.storage.data_dir}\n"
            f"  5) Connect ADB to this phone\n"
            f"  6) Check destinations\n"
            f"  s) Save and exit    q) Exit without saving"
        )
        choice = _ask("Choice", "s").lower()
        if choice == "1":
            _capture_menu(config)
        elif choice == "2":
            _destinations_menu(config)
        elif choice == "3":
            _detection_menu(config)
        elif choice == "4":
            _output_menu(config)
        elif choice == "5":
            setup_adb(config)
        elif choice == "6":
            test_destinations(config)
        elif choice == "s":
            try:
                target = save(config)
            except ConfigError as error:
                print("Not saved:")
                for problem in error.problems:
                    print(f"  - {problem}")
                continue
            print(f"Saved to {target}. Changes apply to the next recording.")
            return 0
        elif choice == "q":
            return 0

#!/usr/bin/env python3
"""
Siglent SPD3303X DC Power Supply MCP Server
=============================================
Model Context Protocol server for remote control of Siglent SPD3303X
series programmable DC power supplies via TCP/IP (SCPI port 5025).

Based on: SPD3303X/X-E Quick Start Guide & Siglent SCPI documentation
Protocol: IEEE 488.2 + SCPI over raw TCP socket (port 5025)

Channels:
  CH1: 0–32V / 0–3.2A (adjustable)
  CH2: 0–32V / 0–3.2A (adjustable)
  CH3: 2.5V / 3.3V / 5V / 3.2A (selectable)

Compatible with: SPD3303X, SPD3303X-E, SPD3000X series

Usage:
    pip install mcp
    python server.py
"""

from __future__ import annotations

import socket
import time
import logging
import os
from typing import Any, Callable, Optional

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

# ── Logging ──────────────────────────────────────────────────────────────────
LOG_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(LOG_DIR, "spd_mcp.log")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("spd_mcp")

# ── Constants ────────────────────────────────────────────────────────────────
SCPI_PORT = 5025  # SPD3303X uses port 5025 (not 5024!)
MAX_RESPONSE_BYTES = 1 * 1024 * 1024
READ_CHUNK = 4096

CHANNELS = ["CH1", "CH2", "CH3"]
ADJUSTABLE_CH = ["CH1", "CH2"]
TRACK_MODES = [0, 1, 2]  # 0=Independent, 1=Series, 2=Parallel


# ── Validation ───────────────────────────────────────────────────────────────

def _validate_host(host: str) -> str:
    """Basic host validation. Note: instruments are typically on private subnets
    (192.168.x.x), so we intentionally do NOT block RFC 1918 addresses."""
    if not host or len(host) > 253:
        raise ValueError("Invalid host")
    if host.startswith("http://") or host.startswith("https://"):
        raise ValueError("Host should be IP or hostname, not URL")
    return host


def _validate_addr(val: str, label: str = "address") -> str:
    """Reject SCPI delimiters and non-address characters in IP/mask/gateway fields."""
    if not val or ";" in val:
        raise ValueError(f"Invalid {label}: contains forbidden characters")
    for c in "\n\r\t\x00":
        if c in val:
            raise ValueError(f"Invalid {label}: contains control characters")
    if len(val) > 45:  # max IPv6 length
        raise ValueError(f"Invalid {label}: too long")
    return val


def _validate_voltage(ch: str, v: float) -> float:
    """Validate voltage range for channel."""
    if ch in ("CH1", "CH2"):
        if not (0.0 <= v <= 32.0):
            raise ValueError(f"{ch} voltage {v}V out of range (0-32V)")
    elif ch == "CH3":
        # CH3 only accepts 2.5, 3.3, or 5.0
        valid = {2.5, 3.3, 5.0}
        if not any(abs(v - ref) < 0.01 for ref in valid):
            raise ValueError(f"CH3 voltage {v}V invalid — must be 2.5, 3.3, or 5.0")
    return v


def _validate_current(ch: str, c: float) -> float:
    """Validate current limit range."""
    if ch in ("CH1", "CH2") and not (0.0 <= c <= 3.2):
        raise ValueError(f"{ch} current {c}A out of range (0-3.2A)")
    return c


# ═══════════════════════════════════════════════════════════════════════════════
# Connection Manager — port 5025 for SPD3303X
# ═══════════════════════════════════════════════════════════════════════════════
class SPDConnection:
    """Persistent TCP socket to DC power supply (SCPI port 5025)."""

    def __init__(self) -> None:
        self._sock: Optional[socket.socket] = None
        self._host: str = ""
        self._timeout: float = 10.0

    @property
    def connected(self) -> bool:
        return self._sock is not None

    @property
    def host(self) -> str:
        return self._host

    def connect(self, host: str, timeout: float = 10.0) -> str:
        self._dispose_socket()
        self._host = host
        self._timeout = timeout
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((host, SCPI_PORT))
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = sock
        banner = self._drain_banner()
        log.info("Connected to SPD at %s:%d", host, SCPI_PORT)
        return f"Connected to {host}:{SCPI_PORT}" + (
            f"\nBanner: {banner}" if banner else ""
        )

    def disconnect(self) -> str:
        if self._sock:
            self._dispose_socket()
            return "Disconnected"
        return "Not connected"

    def send(self, command: str) -> str:
        self._ensure_connected()
        cmd = command.strip()
        full = (cmd + "\n").encode("utf-8")
        log.debug("SEND: %s", cmd)
        self._sock.sendall(full)  # type: ignore[union-attr]
        if "?" in cmd:
            return self._read_response()
        return ""

    def query(self, command: str) -> str:
        if not command.strip().endswith("?"):
            command = command.strip() + "?"
        return self.send(command)

    def safe_query(self, command: str, fallback: str = "N/A") -> str:
        try:
            return self.query(command).strip()
        except Exception:
            return fallback

    def _drain_banner(self) -> str:
        try:
            self._sock.settimeout(0.3)  # type: ignore[union-attr]
            data = self._sock.recv(READ_CHUNK)  # type: ignore[union-attr]
            self._sock.settimeout(self._timeout)  # type: ignore[union-attr]
            return data.decode("utf-8", errors="replace").strip()
        except (socket.timeout, OSError):
            self._sock.settimeout(self._timeout)  # type: ignore[union-attr]
            return ""

    def _read_response(self) -> str:
        sock = self._sock
        sock.settimeout(self._timeout)  # type: ignore[union-attr]
        response = b""
        try:
            while len(response) < MAX_RESPONSE_BYTES:
                chunk = sock.recv(READ_CHUNK)  # type: ignore[union-attr]
                if not chunk:
                    break
                response += chunk
                if b"\n" in chunk:
                    break
                sock.settimeout(0.5)  # type: ignore[union-attr]
        except socket.timeout:
            pass
        finally:
            sock.settimeout(self._timeout)  # type: ignore[union-attr]
        result = response.decode("utf-8", errors="replace").strip()
        log.debug("RECV: %s", result[:200])
        return result

    def _dispose_socket(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _ensure_connected(self) -> None:
        if not self._sock:
            raise RuntimeError("Not connected. Use 'connect' first.")


conn = SPDConnection()


# ═══════════════════════════════════════════════════════════════════════════════
# Tool schemas
# ═══════════════════════════════════════════════════════════════════════════════

TOOLS: list[dict[str, Any]] = [
    # ── Connection ──────────────────────────────────────────────────────────
    {
        "name": "connect",
        "description": "Connect to SPD3303X DC power supply via TCP/IP (port 5025). Call FIRST.",
        "schema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "description": "IP address or hostname"},
                "timeout": {"type": "number", "description": "Timeout in seconds (default 10)", "default": 10.0},
            },
            "required": ["host"],
        },
    },
    {
        "name": "disconnect",
        "description": "Disconnect from the power supply.",
        "schema": {"type": "object", "properties": {}},
    },
    {
        "name": "send_command",
        "description": "Send any raw SCPI command.",
        "schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "SCPI command, e.g. '*IDN?', 'CH1:VOLTage 5.0'"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "get_id",
        "description": "Get device identity (*IDN?).",
        "schema": {"type": "object", "properties": {}},
    },
    # ── Output Control ──────────────────────────────────────────────────────
    {
        "name": "set_output",
        "description": "Turn channel output ON or OFF. CH3 can also be controlled individually.",
        "schema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": CHANNELS, "description": "Target channel"},
                "state": {"type": "boolean", "description": "ON (true) or OFF (false)"},
            },
            "required": ["channel", "state"],
        },
    },
    {
        "name": "set_all_outputs",
        "description": "Turn ALL channels ON or OFF at once (common operation).",
        "schema": {
            "type": "object",
            "properties": {
                "state": {"type": "boolean", "description": "ON (true) or OFF (false)"},
            },
            "required": ["state"],
        },
    },
    # ── Voltage / Current ───────────────────────────────────────────────────
    {
        "name": "configure_channel",
        "description": "Set voltage and/or current limit for a channel. Also supports setting CH3 voltage level (2.5V/3.3V/5V).",
        "schema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": CHANNELS, "description": "CH1/CH2 for V/I setting, CH3 for voltage level only"},
                "voltage": {"type": "number", "description": "Set voltage in Volts (CH1/CH2: 0-32V, CH3: 2.5, 3.3, or 5.0)"},
                "current": {"type": "number", "description": "Current limit in Amps (CH1/CH2 only: 0-3.2A)"},
            },
            "required": ["channel"],
        },
    },
    {
        "name": "get_channel",
        "description": "Read set voltage, set current, measured voltage, measured current, and measured power for a channel.",
        "schema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": CHANNELS},
            },
            "required": ["channel"],
        },
    },
    # ── Measurements ────────────────────────────────────────────────────────
    {
        "name": "measure",
        "description": "Read actual output values: voltage, current, and power for a channel.",
        "schema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": CHANNELS, "description": "Channel to measure"},
            },
            "required": ["channel"],
        },
    },
    # ── Channel Selection ───────────────────────────────────────────────────
    {
        "name": "select_channel",
        "description": "Select the active channel for subsequent front-panel-style operations. The SPD3303X has a channel selection model: many commands operate on the currently selected channel.",
        "schema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": CHANNELS},
            },
            "required": ["channel"],
        },
    },
    # ── Track Mode ──────────────────────────────────────────────────────────
    {
        "name": "set_track_mode",
        "description": "Set CH1/CH2 tracking mode: 0=Independent (separate), 1=Series (CH1+CH2 in series), 2=Parallel (CH1+CH2 in parallel for double current).",
        "schema": {
            "type": "object",
            "properties": {
                "mode": {"type": "integer", "enum": TRACK_MODES,
                         "description": "0=Independent, 1=Series, 2=Parallel"},
            },
            "required": ["mode"],
        },
    },
    {
        "name": "get_track_mode",
        "description": "Read current tracking mode.",
        "schema": {"type": "object", "properties": {}},
    },
    # ── Timer ───────────────────────────────────────────────────────────────
    {
        "name": "configure_timer",
        "description": "Configure and control the output timer (automated test sequences). Up to 5 groups per channel, each with voltage/current/duration.",
        "schema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": ADJUSTABLE_CH, "description": "Target channel"},
                "group": {"type": "integer", "description": "Timer group (1-5)", "minimum": 1, "maximum": 5},
                "voltage": {"type": "number", "description": "Voltage for this group in Volts"},
                "current": {"type": "number", "description": "Current for this group in Amps"},
                "duration": {"type": "number", "description": "Duration in seconds"},
                "state": {"type": "boolean", "description": "Enable/disable timer for this channel"},
            },
            "required": ["channel"],
        },
    },
    {
        "name": "get_timer",
        "description": "Read timer configuration for a group.",
        "schema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": ADJUSTABLE_CH},
                "group": {"type": "integer", "description": "Timer group (1-5)", "minimum": 1, "maximum": 5},
            },
            "required": ["channel", "group"],
        },
    },
    # ── Waveform Display ────────────────────────────────────────────────────
    {
        "name": "set_waveform_display",
        "description": "Turn the waveform display (graphical output monitor) ON or OFF for a channel.",
        "schema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": ADJUSTABLE_CH},
                "state": {"type": "boolean", "description": "ON/OFF"},
            },
            "required": ["channel", "state"],
        },
    },
    # ── Front Panel Lock ────────────────────────────────────────────────────
    {
        "name": "lock_panel",
        "description": "Lock or unlock the front panel buttons (prevents accidental changes during remote control).",
        "schema": {
            "type": "object",
            "properties": {
                "lock": {"type": "boolean", "description": "true=lock panel, false=unlock"},
            },
            "required": ["lock"],
        },
    },
    # ── Save / Recall ───────────────────────────────────────────────────────
    {
        "name": "save_state",
        "description": "Save current instrument state to internal memory (slot 1-5).",
        "schema": {
            "type": "object",
            "properties": {
                "slot": {"type": "integer", "description": "Memory slot 1-5", "minimum": 1, "maximum": 5},
            },
            "required": ["slot"],
        },
    },
    {
        "name": "recall_state",
        "description": "Recall instrument state from internal memory (slot 1-5).",
        "schema": {
            "type": "object",
            "properties": {
                "slot": {"type": "integer", "description": "Memory slot 1-5", "minimum": 1, "maximum": 5},
            },
            "required": ["slot"],
        },
    },
    # ── Network ─────────────────────────────────────────────────────────────
    {
        "name": "configure_network",
        "description": "Configure network settings: IP, subnet mask, gateway, DHCP.",
        "schema": {
            "type": "object",
            "properties": {
                "dhcp": {"type": "boolean", "description": "Enable/disable DHCP"},
                "ip": {"type": "string", "description": "Static IP address (e.g. 192.168.1.50)"},
                "mask": {"type": "string", "description": "Subnet mask (e.g. 255.255.255.0)"},
                "gateway": {"type": "string", "description": "Default gateway"},
            },
        },
    },
    {
        "name": "get_network",
        "description": "Read current network settings.",
        "schema": {"type": "object", "properties": {}},
    },
    # ── Status ──────────────────────────────────────────────────────────────
    {
        "name": "get_status",
        "description": "Read system status (CV/CC mode states, output states, error). Returns hex status byte.",
        "schema": {"type": "object", "properties": {}},
    },
    # ── Quick Snapshot ──────────────────────────────────────────────────────
    {
        "name": "quick_snapshot",
        "description": "Quick overview: all 3 channels' set voltage/current, measured values, output states, track mode, and status.",
        "schema": {"type": "object", "properties": {}},
    },
]


# ═══════════════════════════════════════════════════════════════════════════════
# Handlers
# ═══════════════════════════════════════════════════════════════════════════════

def h_connect(args: dict[str, Any]) -> str:
    host = _validate_host(args["host"])
    return conn.connect(host, args.get("timeout", 10.0))


def h_disconnect(args: dict[str, Any]) -> str:
    return conn.disconnect()


def h_send_command(args: dict[str, Any]) -> str:
    return conn.send(args["command"])


def h_get_id(args: dict[str, Any]) -> str:
    return conn.query("*IDN?")


# ── Output ──────────────────────────────────────────────────────────────────

def h_set_output(args: dict[str, Any]) -> str:
    ch = args["channel"]
    val = "ON" if args["state"] else "OFF"
    conn.send(f"OUTPut {ch},{val}")
    return f"{ch} output: {val}"


def h_set_all_outputs(args: dict[str, Any]) -> str:
    val = "ON" if args["state"] else "OFF"
    for ch in CHANNELS:
        conn.send(f"OUTPut {ch},{val}")
    return f"All outputs: {val}"


# ── Voltage / Current ───────────────────────────────────────────────────────

def h_configure_channel(args: dict[str, Any]) -> str:
    ch = args["channel"]
    lines: list[str] = []

    if "voltage" in args:
        v = _validate_voltage(ch, args["voltage"])
        conn.send(f"{ch}:VOLTage {v}")
        lines.append(f"  Voltage: {v} V")
    if "current" in args:
        if ch != "CH3":
            c = _validate_current(ch, args["current"])
            conn.send(f"{ch}:CURRent {c}")
            lines.append(f"  Current Limit: {c} A")
        else:
            lines.append("  CH3 current is fixed at 3.2A (cannot be set)")

    if not lines:
        return f"{ch}: no parameters specified"
    return f"{ch} configured:\n" + "\n".join(lines)


def h_get_channel(args: dict[str, Any]) -> str:
    ch = args["channel"]
    lines = [f"{ch}:"]

    # Set values
    lines.append(f"  Set Voltage: {conn.safe_query(f'{ch}:VOLTage?')} V")

    if ch != "CH3":
        lines.append(f"  Set Current: {conn.safe_query(f'{ch}:CURRent?')} A")

    # Measured values
    lines.append(f"  Measured Voltage: {conn.safe_query(f'MEASure:VOLTage? {ch}')} V")
    lines.append(f"  Measured Current: {conn.safe_query(f'MEASure:CURRent? {ch}')} A")
    lines.append(f"  Measured Power: {conn.safe_query(f'MEASure:POWEr? {ch}')} W")

    return "\n".join(lines)


# ── Measurements ────────────────────────────────────────────────────────────

def h_measure(args: dict[str, Any]) -> str:
    ch = args["channel"]
    v = conn.query(f"MEASure:VOLTage? {ch}")
    c = conn.query(f"MEASure:CURRent? {ch}")
    p = conn.query(f"MEASure:POWEr? {ch}")
    return f"{ch}: {v} V, {c} A, {p} W"


# ── Channel Selection ───────────────────────────────────────────────────────

def h_select_channel(args: dict[str, Any]) -> str:
    ch = args["channel"]
    conn.send(f"INSTrument {ch}")
    sel = conn.query("INSTrument?")
    return f"Selected channel: {sel}"


# ── Track Mode ──────────────────────────────────────────────────────────────

def h_set_track_mode(args: dict[str, Any]) -> str:
    mode = args["mode"]
    labels = {0: "Independent", 1: "Series", 2: "Parallel"}
    conn.send(f"OUTPut:TRACK {mode}")
    return f"Track mode: {mode} ({labels.get(mode, 'Unknown')})"


def h_get_track_mode(args: dict[str, Any]) -> str:
    mode = conn.safe_query("OUTPut:TRACK?", "?")
    labels = {"0": "Independent", "1": "Series", "2": "Parallel"}
    return f"Track mode: {mode} ({labels.get(mode, 'Unknown')})"


# ── Timer ───────────────────────────────────────────────────────────────────

def h_configure_timer(args: dict[str, Any]) -> str:
    ch = args["channel"]
    lines: list[str] = []

    if all(k in args for k in ("group", "voltage", "current", "duration")):
        g = args["group"]
        conn.send(f"TIMEr:SET {ch},{g},{args['voltage']},{args['current']},{args['duration']}")
        lines.append(f"  Group {g}: {args['voltage']}V, {args['current']}A, {args['duration']}s")

    if "state" in args:
        val = "ON" if args["state"] else "OFF"
        conn.send(f"TIMEr {ch},{val}")
        lines.append(f"  Timer: {val}")

    return f"{ch} timer:\n" + "\n".join(lines)


def h_get_timer(args: dict[str, Any]) -> str:
    ch = args["channel"]
    g = args["group"]
    resp = conn.query(f"TIMEr:SET? {ch},{g}")
    return f"{ch} Timer Group {g}: {resp}"


# ── Waveform Display ────────────────────────────────────────────────────────

def h_set_waveform_display(args: dict[str, Any]) -> str:
    ch = args["channel"]
    val = "ON" if args["state"] else "OFF"
    conn.send(f"OUTPut:WAVE {ch},{val}")
    return f"{ch} waveform display: {val}"


# ── Panel Lock ──────────────────────────────────────────────────────────────

def h_lock_panel(args: dict[str, Any]) -> str:
    if args["lock"]:
        conn.send("*LOCK")
        return "Front panel LOCKED"
    else:
        conn.send("*UNLOCK")
        return "Front panel UNLOCKED"


# ── Save / Recall ───────────────────────────────────────────────────────────

def h_save_state(args: dict[str, Any]) -> str:
    slot = args["slot"]
    conn.send(f"*SAV {slot}")
    return f"State saved to slot {slot}"


def h_recall_state(args: dict[str, Any]) -> str:
    slot = args["slot"]
    conn.send(f"*RCL {slot}")
    return f"State recalled from slot {slot}"


# ── Network ─────────────────────────────────────────────────────────────────

def h_configure_network(args: dict[str, Any]) -> str:
    lines: list[str] = []
    if "dhcp" in args:
        val = "ON" if args["dhcp"] else "OFF"
        conn.send(f"DHCP {val}")
        lines.append(f"DHCP: {val}")
    for key, cmd in [("ip", "IPaddr"), ("mask", "MASKaddr"), ("gateway", "GATEaddr")]:
        if key in args:
            v = _validate_addr(str(args[key]), key)
            conn.send(f"{cmd} {v}")
            lines.append(f"{key}: {v}")
    return "Network:\n" + "\n".join(f"  - {l}" for l in lines)


def h_get_network(args: dict[str, Any]) -> str:
    return (
        f"Network:\n"
        f"  IP: {conn.safe_query('IPaddr?')}\n"
        f"  Mask: {conn.safe_query('MASKaddr?')}\n"
        f"  Gateway: {conn.safe_query('GATEaddr?')}\n"
        f"  DHCP: {conn.safe_query('DHCP?')}"
    )


# ── Status ──────────────────────────────────────────────────────────────────

def h_get_status(args: dict[str, Any]) -> str:
    return (
        f"Device: {conn.safe_query('*IDN?')}\n"
        f"Version: {conn.safe_query('SYSTem:VERSion?')}\n"
        f"Status: 0x{conn.safe_query('SYSTem:STATus?', '0')}\n"
        f"Error: {conn.safe_query('SYSTem:ERRor?')}"
    )


# ── Quick Snapshot ──────────────────────────────────────────────────────────

def h_quick_snapshot(args: dict[str, Any]) -> str:
    lines = ["=== SPD3303X Quick Snapshot ===", ""]
    lines.append(f"Device: {conn.safe_query('*IDN?', 'Unknown')}")
    lines.append(f"IP: {conn.host}")

    # Track mode
    mode = conn.safe_query("OUTPut:TRACK?", "?")
    labels = {"0": "Independent", "1": "Series", "2": "Parallel"}
    lines.append(f"Track Mode: {mode} ({labels.get(mode, '?')})")

    # Panel lock
    lock = conn.safe_query("*LOCK?", "0")
    lines.append(f"Panel Lock: {'LOCKED' if lock == '1' else 'Unlocked'}")

    lines.append("")

    for ch in CHANNELS:
        v_set = conn.safe_query(f"{ch}:VOLTage?", "?")
        v_meas = conn.safe_query(f"MEASure:VOLTage? {ch}", "?")
        c_meas = conn.safe_query(f"MEASure:CURRent? {ch}", "?")
        p_meas = conn.safe_query(f"MEASure:POWEr? {ch}", "?")

        if ch != "CH3":
            i_set = conn.safe_query(f"{ch}:CURRent?", "?")
            lines.append(
                f"  {ch}: Set={v_set}V/{i_set}A | "
                f"Meas={v_meas}V, {c_meas}A, {p_meas}W"
            )
        else:
            lines.append(
                f"  {ch}: Set={v_set}V | "
                f"Meas={v_meas}V, {c_meas}A, {p_meas}W"
            )

    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════════
# Dispatch
# ═══════════════════════════════════════════════════════════════════════════════

HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "connect": h_connect,
    "disconnect": h_disconnect,
    "send_command": h_send_command,
    "get_id": h_get_id,
    "set_output": h_set_output,
    "set_all_outputs": h_set_all_outputs,
    "configure_channel": h_configure_channel,
    "get_channel": h_get_channel,
    "measure": h_measure,
    "select_channel": h_select_channel,
    "set_track_mode": h_set_track_mode,
    "get_track_mode": h_get_track_mode,
    "configure_timer": h_configure_timer,
    "get_timer": h_get_timer,
    "set_waveform_display": h_set_waveform_display,
    "lock_panel": h_lock_panel,
    "save_state": h_save_state,
    "recall_state": h_recall_state,
    "configure_network": h_configure_network,
    "get_network": h_get_network,
    "get_status": h_get_status,
    "quick_snapshot": h_quick_snapshot,
}


# ═══════════════════════════════════════════════════════════════════════════════
# MCP Server
# ═══════════════════════════════════════════════════════════════════════════════

app = Server("spd-mcp")


@app.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(name=t["name"], description=t["description"], inputSchema=t["schema"])
        for t in TOOLS
    ]


@app.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    handler = HANDLERS.get(name)
    if handler is None:
        return [TextContent(type="text", text=f"ERROR: Unknown tool '{name}'")]
    try:
        result = handler(arguments)
        return [TextContent(type="text", text=str(result))]
    except Exception as e:
        log.error("Tool '%s' failed: %s", name, e, exc_info=True)
        return [TextContent(type="text", text=f"ERROR [{name}]: {e}")]


async def main() -> None:
    log.info("Starting SPD MCP Server (Siglent SPD3303X)")
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())

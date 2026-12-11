"""Configuration and the narrow protocol shared by the dashboard and scheduler."""

import json
import os
from pathlib import Path
import re
import socket

from release_train import VERSION, load_manifest


MANIFEST = Path(__file__).resolve().parents[1] / "release-train.toml"
SOCKET_PATH = Path(os.environ.get("RELEASE_SOCKET", "/ipc/scheduler.sock"))
PUBLIC_STATUS = Path(os.environ.get("RELEASE_STATUS", "/status/status.json"))
MAX_MESSAGE = 8192


def secret(name):
    value = Path(os.environ.get(f"{name}_FILE", f"/run/secrets/{name.lower()}")).read_text().strip()
    if not value:
        raise ValueError(f"{name} secret must not be empty")
    return value


def manager_ids():
    ids = frozenset(item.strip() for item in os.environ.get("RELEASE_MANAGER_IDS", "").split(","))
    if not all(item.isascii() and item.isdecimal() and 0 < int(item) for item in ids):
        raise ValueError("Set RELEASE_MANAGER_IDS to comma-separated numeric GitHub account IDs")
    return ids


def read_message(stream):
    line = stream.readline(MAX_MESSAGE + 1)
    if len(line) > MAX_MESSAGE or not line.endswith(b"\n"):
        raise ValueError("Invalid scheduler message")
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("Invalid scheduler message")
    return value


def send_message(stream, value):
    data = json.dumps(value, separators=(",", ":")).encode() + b"\n"
    if len(data) > MAX_MESSAGE:
        raise ValueError("Scheduler message too large")
    stream.write(data)
    stream.flush()


def scheduler_request(value):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(4)
        client.connect(str(SOCKET_PATH))
        with client.makefile("rwb") as stream:
            send_message(stream, value)
            return read_message(stream)


def stable_version(value):
    return (isinstance(value, str) and len(value) <= 64 and VERSION.fullmatch(value)
            and not re.search(r"(?i)-(?:snapshot|rc)(?:[.\-]|$)", value))


def engine_branch(value):
    return (isinstance(value, str) and len(value) <= 160
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]*", value)
            and ".." not in value and "//" not in value and not value.endswith(("/", ".", ".lock")))


def validate_request(value, allowed, repositories):
    if not isinstance(value.get("actor"), str) or value["actor"] not in allowed:
        raise PermissionError("Release manager required")
    action = value.get("action")
    if action in ("resume", "promote", "cancel") and value.keys() == {"actor", "action", "job"}:
        if not isinstance(value["job"], str) or not re.fullmatch(r"[a-f0-9]{32}", value["job"]):
            raise ValueError("Invalid release plan identifier")
        return value
    if action == "preview" and value.keys() == {"actor", "action", "branch", "dry_run"}:
        if not engine_branch(value["branch"]) or type(value["dry_run"]) is not bool:
            raise ValueError("Choose an engine branch")
        return value
    if (action != "stage" or value.keys() != {"actor", "action", "job", "overrides"}
            or not isinstance(value["job"], str) or not re.fullmatch(r"[a-f0-9]{32}", value["job"])):
        raise ValueError("Invalid release request")
    overrides = value["overrides"]
    if (not isinstance(overrides, dict) or not overrides.keys() <= repositories.keys()
            or not all(stable_version(version) for version in overrides.values())):
        raise ValueError("Overrides must use known repository names and stable versions")
    return value


def manifest():
    return load_manifest(MANIFEST)

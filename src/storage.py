# storage.py
#
# Copyright 2026 ZingyTomato
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
from datetime import datetime, timezone

from gi.repository import GLib

from . import netinfo

MAX_SCAN_HISTORY = 50
REGISTRY_VERSION = 2


def _data_dir():
    path = os.path.join(GLib.get_user_data_dir(), "netpeek")
    os.makedirs(path, exist_ok=True)
    return path


def _path_for(name):
    return os.path.join(_data_dir(), name)


def _devices_path():
    return _path_for("devices.json")


def _scans_path():
    return _path_for("scans.json")


def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def _save_json(path, data):
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


def _now():
    return datetime.now(timezone.utc).isoformat()


def network_id_for_range(ip_range):
    """Fallback network identity for ranges without a detectable LAN."""
    return f"range:{netinfo.canonical_host_span(ip_range)}"


def _empty_registry():
    return {"version": REGISTRY_VERSION, "networks": {}}


def _network_bucket(registry, network_id):
    networks = registry.setdefault("networks", {})
    bucket = networks.setdefault(network_id, {})
    bucket.setdefault("metadata", {})
    bucket.setdefault("devices", {})
    return bucket


def _context_metadata(context):
    return {
        "kind": context.get("kind", ""),
        "subnet": context.get("subnet", ""),
        "gateway_ip": context.get("gateway_ip", ""),
        "gateway_mac": context.get("gateway_mac", ""),
        "interface": context.get("interface", ""),
    }


def _resolve_network_id(registry, network_id):
    aliases = registry.get("aliases", {})
    return aliases.get(network_id, network_id)


def _legacy_network_id(context):
    subnet = context.get("subnet", "")
    mac = context.get("gateway_mac", "")
    if context.get("kind") == "gateway" and mac and subnet:
        return f"gwmac:{mac}|subnet:{subnet}"
    if context.get("kind") == "subnet" and subnet:
        return f"subnet:{subnet}"
    return None


def _merge_bucket(target, source):
    metadata = target.setdefault("metadata", {})
    for key, value in source.get("metadata", {}).items():
        if value and not metadata.get(key):
            metadata[key] = value
    devices = target.setdefault("devices", {})
    for ip, record in source.get("devices", {}).items():
        devices.setdefault(ip, record)


def _migrate_network_id(registry, network_id, context):
    """Collapse interface-scoped buckets back to gateway + subnet IDs."""
    canonical_id = _legacy_network_id(context) or network_id
    networks = registry.setdefault("networks", {})
    matched_iface_ids = [
        key for key in list(networks)
        if key.startswith("iface:") and key.endswith("|" + canonical_id)
    ]
    remaining_iface_ids = list(matched_iface_ids)
    if canonical_id not in networks and remaining_iface_ids:
        networks[canonical_id] = networks.pop(remaining_iface_ids.pop(0))
    if canonical_id in networks:
        for iface_id in remaining_iface_ids:
            _merge_bucket(networks[canonical_id], networks.pop(iface_id))

    alias_iface_ids = {
        key for key, target in (registry.get("aliases") or {}).items()
        if key.startswith("iface:") and key.endswith("|" + canonical_id)
    }
    all_iface_ids = set(matched_iface_ids) | alias_iface_ids
    if all_iface_ids:
        aliases = registry.setdefault("aliases", {})
        for iface_id in all_iface_ids:
            aliases[iface_id] = canonical_id
    aliases = registry.get("aliases")
    if isinstance(aliases, dict) and aliases:
        for source, target in list(aliases.items()):
            resolved = target
            if (resolved.startswith("iface:")
                    and resolved.endswith("|" + canonical_id)):
                resolved = canonical_id
            if source == resolved:
                aliases.pop(source, None)
            else:
                aliases[source] = resolved
        if not aliases:
            registry.pop("aliases", None)
    return canonical_id


def _claim_pending_legacy(registry, bucket):
    pending = registry.get("pending_legacy")
    if not pending:
        return
    devices = bucket.setdefault("devices", {})
    for ip, record in pending.items():
        if ip not in devices and isinstance(record, dict):
            devices[ip] = record
    registry.pop("pending_legacy", None)


def _migrate_registry(raw):
    registry = _empty_registry()
    if not isinstance(raw, dict):
        return registry
    if raw.get("version") == REGISTRY_VERSION:
        if isinstance(raw.get("networks"), dict):
            registry["networks"] = raw["networks"]
        pending = raw.get("pending_legacy")
        if isinstance(pending, dict) and pending:
            registry["pending_legacy"] = pending
        aliases = raw.get("aliases")
        if isinstance(aliases, dict) and aliases:
            registry["aliases"] = aliases
        return registry

    legacy = {ip: record for ip, record in raw.items()
              if isinstance(record, dict)}
    if not legacy:
        return registry
    context = netinfo.build_local_network_context()
    if context and context.get("kind") in ("gateway", "subnet"):
        bucket = _network_bucket(registry, context["id"])
        bucket["metadata"].update(_context_metadata(context))
        bucket["devices"].update(legacy)
    else:
        registry["pending_legacy"] = legacy
    return registry


def _load_registry():
    raw = _load_json(_devices_path(), {})
    is_current = (isinstance(raw, dict)
                  and raw.get("version") == REGISTRY_VERSION
                  and isinstance(raw.get("networks"), dict))
    registry = _migrate_registry(raw)
    if not is_current and (raw or registry.get("networks")
                           or registry.get("pending_legacy")):
        _save_json(_devices_path(), registry)
    return registry


def load_devices():
    """Return the versioned device registry."""
    return _load_registry()


def save_devices(devices):
    _save_json(_devices_path(), devices)


def load_scans():
    """Return saved scans, newest first."""
    return _load_json(_scans_path(), [])


def save_scans(scans):
    _save_json(_scans_path(), scans)


def set_custom_name(network_id, ip, name):
    if not network_id or not ip:
        return
    registry = _load_registry()
    network_id = _resolve_network_id(registry, network_id)
    bucket = _network_bucket(registry, network_id)
    if (network_id.startswith(("gwmac:", "subnet:"))
            or "|gwmac:" in network_id or "|subnet:" in network_id):
        _claim_pending_legacy(registry, bucket)
    record = bucket["devices"].setdefault(ip, {})
    record["custom_name"] = name
    save_devices(registry)


def apply_custom_names(devices, network_id):
    """Return devices with custom names refreshed from their network scope."""
    registry = _load_registry()
    network_id = _resolve_network_id(registry, network_id)
    bucket = registry.get("networks", {}).get(network_id, {})
    records = bucket.get("devices", {})
    refreshed = []
    for device in devices:
        record = records.get(device.get("ip", ""))
        merged = dict(device)
        merged["network_id"] = network_id
        if record is not None:
            merged["custom_name"] = record.get("custom_name", "")
        refreshed.append(merged)
    return refreshed


def record_scan(ip_range, devices, deep_scan=False, duration_seconds=0.0,
                stopped=False, network_context=None):
    """Save a scan and tag devices with names and known status."""
    context = dict(network_context or {})
    network_id = context.get("id") or network_id_for_range(ip_range)
    if not context:
        context = {
            "kind": "range",
            "subnet": "",
            "gateway_ip": "",
            "gateway_mac": "",
            "interface": "",
        }
    context["id"] = network_id

    registry = _load_registry()
    network_id = _migrate_network_id(registry, network_id, context)
    context["id"] = network_id
    now = _now()
    bucket = _network_bucket(registry, network_id)
    metadata = bucket["metadata"]
    metadata.update(_context_metadata(context))
    metadata["last_seen"] = now
    if context.get("kind") in ("gateway", "subnet"):
        _claim_pending_legacy(registry, bucket)

    records = bucket["devices"]
    annotated = []

    for device in devices:
        key = device.get("ip", "")
        existing = records.get(key)
        known = existing is not None

        record = existing or {"first_seen": now}
        record["last_seen"] = now
        record["last_ip"] = device.get("ip", "")
        record["last_hostname"] = device.get("hostname", "")
        record.setdefault("custom_name", "")
        records[key] = record

        enriched = dict(device)
        enriched["custom_name"] = record["custom_name"]
        enriched["known"] = known
        enriched["network_id"] = network_id
        annotated.append(enriched)

    save_devices(registry)

    scans = load_scans()
    scan = {
        "timestamp": now,
        "ip_range": ip_range,
        "network_id": network_id,
        "network": context,
        "devices": annotated,
        "deep_scan": deep_scan,
        "duration_seconds": duration_seconds,
        "stopped": stopped,
    }
    scans.insert(0, scan)
    save_scans(scans[:MAX_SCAN_HISTORY])

    return annotated, scan


def delete_scan(timestamp):
    """Remove a single scan history entry by its timestamp."""
    scans = load_scans()
    scans = [scan for scan in scans if scan.get("timestamp") != timestamp]
    save_scans(scans)


def restore_scan(scan):
    """Re-insert a previously deleted scan, keeping newest-first order.

    Used by the delete-undo toast. The device registry is cumulative and
    intentionally left untouched.
    """
    scans = [s for s in load_scans()
             if s.get("timestamp") != scan.get("timestamp")]
    scans.append(dict(scan))
    scans.sort(key=lambda s: s.get("timestamp", ""), reverse=True)
    save_scans(scans[:MAX_SCAN_HISTORY])

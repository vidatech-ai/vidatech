# =============================================================================
# VIDATECH WIFI — Devices API
# backend/api/devices.py
# =============================================================================

import logging
import threading
import time
from fastapi import APIRouter, HTTPException, Depends, Request, BackgroundTasks
from auth.dependencies import require_admin
from db import get_db
from utils import utcnow

logger = logging.getLogger("vidatech.devices")
router = APIRouter()


@router.post("/heartbeat")
async def device_heartbeat(request: Request):
    """Called by router when a device connects. Registers MAC+IP."""
    body = await request.json()
    mac = (body.get("mac_address") or "").lower().strip()
    ip = body.get("ip_address") or ""
    if not mac:
        return {"ok": False}
    db = get_db()
    existing = db.table("devices").select("id").eq("mac_address", mac).limit(1).execute()
    if existing.data:
        db.table("devices").update({
            "ip_address": ip,
            "last_seen_at": utcnow().isoformat(),
            "status": existing.data[0].get("status", "unknown"),
        }).eq("mac_address", mac).execute()
    else:
        db.table("devices").insert({
            "mac_address": mac,
            "ip_address": ip,
            "status": "unknown",
            "last_seen_at": utcnow().isoformat(),
        }).execute()
    return {"ok": True}


_router_status_cache = {"clients": [], "status": {}, "updated_at": None}

_status_lock = threading.Lock()


_last_written = {}
_REFRESH_SECONDS = 60


def _sync_devices_from_status(clients, public_ip):
    # Runs in a worker thread after the response is sent.
    # Skips if the previous run is still going, so runs cannot pile up.
    # Writes a device only when its IP/hostname changed or its last write is
    # older than _REFRESH_SECONDS, so steady-state pushes cost zero queries.
    if not _status_lock.acquire(blocking=False):
        return
    try:
        entries = {}
        for client in clients or []:
            mac = (client.get("mac") or "").lower().strip()
            if mac:
                entries[mac] = client
        if not entries:
            return
        now_m = time.monotonic()
        pub = public_ip or ""
        for old_mac in [m for m, v in _last_written.items() if now_m - v[3] > 3600]:
            _last_written.pop(old_mac, None)
        due = {}
        for mac, client in entries.items():
            ip = client.get("ip") or ""
            hostname = client.get("hostname") or None
            prev = _last_written.get(mac)
            if prev and prev[0] == ip and prev[1] == hostname and prev[2] == pub and now_m - prev[3] < _REFRESH_SECONDS:
                continue
            due[mac] = client
        if not due:
            return
        db = get_db()
        found = db.table("devices").select("mac_address").in_("mac_address", list(due.keys())).execute()
        existing = {(r.get("mac_address") or "").lower() for r in (found.data or [])}
        new_rows = []
        new_keys = []
        for mac, client in due.items():
            ip = client.get("ip") or ""
            hostname = client.get("hostname") or None
            if mac in existing:
                update_data = {
                    "ip_address": ip,
                    "last_seen_at": utcnow().isoformat(),
                    "hostname": hostname,
                }
                if public_ip:
                    update_data["session_token"] = public_ip
                db.table("devices").update(update_data).eq("mac_address", mac).execute()
                _last_written[mac] = (ip, hostname, pub, time.monotonic())
            else:
                new_rows.append({
                    "mac_address": mac,
                    "ip_address": ip,
                    "status": "unknown",
                    "last_seen_at": utcnow().isoformat(),
                    "session_token": public_ip if public_ip else None,
                })
                new_keys.append((mac, ip, hostname))
        if new_rows:
            db.table("devices").insert(new_rows).execute()
            for mac, ip, hostname in new_keys:
                _last_written[mac] = (ip, hostname, pub, time.monotonic())
    except Exception:
        logger.exception("router-status device sync failed")
    finally:
        _status_lock.release()


@router.post("/router-status")
async def push_router_status(request: Request, background_tasks: BackgroundTasks):
    """Called by router agent every 5 seconds to push connected clients and status."""
    global _router_status_cache
    body = await request.json()
    body["updated_at"] = utcnow().isoformat()
    _router_status_cache = body
    public_ip = (body.get("public_ip") or "").strip()
    background_tasks.add_task(_sync_devices_from_status, body.get("clients", []), public_ip)
    return {"ok": True}

@router.get("/router-status")
async def router_status():
    """Returns cached router status — live clients and router health."""
    return _router_status_cache


@router.post("/authorize")
async def authorize_device(request: Request):
    """
    Called by frontend after payment confirmed.
    Backend finds the client token from router and authorizes it.
    """
    import httpx
    body = await request.json()
    mac_address = (body.get("mac_address") or "").lower().strip()
    try:
        async with httpx.AsyncClient() as client:
            # Get live router clients
            res = await client.get("http://192.168.2.1/cgi-bin/ndsstatus", timeout=5)
            data = res.json()
            clients = data.get("clients", {})
            # Find token for this MAC
            token = None
            for mac, info in clients.items():
                if mac.lower() == mac_address:
                    token = info.get("token")
                    break
            if token:
                await client.get(f"http://192.168.2.1/cgi-bin/auth?tok={token}", timeout=5)
                return {"authorized": True, "token": token}
            return {"authorized": False, "reason": "client_not_found"}
    except Exception as e:
        return {"authorized": False, "reason": str(e)}
@router.post("/register-mac")
async def register_mac(request: Request):
    """Called by portal redirect page to bind public IP to MAC."""
    body = await request.json()
    mac = (body.get("mac") or "").lower().strip()
    if not mac or mac == "00:00:00:00:00:00":
        return {"ok": False}
    client_ip = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or request.client.host
    )
    db = get_db()
    db.table("devices").update({
        "session_token": client_ip,
    }).eq("mac_address", mac).execute()
    logger.info(f"register-mac: {mac} → public IP {client_ip}")
    return {"ok": True}


@router.get("/my-mac")
async def my_mac(request: Request):
    """Returns MAC by matching public IP stored at redirect time."""
    client_ip = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or request.client.host
    )
    db = get_db()
    result = db.table("devices").select("mac_address").eq(
        "session_token", client_ip
    ).order("last_seen_at", desc=True).limit(1).execute()
    if result.data and result.data[0]["mac_address"] not in (None, "00:00:00:00:00:00"):
        return {"mac_address": result.data[0]["mac_address"]}
    return {"mac_address": None}

@router.get("/")
async def list_devices(admin=Depends(require_admin)):
    db = get_db()
    result = db.table("devices").select(
        "*, users(full_name, phone)"
    ).order("last_seen_at", desc=True).execute()
    return result.data


@router.post("/{device_id}/block")
async def block_device(device_id: str, admin=Depends(require_admin)):
    db = get_db()
    result = db.table("devices").update({"status": "blocked"}).eq("id", device_id).execute()

    if not result.data:
        raise HTTPException(status_code=404, detail="Device not found.")

    device = result.data[0]

    # Terminate any active session for this device
    db.table("sessions").update({
        "status": "terminated",
        "terminated_at": utcnow().isoformat(),
        "termination_reason": "device_blocked",
    }).eq("mac_address", device["mac_address"]).eq("status", "active").execute()

    db.table("audit_logs").insert({
        "actor_id": admin["sub"],
        "actor_role": admin["role"],
        "action": "block",
        "target_table": "devices",
        "target_id": device_id,
        "description": f"Device {device['mac_address']} blocked.",
    }).execute()

    return {"message": "Device blocked."}


@router.post("/{device_id}/allow")
async def allow_device(device_id: str, admin=Depends(require_admin)):
    db = get_db()
    result = db.table("devices").update({
        "status": "whitelisted"
    }).eq("id", device_id).execute()

    if not result.data:
        raise HTTPException(status_code=404, detail="Device not found.")

    db.table("audit_logs").insert({
        "actor_id": admin["sub"],
        "actor_role": admin["role"],
        "action": "unblock",
        "target_table": "devices",
        "target_id": device_id,
        "description": f"Device whitelisted by admin.",
    }).execute()

    return {"message": "Device whitelisted."}

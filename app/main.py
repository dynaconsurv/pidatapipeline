"""
FastAPI application for the AVEVA PI to Oracle ERP Cloud Data Pipeline.
Serves REST endpoints for configuration, live monitoring, AF tree exploration,
and single-page web UI.
"""
from __future__ import annotations
import os
from datetime import datetime, timezone
import uuid
from contextlib import asynccontextmanager
from typing import Dict, Any, List, Optional
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse

from app.config import (
    load_settings, save_settings, load_mappings, save_mappings,
    load_field_mappings, save_field_mappings,
    get_oracle_custom_endpoints,
    DEFAULT_ORACLE_FIELD_MAPPINGS, DEFAULT_OCTAVE_FIELD_MAPPINGS
)
from app.field_mapper import build_destination_payload
from app.pi_client import PIWebApiClient
from app.oracle_erp_client import OracleERPCloudClient, sanitize_endpoint_url, build_oracle_endpoint_url
from app.j5_client import J5Client, DEFAULT_J5_URL
from app.pipeline import pipeline_engine
from app.storage import (
    get_pull_history,
    get_publish_history,
    record_publish_event,
    get_logs,
    add_log,
    get_received_deliveries,
    get_delivery_by_id,
    record_received_deliveries_batch,
    delete_received_delivery,
    clear_received_deliveries,
    clear_pull_history,
    clear_publish_history,
    clear_logs,
    clear_all_operational_data
)
from app.delivery_handler import (
    process_incoming_delivery,
    dispatch_delivery_to_oracle,
    dispatch_all_pending_deliveries,
    validate_delivery_security
)
from app.mock_erp_server import mock_erp_manager
from app.excel_parser import parse_telemetry_file, extract_standard_telemetry_row, parse_upload_request_body
from app.version import __version__, APP_NAME, GITHUB_REPO

STATIC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "static"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: start background pipeline if configured
    settings = load_settings()
    if settings.get("pipeline", {}).get("auto_start", True):
        pipeline_engine.start()
    add_log("INFO", "SYSTEM", f"{APP_NAME} v{__version__} ready.")
    yield
    # Shutdown: stop pipeline and mock server if running
    pipeline_engine.stop()
    mock_erp_manager.stop()


app = FastAPI(
    title=APP_NAME,
    description="Industrial IoT data pipeline pulling telemetry from AVEVA PI Web API and streaming into Oracle ERP Cloud.",
    version=__version__,
    lifespan=lifespan
)

# Prevent stale browser caching of frontend UI scripts and HTML
@app.middleware("http")
async def add_no_cache_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/") or request.url.path == "/":
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# Mount static assets
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def get_index():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_path):
        return FileResponse(
            index_path,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0"
            }
        )
    return JSONResponse({"message": "Data Pipeline API is online. Static UI file pending."})


# -------------------------------------------------------------
# Dashboard & Pipeline Operations
# -------------------------------------------------------------
@app.get("/api/dashboard")
def get_dashboard_summary():
    """Retrieve full live dashboard data: PI status, ERP status, last 5 pulls, countdown."""
    status = pipeline_engine.get_status()
    return status


@app.post("/api/pipeline/run-now")
def trigger_pipeline_run():
    """Manually trigger an immediate cycle (dispatch staged in endpoint mode, or pull & publish in pull mode)."""
    try:
        settings = load_settings()
        mode = settings.get("pipeline", {}).get("ingestion_mode", "endpoint")
        if mode == "endpoint":
            from app.delivery_handler import dispatch_all_pending_deliveries
            result = dispatch_all_pending_deliveries()
            return {"success": True, "mode": "endpoint", "result": result}
        else:
            result = pipeline_engine.execute_cycle()
            return {"success": True, "mode": "pull", "result": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/pipeline/pause")
def pause_pipeline():
    pipeline_engine.pause()
    return {"success": True, "is_paused": True}


@app.post("/api/pipeline/resume")
def resume_pipeline():
    pipeline_engine.resume()
    return {"success": True, "is_paused": False}


# -------------------------------------------------------------
# PI System Explorer / Notifications Delivery Ingestion Endpoints
# (Matches WebService REST delivery channel in PI System Explorer)
# -------------------------------------------------------------
@app.post("/api/security/generate-key")
def generate_api_key_endpoint():
    """Generates a secure random 32-character hexadecimal API Key."""
    import secrets
    new_key = f"pi_sec_{secrets.token_hex(16)}"
    return {"api_key": new_key}


@app.post("/api/v1/delivery")
@app.post("/api/v1/webhook")
@app.post("/api/v1/pi-notifications")
async def receive_pi_delivery(request: Request):
    """
    HTTP POST WebService Delivery Endpoint for AVEVA PI System Explorer / PI AF Notifications.
    Validates endpoint security (Option 1: API Key, Option 2: IP Whitelist)
    and temporarily stages incoming payload into data/received_deliveries.json prior to Oracle ERP dispatch.
    """
    client_ip = request.client.host if request.client else "Unknown"
    headers = dict(request.headers)
    query_params = dict(request.query_params)

    # Validate endpoint security
    is_valid, status_code, sec_err = validate_delivery_security(
        client_ip=client_ip,
        headers=headers,
        query_params=query_params
    )
    if not is_valid:
        return JSONResponse(status_code=status_code, content={"success": False, "error": sec_err})

    try:
        content_type = request.headers.get("content-type", "").lower()
        if "application/json" in content_type:
            raw_data = await request.json()
        else:
            raw_bytes = await request.body()
            if not raw_bytes:
                raw_data = {}
            else:
                try:
                    import json
                    raw_data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                except Exception:
                    raw_data = {"raw_text": raw_bytes.decode("utf-8", errors="replace")}
    except Exception as e:
        raw_data = {"parse_error": str(e)}

    result = process_incoming_delivery(
        raw_data,
        client_ip=client_ip,
        query_params=query_params,
        headers=headers
    )
    return JSONResponse(status_code=200, content=result)


@app.get("/api/deliveries")
def get_deliveries_list(
    limit: int = 0,
    status: Optional[str] = None,
    endpoint: Optional[str] = None,
    attribute: Optional[str] = None,
    search: Optional[str] = None
):
    """Retrieve staged deliveries received from PI System Explorer."""
    return get_received_deliveries(
        limit=limit,
        status=status,
        endpoint=endpoint,
        attribute=attribute,
        search=search
    )


@app.get("/api/deliveries/{delivery_id}")
def get_single_delivery(delivery_id: str):
    """Inspect full raw JSON and parsed metadata for a single delivery."""
    delivery = get_delivery_by_id(delivery_id)
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery record not found.")
    return delivery


@app.post("/api/deliveries/{delivery_id}/dispatch")
def trigger_delivery_dispatch(delivery_id: str):
    """Manually dispatch a staged delivery to Oracle ERP Cloud."""
    try:
        result = dispatch_delivery_to_oracle(delivery_id)
        return {"success": True, "result": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/deliveries/dispatch-pending")
def trigger_dispatch_all_pending():
    """Dispatch all deliveries currently staged and pending Oracle forwarding."""
    try:
        result = dispatch_all_pending_deliveries()
        return {"success": True, "result": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/deliveries/{delivery_id}")
def delete_single_delivery(delivery_id: str):
    """Delete a single staged delivery record from data/received_deliveries.json."""
    success = delete_received_delivery(delivery_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Delivery {delivery_id} not found in storage.")
    add_log("INFO", "SYSTEM", f"Staged delivery {delivery_id} deleted by user.")
    return {"success": True, "message": f"Delivery {delivery_id} deleted successfully."}


@app.delete("/api/deliveries")
def clear_deliveries_endpoint(filter: str = "ALL"):
    """
    Purge accumulated deliveries from data/received_deliveries.json.
    Query parameter 'filter': 'ALL' (purge all), 'PENDING' (purge unsent/failed), 'DISPATCHED' (purge sent).
    """
    count = clear_received_deliveries(status_filter=filter)
    add_log("INFO", "SYSTEM", f"Purged {count} delivery record(s) from JSON storage (filter: {filter}).")
    return {
        "success": True,
        "deleted_count": count,
        "filter": filter,
        "message": f"Successfully deleted {count} staged deliveries."
    }


@app.post("/api/storage/clear")
def clear_storage_data_endpoint(request: Dict[str, Any]):
    """
    Purge operational JSON storage files before production deployment.
    target options: 'deliveries', 'pull_history', 'publish_history', 'logs', 'all'.
    """
    target = request.get("target", "deliveries").lower()
    filter_mode = request.get("filter", "ALL")
    if target == "deliveries":
        count = clear_received_deliveries(status_filter=filter_mode)
        return {"success": True, "target": target, "filter": filter_mode, "deleted_count": count, "message": f"Deleted {count} staged deliveries ({filter_mode})."}
    elif target == "pull_history":
        count = clear_pull_history()
        return {"success": True, "target": target, "deleted_count": count, "message": f"Deleted {count} pull history records."}
    elif target == "publish_history":
        count = clear_publish_history()
        return {"success": True, "target": target, "deleted_count": count, "message": f"Deleted {count} ERP publish records."}
    elif target == "logs":
        count = clear_logs()
        return {"success": True, "target": target, "deleted_count": count, "message": f"Deleted {count} diagnostic log records."}
    elif target in ("all", "preflight", "production_reset"):
        include_logs = bool(request.get("include_logs", False))
        results = clear_all_operational_data()
        if include_logs:
            results["logs_deleted"] = clear_logs()
        return {
            "success": True,
            "target": "all",
            "results": results,
            "message": "Operational test data purged. Configuration and mappings are strictly preserved."
        }
    else:
        raise HTTPException(status_code=400, detail=f"Unknown storage purge target: {target}")



@app.post("/api/deliveries/simulate")
def simulate_pi_delivery():
    """
    Generate and ingest a realistic sample PI AF Notification delivery
    with direct attributes (Tagname, Description, Value, Limit, Result, Timestamp)
    matching the PI Notification WebService setup without requiring manual attribute mapping.
    """
    import random
    now_iso = datetime.now(timezone.utc).isoformat()
    val = round(random.uniform(0.18, 0.42), 2)
    sample_tags = [
        {"tag": "TAG2", "desc": "Final Discharge Effluent Line", "limit": "LIMIT2", "result": "RESULTS2", "uom": "mg/L"},
        {"tag": "U320.CO", "desc": "CO Concentration Current Value", "limit": "1.00", "result": "Normal", "uom": "ppm"},
        {"tag": "EFFLUENT_PH", "desc": "Effluent Basin pH Monitor", "limit": "6.0-9.0", "result": "Normal", "uom": "pH"}
    ]
    chosen = random.choice(sample_tags)

    mock_payload = {
        "NotificationRule": "Process_Engineering_XZV",
        "Tagname": chosen["tag"],
        "Description": chosen["desc"],
        "Value": str(val),
        "Limit": chosen["limit"],
        "Result": chosen["result"],
        "UOM": chosen["uom"],
        "Timestamp": now_iso
    }
    result = process_incoming_delivery(mock_payload, client_ip="127.0.0.1 (Simulator)")
    return {"success": True, "delivery": result}



# -------------------------------------------------------------
# Settings API
# -------------------------------------------------------------
@app.get("/api/settings")
def get_pipeline_settings():
    return load_settings()


@app.post("/api/settings")
def update_pipeline_settings(settings: Dict[str, Any]):
    save_settings(settings)
    # Hot-reload scheduler interval if modified
    new_interval = settings.get("pipeline", {}).get("interval_seconds")
    if new_interval:
        pipeline_engine.set_interval(new_interval)
    add_log("INFO", "SYSTEM", "Pipeline configuration settings updated.")
    return {"success": True, "message": "Settings saved successfully to config/settings.json"}


@app.post("/api/settings/test-pi")
def test_pi_connection(config: Dict[str, Any] = None):
    """Test connection to AVEVA PI Web API using provided or stored config."""
    is_stored = False
    if not config:
        stored = load_settings()
        config = stored.get("pi_web_api", {})
        is_stored = True
    client = PIWebApiClient(config)
    result = client.test_connection()
    if is_stored or result.get("success"):
        pipeline_engine.refresh_pi_connection_status(result)
    return result


@app.post("/api/settings/test-erp")
def test_oracle_erp_connection(config: Dict[str, Any] = None):
    """Test connection to Oracle ERP Cloud API and token handshake."""
    if not config:
        stored = load_settings()
        config = stored.get("oracle_erp", {})
    client = OracleERPCloudClient(config)
    result = client.test_connection()
    return result


@app.post("/api/settings/test-oracledev")
def test_oracledev_connection(config: Dict[str, Any] = None):
    """Test connection to Oracle Dev API and token handshake."""
    if not config:
        stored = load_settings()
        config = stored.get("oracledev", {})
    client = OracleERPCloudClient(config)
    result = client.test_connection()
    return result


@app.post("/api/settings/test-j5")
def test_j5_connection(config: Dict[str, Any] = None):
    """Test connection to Octave Inbound Message API endpoint using HTTP Basic Authentication."""
    if not config:
        stored = load_settings()
        config = stored.get("j5_endpoint", {})
    client = J5Client(config)
    result = client.test_connection()
    return result


@app.post("/api/settings/test-j5dev")
def test_j5dev_connection(config: Dict[str, Any] = None):
    """Test connection to Octave Dev Inbound Message API endpoint using HTTP Basic Authentication."""
    if not config:
        stored = load_settings()
        config = stored.get("j5dev_endpoint", {})
    client = J5Client(config)
    result = client.test_connection()
    return result


# -------------------------------------------------------------
# Attribute Mappings API & PI AF Explorer
# -------------------------------------------------------------
@app.get("/api/mappings")
def get_attribute_mappings():
    return load_mappings()


@app.post("/api/mappings")
def update_attribute_mappings(mappings: List[Dict[str, Any]]):
    save_mappings(mappings)
    add_log("INFO", "PIPELINE", f"Updated {len(mappings)} attribute mappings in config/mappings.json")
    return {"success": True, "count": len(mappings)}


@app.get("/api/field-mappings")
def get_field_mappings():
    """Retrieve configurable payload field/parameter schema mappings for Oracle and Octave."""
    return load_field_mappings()


@app.post("/api/field-mappings")
def update_field_mappings(mappings: Dict[str, Any]):
    """Update configurable payload field/parameter schema mappings for Oracle and Octave."""
    save_field_mappings(mappings)
    ora_cnt = len(mappings.get("oracle", [])) if isinstance(mappings.get("oracle"), list) else 0
    oct_cnt = len(mappings.get("octave", [])) if isinstance(mappings.get("octave"), list) else 0
    add_log("INFO", "CONFIG", f"Saved schema field mappings: {ora_cnt} Oracle parameters, {oct_cnt} Octave parameters")
    return {"success": True, "oracle_count": ora_cnt, "octave_count": oct_cnt}


@app.post("/api/field-mappings/reset")
def reset_field_mappings(target: Optional[str] = None):
    """Reset payload parameter mappings for Prod and Dev to factory defaults."""
    current = load_field_mappings()
    if target in ("oracle_prod", "oracle"):
        current["oracle_prod"] = [dict(x) for x in DEFAULT_ORACLE_PROD_FIELD_MAPPINGS]
    elif target in ("oracle_dev", "oracledev"):
        current["oracle_dev"] = [dict(x) for x in DEFAULT_ORACLE_DEV_FIELD_MAPPINGS]
    elif target in ("octave_prod", "octave", "j5"):
        current["octave_prod"] = [dict(x) for x in DEFAULT_OCTAVE_PROD_FIELD_MAPPINGS]
    elif target in ("octave_dev", "octavedev", "j5dev"):
        current["octave_dev"] = [dict(x) for x in DEFAULT_OCTAVE_DEV_FIELD_MAPPINGS]
    else:
        current = {
            "oracle_prod": [dict(x) for x in DEFAULT_ORACLE_PROD_FIELD_MAPPINGS],
            "oracle_dev": [dict(x) for x in DEFAULT_ORACLE_DEV_FIELD_MAPPINGS],
            "octave_prod": [dict(x) for x in DEFAULT_OCTAVE_PROD_FIELD_MAPPINGS],
            "octave_dev": [dict(x) for x in DEFAULT_OCTAVE_DEV_FIELD_MAPPINGS],
            "oracle": [dict(x) for x in DEFAULT_ORACLE_PROD_FIELD_MAPPINGS],
            "octave": [dict(x) for x in DEFAULT_OCTAVE_PROD_FIELD_MAPPINGS]
        }
    save_field_mappings(current)
    add_log("INFO", "CONFIG", f"Reset schema parameter mappings for {target or 'all environments'}.")
    return {"success": True, "field_mappings": current}


@app.get("/api/pi/browse")
def browse_af(path: str = ""):
    """Browse AF hierarchy (servers, databases, elements, attributes)."""
    settings = load_settings()
    client = PIWebApiClient(settings.get("pi_web_api", {}))
    items = client.browse_af_hierarchy(path)
    return {"path": path, "items": items}


@app.post("/api/mappings/test-endpoint")
def test_mapping_endpoint(data: Dict[str, Any]):
    """Test connectivity to a specific destination endpoint URL (Oracle, Oracle Dev, Octave, or Octave Dev)."""
    endpoint_url = (data.get("endpoint_url") or "").strip()
    if not endpoint_url:
        raise HTTPException(status_code=400, detail="Missing endpoint_url parameter.")

    target_type = (data.get("target_type") or "").strip().lower()
    if not target_type:
        if "hxgnsmartcloud" in endpoint_url.lower() or "tag=purchaseorder" in endpoint_url.lower():
            target_type = "j5"
        elif "dev" in endpoint_url.lower():
            target_type = "oracledev"
        else:
            target_type = "oracle"

    stored = load_settings()
    if target_type in ("j5", "octave", "j5_taglist", "j5taglist", "octave_taglist", "octave_pitaglist", "pitaglist"):
        j5_config = dict(stored.get("j5_endpoint", {}))
        if data.get("username"):
            j5_config["username"] = data.get("username")
        if data.get("password"):
            j5_config["password"] = data.get("password")
        client = J5Client(j5_config)
        result = client.test_connection(test_url=endpoint_url)
        return result
    elif target_type in ("j5dev", "j5_dev", "octavedev", "octave_dev", "j5dev_taglist", "j5_dev_taglist", "octavedev_taglist", "octave_dev_taglist", "octavedev_pitaglist", "dev_pitaglist"):
        j5dev_config = dict(stored.get("j5dev_endpoint", {}))
        if data.get("username"):
            j5dev_config["username"] = data.get("username")
        if data.get("password"):
            j5dev_config["password"] = data.get("password")
        client = J5Client(j5dev_config)
        result = client.test_connection(test_url=endpoint_url)
        return result
    elif target_type in ("oracledev", "oracle_dev") or target_type.startswith("oracledev_"):
        config = dict(stored.get("oracledev", {}))
        if not config.get("client_id") or config.get("auth_type") in ("none", "no_auth", "open"):
            config["auth_type"] = "none"
            config["enabled"] = True
        client = OracleERPCloudClient(config)
        result = client.test_connection(test_url=endpoint_url)
        return result
    else:
        config = dict(stored.get("oracle_erp", {}))
        if not config.get("client_id") or config.get("auth_type") in ("none", "no_auth", "open"):
            config["auth_type"] = "none"
            config["enabled"] = True
        client = OracleERPCloudClient(config)
        result = client.test_connection(test_url=endpoint_url)
        return result


@app.get("/api/mappings/preview")
def preview_erp_payload():
    """Generate a preview of destination payloads (Oracle, Oracle Dev, Octave, and Octave Dev) based on currently configured mappings."""
    mappings = load_mappings()
    enabled = [m for m in mappings if m.get("enabled", True)]
    settings = load_settings()
    erp_cfg = settings.get("oracle_erp", {})
    oracledev_cfg = settings.get("oracledev", {})
    j5_cfg = settings.get("j5_endpoint", {})
    j5dev_cfg = settings.get("j5dev_endpoint", {})
    now_iso = datetime.now(timezone.utc).isoformat()
    base_url = (erp_cfg.get("base_url") or "").rstrip("/")
    dev_base_url = (oracledev_cfg.get("base_url") or "").rstrip("/")

    previews = []
    for m in enabled:
        attr_name = m.get("attribute_name", "Tag")
        scale = float(m.get("scale_factor", 1.0))
        dec = int(m.get("round_decimals", 2))
        sample_val = round(12.3 * scale, dec)
        raw_target = str(m.get("target_endpoint_url") or "").strip().strip('"').strip("'")

        target_types = m.get("target_types")
        if not target_types:
            if m.get("target_type"):
                target_types = [m.get("target_type")]
            else:
                if "hxgnsmartcloud" in raw_target.lower() or "tag=purchaseorder" in raw_target.lower():
                    target_types = ["j5"]
                elif "dev" in raw_target.lower():
                    target_types = ["oracledev"]
                else:
                    target_types = ["oracle"]

        tag_val = m.get("tag") if m.get("tag") is not None else (m.get("meter_tag") or "")
        desc_val = m.get("description") if m.get("description") is not None else (m.get("name") or "")
        limit_val = m.get("limit") if m.get("limit") is not None else ""
        results_val = m.get("results") if m.get("results") is not None else ""
        uom_val = m.get("uom") if m.get("uom") is not None else (m.get("unit") or "")

        sample_attr = {
            "name": attr_name,
            "value": sample_val,
            "timestamp": now_iso,
            "quality": "Good",
            "tag": tag_val,
            "description": desc_val,
            "limit": limit_val,
            "results": results_val,
            "uom": uom_val,
            "AnalysisTime": now_iso,
            "extra_fields": {
                "AnalysisTime": now_iso
            }
        }

        ords_payload = build_destination_payload("oracle", sample_attr, mapping_rule=m, received_at=now_iso)

        for t_type in target_types:
            t_lower = str(t_type).strip().lower()
            if t_lower in ("j5_taglist", "j5taglist", "octave_taglist", "octave_pitaglist", "pitaglist"):
                target_url = j5_cfg.get("taglist_url") or m.get("target_endpoint_url_j5_taglist") or j5_cfg.get("url") or DEFAULT_J5_URL
                tl_payload = J5Client.build_taglist_payload(
                    tags=[{"TagName": tag_val or attr_name, "Value": sample_val, "UOM": uom_val}],
                    event_time=now_iso,
                    area="800 - Renewable Fuel Production (RFP)",
                    role="APTL",
                    category="PITagList"
                )
                tenant_id = j5_cfg.get("tenant_id") or "JZNOT1742577235_TST"
                previews.append({
                    "target_type": "Octave Prod (APTL)",
                    "target_endpoint": target_url,
                    "http_method": "POST",
                    "auth_type": "HTTP Basic Auth",
                    "headers": {
                        "Content-Type": "text/plain",
                        "Accept": "application/json, text/plain, */*",
                        "Authorization": f"Basic [{j5_cfg.get('username') or 'HIRUJR_JZNOT1742577235_TST'}:***]",
                        "X-Tenant-Id": tenant_id
                    },
                    "body": tl_payload
                })
            elif t_lower in ("j5dev_taglist", "j5_dev_taglist", "octavedev_taglist", "octave_dev_taglist", "octavedev_pitaglist", "dev_pitaglist"):
                target_url = j5dev_cfg.get("taglist_url") or m.get("target_endpoint_url_j5dev_taglist") or j5dev_cfg.get("url") or DEFAULT_J5_URL
                tl_payload = J5Client.build_taglist_payload(
                    tags=[{"TagName": tag_val or attr_name, "Value": sample_val, "UOM": uom_val}],
                    event_time=now_iso,
                    area="800 - Renewable Fuel Production (RFP)",
                    role="APTL",
                    category="PITagList"
                )
                tenant_id = j5dev_cfg.get("tenant_id") or "JZNOT1742577235_TST"
                previews.append({
                    "target_type": "Octave Dev (APTL)",
                    "target_endpoint": target_url,
                    "http_method": "POST",
                    "auth_type": "HTTP Basic Auth",
                    "headers": {
                        "Content-Type": "text/plain",
                        "Accept": "application/json, text/plain, */*",
                        "Authorization": f"Basic [{j5dev_cfg.get('username') or 'HIRUJR_JZNOT1742577235_TST'}:***]",
                        "X-Tenant-Id": tenant_id
                    },
                    "body": tl_payload
                })
            elif t_lower in ("j5", "octave"):
                target_url = j5_cfg.get("url") or m.get("target_endpoint_url_j5") or (raw_target if "hxgnsmartcloud" in raw_target.lower() else None) or DEFAULT_J5_URL
                j5_payload = J5Client.build_j5_payload(sample_attr, mapping=m, target_type="j5")
                tenant_id = j5_cfg.get("tenant_id") or "JZNOT1742577235_TST"
                previews.append({
                    "target_type": "Octave",
                    "target_endpoint": target_url,
                    "http_method": "POST",
                    "auth_type": "HTTP Basic Auth",
                    "headers": {
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "Authorization": f"Basic [{j5_cfg.get('username') or 'HIRUJR_JZNOT1742577235_TST'}:***]",
                        "X-Tenant-Id": tenant_id
                    },
                    "body": j5_payload
                })
            elif t_lower in ("j5dev", "j5_dev", "octavedev", "octave_dev"):
                target_url = j5dev_cfg.get("url") or m.get("target_endpoint_url_j5dev") or DEFAULT_J5_URL
                j5dev_payload = J5Client.build_j5_payload(sample_attr, mapping=m, target_type="j5dev")
                tenant_id = j5dev_cfg.get("tenant_id") or "JZNOT1742577235_TST"
                previews.append({
                    "target_type": "Octave Dev",
                    "target_endpoint": target_url,
                    "http_method": "POST",
                    "auth_type": "HTTP Basic Auth",
                    "headers": {
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "Authorization": f"Basic [{j5dev_cfg.get('username') or 'HIRUJR_JZNOT1742577235_TST'}:***]",
                        "X-Tenant-Id": tenant_id
                    },
                    "body": j5dev_payload
                })
            elif t_lower in ("oracledev_production", "oracle_dev_production", "dev_production", "dev_daily_production"):
                res_path = oracledev_cfg.get("daily_production_resource_endpoint") or "/production_daily_output/"
                target_url = (build_oracle_endpoint_url(dev_base_url, res_path) if dev_base_url else None) or m.get("target_endpoint_url_dev_production") or res_path
                target_url = sanitize_endpoint_url(target_url)
                dev_payload = build_destination_payload("oracledev_production", sample_attr, mapping_rule=m, received_at=now_iso)
                previews.append({
                    "target_type": "Oracle Dev (Daily Production)",
                    "target_endpoint": target_url,
                    "http_method": oracledev_cfg.get("http_method", "POST"),
                    "auth_type": f"Oracle Dev ({oracledev_cfg.get('auth_type', 'none')})",
                    "headers": {
                        "Content-Type": "application/json",
                        "Accept": "application/json"
                    },
                    "body": dev_payload
                })
            elif t_lower in ("oracledev_utility", "oracle_dev_utility", "dev_utility"):
                res_path = oracledev_cfg.get("utility_resource_endpoint") or "/production_utilities_consumption/"
                target_url = (build_oracle_endpoint_url(dev_base_url, res_path) if dev_base_url else None) or m.get("target_endpoint_url_dev_utility") or res_path
                target_url = sanitize_endpoint_url(target_url)
                dev_payload = build_destination_payload("oracledev_utility", sample_attr, mapping_rule=m, received_at=now_iso)
                previews.append({
                    "target_type": "Oracle Dev (Utility)",
                    "target_endpoint": target_url,
                    "http_method": oracledev_cfg.get("http_method", "POST"),
                    "auth_type": f"Oracle Dev ({oracledev_cfg.get('auth_type', 'none')})",
                    "headers": {
                        "Content-Type": "application/json",
                        "Accept": "application/json"
                    },
                    "body": dev_payload
                })
            elif t_lower in ("oracledev", "oracle_dev", "oracledev_effluent", "oracle_dev_effluent"):
                target_url = m.get("target_endpoint_url_dev") or m.get("target_endpoint_url_oracledev") or (raw_target if "dev" in raw_target.lower() else None)
                if not target_url:
                    res_path = m.get("resource_endpoint") or oracledev_cfg.get("resource_endpoint") or "/Final_Discharge_Effluent/"
                    target_url = build_oracle_endpoint_url(dev_base_url, res_path) if dev_base_url else res_path
                target_url = sanitize_endpoint_url(target_url)
                dev_payload = build_destination_payload("oracledev", sample_attr, mapping_rule=m, received_at=now_iso)
                previews.append({
                    "target_type": "Oracle Dev",
                    "target_endpoint": target_url,
                    "http_method": oracledev_cfg.get("http_method", "POST"),
                    "auth_type": f"Oracle Dev ({oracledev_cfg.get('auth_type', 'none')})",
                    "headers": {
                        "Content-Type": "application/json",
                        "Accept": "application/json"
                    },
                    "body": dev_payload
                })
            elif t_lower in ("oracle_production", "oracleproduction", "oracle_daily_production", "daily_production", "production_daily_output"):
                res_path = erp_cfg.get("daily_production_resource_endpoint") or "/production_daily_output/"
                target_url = (build_oracle_endpoint_url(base_url, res_path) if base_url else None) or m.get("target_endpoint_url_oracle_production") or res_path
                target_url = sanitize_endpoint_url(target_url)
                prod_payload = build_destination_payload("oracle_production", sample_attr, mapping_rule=m, received_at=now_iso)
                previews.append({
                    "target_type": "Oracle Prod (Daily Production)",
                    "target_endpoint": target_url,
                    "http_method": erp_cfg.get("http_method", "POST"),
                    "auth_type": f"Oracle Prod ({erp_cfg.get('auth_type', 'none')})",
                    "headers": {
                        "Content-Type": "application/json",
                        "Accept": "application/json"
                    },
                    "body": prod_payload
                })
            elif t_lower in ("oracle_utility", "oracleutility", "utility", "oracle_prod_utility"):
                res_path = erp_cfg.get("utility_resource_endpoint") or "/production_utilities_consumption/"
                target_url = (build_oracle_endpoint_url(base_url, res_path) if base_url else None) or m.get("target_endpoint_url_oracle_utility") or res_path
                target_url = sanitize_endpoint_url(target_url)
                prod_payload = build_destination_payload("oracle_utility", sample_attr, mapping_rule=m, received_at=now_iso)
                previews.append({
                    "target_type": "Oracle Prod (Utility)",
                    "target_endpoint": target_url,
                    "http_method": erp_cfg.get("http_method", "POST"),
                    "auth_type": f"Oracle Prod ({erp_cfg.get('auth_type', 'none')})",
                    "headers": {
                        "Content-Type": "application/json",
                        "Accept": "application/json"
                    },
                    "body": prod_payload
                })
            elif t_lower.startswith("oracledev_"):
                ckey = t_lower[len("oracledev_"):]
                custom_eps = get_oracle_custom_endpoints(settings)
                ce_match = next((ce for ce in custom_eps if ce["key"] == ckey), None)
                res_path = ce_match["dev_path"] if ce_match else f"/{ckey}/"
                lbl = ce_match["label"] if ce_match else ckey
                target_url = (build_oracle_endpoint_url(dev_base_url, res_path) if dev_base_url else None) or m.get(f"target_endpoint_url_dev_{ckey}") or res_path
                target_url = sanitize_endpoint_url(target_url)
                dev_payload = build_destination_payload(t_lower, sample_attr, mapping_rule=m, received_at=now_iso)
                previews.append({
                    "target_type": f"Oracle Dev ({lbl})",
                    "target_endpoint": target_url,
                    "http_method": oracledev_cfg.get("http_method", "POST"),
                    "auth_type": f"Oracle Dev ({oracledev_cfg.get('auth_type', 'none')})",
                    "headers": {
                        "Content-Type": "application/json",
                        "Accept": "application/json"
                    },
                    "body": dev_payload
                })
            elif t_lower.startswith("oracle_"):
                ckey = t_lower[len("oracle_"):]
                custom_eps = get_oracle_custom_endpoints(settings)
                ce_match = next((ce for ce in custom_eps if ce["key"] == ckey), None)
                res_path = ce_match["prod_path"] if ce_match else f"/{ckey}/"
                lbl = ce_match["label"] if ce_match else ckey
                target_url = (build_oracle_endpoint_url(base_url, res_path) if base_url else None) or m.get(f"target_endpoint_url_oracle_{ckey}") or res_path
                target_url = sanitize_endpoint_url(target_url)
                prod_payload = build_destination_payload(t_lower, sample_attr, mapping_rule=m, received_at=now_iso)
                previews.append({
                    "target_type": f"Oracle Prod ({lbl})",
                    "target_endpoint": target_url,
                    "http_method": erp_cfg.get("http_method", "POST"),
                    "auth_type": f"Oracle Prod ({erp_cfg.get('auth_type', 'none')})",
                    "headers": {
                        "Content-Type": "application/json",
                        "Accept": "application/json"
                    },
                    "body": prod_payload
                })
            else:
                target_url = m.get("target_endpoint_url") or m.get("target_endpoint_url_oracle") or (raw_target if "hxgnsmartcloud" not in raw_target.lower() and "dev" not in raw_target.lower() else None)
                if not target_url:
                    res_path = m.get("resource_endpoint") or erp_cfg.get("resource_endpoint") or "/Final_Discharge_Effluent/"
                    target_url = build_oracle_endpoint_url(base_url, res_path) if base_url else res_path
                target_url = sanitize_endpoint_url(target_url)
                prod_payload = build_destination_payload("oracle", sample_attr, mapping_rule=m, received_at=now_iso)
                previews.append({
                    "target_type": "Oracle Prod",
                    "target_endpoint": target_url,
                    "http_method": erp_cfg.get("http_method", "POST"),
                    "auth_type": f"Oracle Prod ({erp_cfg.get('auth_type', 'none')})",
                    "headers": {
                        "Content-Type": "application/json",
                        "Accept": "application/json"
                    },
                    "body": prod_payload
                })

    return {
        "mode": "Destination Endpoints (Multicast Dispatch: Oracle, Oracle Dev, Octave, Octave Dev)",
        "mapped_items_count": len(previews),
        "dispatches": previews
    }

    # Monolithic Batch Mode (OAuth 2.0 Oracle Fusion ERP Cloud)
    recent_batches = get_pull_history(limit=1)
    cached_values = {}
    if recent_batches and recent_batches[0].get("items"):
        for it in recent_batches[0]["items"]:
            if it.get("attribute_name"):
                cached_values[it["attribute_name"]] = it

    sample_items = []
    for m in enabled:
        attr_name = m.get("attribute_name", "Tag")
        if attr_name in cached_values:
            sample_items.append(cached_values[attr_name])
        else:
            sample_items.append({
                "attribute_name": attr_name,
                "full_path": m.get("full_path", ""),
                "value": 100.0 * float(m.get("scale_factor", 1.0)),
                "uom": m.get("uom", ""),
                "timestamp": now_iso,
                "quality": "Good",
                "status": "Sample"
            })

    payload = pipeline_engine._build_erp_payload(sample_items, enabled)
    return payload


# -------------------------------------------------------------
# History & Logs API
# -------------------------------------------------------------
@app.get("/api/history/pulls")
def get_all_pull_history(limit: int = 20):
    return get_pull_history(limit)


@app.get("/api/history/publishes")
def get_all_publish_history(limit: int = 20):
    return get_publish_history(limit)


@app.get("/api/logs")
def get_pipeline_logs(limit: int = 50, category: str = "ALL"):
    return get_logs(limit, category)


# -------------------------------------------------------------
# Oracle ERP Cloud Mock Simulator Management API
# -------------------------------------------------------------
@app.get("/api/mock-erp/status")
def get_mock_erp_status():
    """Check running status, port, and stats of the Oracle ERP Mock Simulator."""
    return mock_erp_manager.get_status()


@app.post("/api/mock-erp/start")
def start_mock_erp():
    """Spawn the Oracle ERP Mock Simulator on port 8080."""
    mock_erp_manager.start()
    add_log("INFO", "SYSTEM", f"Started Oracle ERP Cloud Mock Simulator sub-app on port {mock_erp_manager.port}")
    return mock_erp_manager.get_status()


@app.post("/api/mock-erp/stop")
def stop_mock_erp():
    """Stop the Oracle ERP Mock Simulator sub-app."""
    mock_erp_manager.stop()
    add_log("INFO", "SYSTEM", "Stopped Oracle ERP Cloud Mock Simulator")
    return mock_erp_manager.get_status()


@app.post("/api/mock-erp/apply-to-settings")
def apply_mock_erp_to_settings():
    """Auto-fill and save pipeline settings to connect to the local mock ERP simulator."""
    settings = load_settings()
    mock_status = mock_erp_manager.get_status()
    settings["oracle_erp"] = {
        "enabled": True,
        "auth_type": "oauth2",
        "base_url": mock_status["base_url"],
        "token_url": mock_status["token_url"],
        "client_id": mock_status["client_id"],
        "client_secret": mock_status["client_secret"],
        "scope": "urn:opc:resource:consumer::all",
        "username": "",
        "password": "",
        "bearer_token": "",
        "resource_endpoint": mock_status["resource_endpoint"],
        "http_method": "POST",
        "dry_run": False,
        "custom_headers": {
            "Content-Type": "application/vnd.oracle.adf.resourceitem+json",
            "REST-Framework-Version": "4"
        },
        "timeout_seconds": 15
    }
    save_settings(settings)
    add_log("INFO", "SYSTEM", "Applied Oracle ERP Cloud Mock Simulator credentials to settings.json")
    return {"success": True, "settings": settings, "mock_status": mock_status}


@app.get("/api/mock-erp/transactions")
def get_mock_erp_transactions(limit: int = 20):
    """Retrieve telemetry payloads received by the mock ERP server."""
    from app.mock_erp_server import _received_transactions
    return {"total": len(_received_transactions), "items": _received_transactions[:limit]}



# -------------------------------------------------------------
# Bulk Historical Data Upload API (.xlsx / .csv)
# -------------------------------------------------------------
@app.post("/api/bulk-upload/parse")
async def bulk_upload_parse(request: Request, filename: Optional[str] = None):
    """
    Parse uploaded Excel (.xlsx) or CSV telemetry file and return sheets, columns, and sample preview.
    Zero-dependency implementation: Does NOT require python-multipart to boot or parse uploads.
    """
    try:
        content_type = request.headers.get("content-type", "")
        file_bytes = b""
        actual_filename = filename or ""

        # Option A: Try standard form parsing if python-multipart happens to be installed
        try:
            form = await request.form()
            for key, val in form.items():
                if hasattr(val, "read") and hasattr(val, "filename"):
                    file_bytes = await val.read()
                    actual_filename = val.filename or actual_filename
                    break
        except Exception:
            # Fallback to Option B: Zero-dependency stdlib parser
            pass

        # Option B: Zero-dependency stdlib parsing for raw binary stream or multipart
        if not file_bytes:
            raw_body = await request.body()
            if not raw_body:
                raise HTTPException(status_code=400, detail="Uploaded file payload is empty.")
            file_bytes, detected_fn = parse_upload_request_body(raw_body, content_type, actual_filename)
            if detected_fn:
                actual_filename = detected_fn

        if not file_bytes:
            raise HTTPException(status_code=400, detail="No file content detected in upload request.")

        final_filename = actual_filename or "uploaded_telemetry.xlsx"
        parsed = parse_telemetry_file(file_bytes, filename=final_filename)
        return {
            "success": True,
            "filename": final_filename,
            "file_size": len(file_bytes),
            **parsed
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to parse file: {str(exc)}")


@app.post("/api/bulk-upload/load-sample")
def bulk_upload_load_sample():
    """Load and parse the bundled sample file 'Cloud Utility updated.xlsx'."""
    candidates = [
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "Cloud Utility updated.xlsx"),
        os.path.join(os.path.dirname(__file__), "..", "Cloud Utility updated.xlsx"),
        "Cloud Utility updated.xlsx"
    ]
    sample_path = None
    for c in candidates:
        if os.path.exists(c):
            sample_path = c
            break
    if not sample_path:
        raise HTTPException(status_code=404, detail="Sample file 'Cloud Utility updated.xlsx' not found on server.")
    with open(sample_path, "rb") as f:
        content = f.read()
    parsed = parse_telemetry_file(content, filename="Cloud Utility updated.xlsx")
    return {
        "success": True,
        "filename": "Cloud Utility updated.xlsx",
        "file_size": len(content),
        **parsed
    }


@app.get("/api/bulk-upload/sample-file")
def bulk_upload_download_sample():
    """Download the sample Excel template file."""
    candidates = [
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "Cloud Utility updated.xlsx"),
        os.path.join(os.path.dirname(__file__), "..", "Cloud Utility updated.xlsx"),
        "Cloud Utility updated.xlsx"
    ]
    sample_path = None
    for c in candidates:
        if os.path.exists(c):
            sample_path = c
            break
    if not sample_path:
        raise HTTPException(status_code=404, detail="Sample file 'Cloud Utility updated.xlsx' not found.")
    return FileResponse(
        sample_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="Cloud Utility updated.xlsx"
    )


@app.post("/api/bulk-upload/preview-payload")
def bulk_upload_preview_payload(data: Dict[str, Any]):
    """Generate sample destination payload preview for a given row and mapping."""
    target_type = (data.get("target_type") or "oracle_utility").strip().lower()
    row = data.get("row") or {}
    column_mapping = data.get("column_mapping") or {}
    settings = load_settings()
    skip_str = str(settings.get("pipeline", {}).get("skip_parameters", "j5, j5dev, oracle, oracledev") or "")
    skip_params = {p.strip().lower() for p in skip_str.replace(";", ",").split(",") if p.strip()}
    
    std_row = extract_standard_telemetry_row(row, column_mapping)
    row_ts = std_row.get("timestamp") or datetime.now(timezone.utc).isoformat()
    
    if target_type in ("j5_taglist", "j5dev_taglist", "octave_taglist", "octavedev_taglist"):
        payload = J5Client.build_taglist_payload(
            tags=[{
                "TagName": std_row.get("tag") or std_row.get("name") or "TAG",
                "Value": std_row.get("value"),
                "UOM": std_row.get("uom") or ""
            }],
            event_time=row_ts,
            area=str((std_row.get("extra_fields") or {}).get("Area") or (std_row.get("extra_fields") or {}).get("Unit") or ""),
            role=str((std_row.get("extra_fields") or {}).get("Role") or ""),
            category="PITagList"
        )
    elif target_type in ("j5", "octave"):
        payload = J5Client.build_j5_payload(std_row, mapping=None, skip_params=skip_params, received_at=row_ts)
    elif target_type in ("j5dev", "octavedev", "j5_dev"):
        payload = J5Client.build_j5_payload(std_row, mapping=None, skip_params=skip_params, received_at=row_ts)
    else:
        payload = build_destination_payload(
            target_type=target_type,
            source_attr=std_row,
            mapping_rule=None,
            received_at=row_ts,
            skip_params=skip_params
        )
    return {
        "success": True,
        "target_type": target_type,
        "standard_row": std_row,
        "destination_payload": payload
    }


@app.post("/api/bulk-upload/dispatch-chunk")
def bulk_upload_dispatch_chunk(data: Dict[str, Any]):
    """Dispatch a chunk/batch of parsed rows to the designated target destination."""
    target_type = (data.get("target_type") or "oracle_utility").strip().lower()
    override_url = (data.get("override_url") or data.get("target_url") or "").strip()
    dry_run = bool(data.get("dry_run", False))
    stage_history = bool(data.get("stage_history", True))
    column_mapping = data.get("column_mapping") or {}
    rows = data.get("rows") or []

    if not rows:
        return {"total": 0, "succeeded": 0, "failed": 0, "results": []}

    settings = load_settings()
    erp_cfg = settings.get("oracle_erp", {})
    oracledev_cfg = settings.get("oracledev", {})
    j5_cfg = settings.get("j5_endpoint", {})
    j5dev_cfg = settings.get("j5dev_endpoint", {})

    skip_str = str(settings.get("pipeline", {}).get("skip_parameters", "j5, j5dev, oracle, oracledev") or "")
    skip_params = {p.strip().lower() for p in skip_str.replace(";", ",").split(",") if p.strip()}

    target_endpoint_url = ""
    if target_type in ("j5_taglist", "octave_taglist"):
        client = J5Client(j5_cfg)
        target_endpoint_url = sanitize_endpoint_url(override_url or j5_cfg.get("taglist_url") or j5_cfg.get("url") or DEFAULT_J5_URL)
    elif target_type in ("j5dev_taglist", "octavedev_taglist"):
        client = J5Client(j5dev_cfg)
        target_endpoint_url = sanitize_endpoint_url(override_url or j5dev_cfg.get("taglist_url") or j5dev_cfg.get("url") or DEFAULT_J5_URL)
    elif target_type in ("j5", "octave"):
        client = J5Client(j5_cfg)
        target_endpoint_url = sanitize_endpoint_url(override_url or j5_cfg.get("url") or DEFAULT_J5_URL)
    elif target_type in ("j5dev", "octavedev", "j5_dev"):
        client = J5Client(j5dev_cfg)
        target_endpoint_url = sanitize_endpoint_url(override_url or j5dev_cfg.get("url") or DEFAULT_J5_URL)
    elif target_type in ("oracledev_production", "oracle_dev_production", "dev_production", "dev_daily_production"):
        client = OracleERPCloudClient(oracledev_cfg)
        def_url = build_oracle_endpoint_url(oracledev_cfg.get("base_url"), oracledev_cfg.get("daily_production_resource_endpoint") or "/production_daily_output/")
        target_endpoint_url = sanitize_endpoint_url(override_url or def_url or oracledev_cfg.get("base_url"))
    elif target_type in ("oracledev_utility", "oracle_dev_utility", "dev_utility"):
        client = OracleERPCloudClient(oracledev_cfg)
        def_url = build_oracle_endpoint_url(oracledev_cfg.get("base_url"), oracledev_cfg.get("utility_resource_endpoint") or "/production_utilities_consumption/")
        target_endpoint_url = sanitize_endpoint_url(override_url or def_url or oracledev_cfg.get("base_url"))
    elif target_type in ("oracledev", "oracle_dev", "oracledev_effluent"):
        client = OracleERPCloudClient(oracledev_cfg)
        def_url = build_oracle_endpoint_url(oracledev_cfg.get("base_url"), oracledev_cfg.get("resource_endpoint") or "/Final_Discharge_Effluent/")
        target_endpoint_url = sanitize_endpoint_url(override_url or def_url or oracledev_cfg.get("base_url"))
    elif target_type in ("oracle_production", "oracleproduction", "oracle_daily_production", "daily_production", "production_daily_output"):
        client = OracleERPCloudClient(erp_cfg)
        def_url = build_oracle_endpoint_url(erp_cfg.get("base_url"), erp_cfg.get("daily_production_resource_endpoint") or "/production_daily_output/")
        target_endpoint_url = sanitize_endpoint_url(override_url or def_url or erp_cfg.get("base_url"))
    elif target_type in ("oracle_utility", "oracleutility", "utility", "oracle_prod_utility"):
        client = OracleERPCloudClient(erp_cfg)
        def_url = build_oracle_endpoint_url(erp_cfg.get("base_url"), erp_cfg.get("utility_resource_endpoint") or "/production_utilities_consumption/")
        target_endpoint_url = sanitize_endpoint_url(override_url or def_url or erp_cfg.get("base_url"))
    elif target_type.startswith("oracledev_"):
        ckey = target_type[len("oracledev_"):]
        custom_eps = get_oracle_custom_endpoints(settings)
        ce_match = next((ce for ce in custom_eps if ce["key"] == ckey), None)
        res_path = ce_match["dev_path"] if ce_match else f"/{ckey}/"
        client = OracleERPCloudClient(oracledev_cfg)
        def_url = build_oracle_endpoint_url(oracledev_cfg.get("base_url"), res_path)
        target_endpoint_url = sanitize_endpoint_url(override_url or def_url or oracledev_cfg.get("base_url"))
    elif target_type.startswith("oracle_"):
        ckey = target_type[len("oracle_"):]
        custom_eps = get_oracle_custom_endpoints(settings)
        ce_match = next((ce for ce in custom_eps if ce["key"] == ckey), None)
        res_path = ce_match["prod_path"] if ce_match else f"/{ckey}/"
        client = OracleERPCloudClient(erp_cfg)
        def_url = build_oracle_endpoint_url(erp_cfg.get("base_url"), res_path)
        target_endpoint_url = sanitize_endpoint_url(override_url or def_url or erp_cfg.get("base_url"))
    else:
        client = OracleERPCloudClient(erp_cfg)
        def_url = build_oracle_endpoint_url(erp_cfg.get("base_url"), erp_cfg.get("resource_endpoint") or "/Final_Discharge_Effluent/")
        target_endpoint_url = sanitize_endpoint_url(override_url or def_url or erp_cfg.get("base_url"))

    succeeded = 0
    failed = 0
    results = []
    bulk_deliveries_to_stage = []

    t_low = target_type.lower()
    if t_low.startswith("oracledev_") and t_low not in ("oracledev_effluent", "oracle_dev_effluent"):
        target_badge = t_low.upper()
    elif t_low.startswith("oracle_") and t_low not in ("oracle_erp", "oracle_effluent", "oracle_dev", "oracle_dev_effluent"):
        target_badge = t_low.upper()
    else:
        target_badge = "ORACLE_PRODUCTION" if ("production" in t_low or "daily" in t_low) and "dev" not in t_low else (
            "ORACLEDEV_PRODUCTION" if ("production" in t_low or "daily" in t_low) and "dev" in t_low else (
                "ORACLE_UTILITY" if "utility" in t_low and "dev" not in t_low else (
                    "ORACLEDEV_UTILITY" if "utility" in t_low and "dev" in t_low else (
                        "ORACLEDEV" if "dev" in t_low and "oracle" in t_low else (
                    "ORACLE" if "oracle" in t_low else (
                        "J5DEV_TAGLIST" if ("taglist" in t_low and "dev" in t_low) else (
                            "J5_TAGLIST" if "taglist" in t_low else (
                                "J5DEV" if "dev" in t_low else "J5"
                            )
                        )
                            )
                        )
                    )
                )
            )
        )

    for row in rows:
        try:
            std_row = extract_standard_telemetry_row(row, column_mapping)
            row_ts = std_row.get("timestamp") or datetime.now(timezone.utc).isoformat()

            if target_type in ("j5_taglist", "j5dev_taglist", "octave_taglist", "octavedev_taglist"):
                payload = J5Client.build_taglist_payload(
                    tags=[{
                        "TagName": std_row.get("tag") or std_row.get("name") or "TAG",
                        "Value": std_row.get("value"),
                        "UOM": std_row.get("uom") or ""
                    }],
                    event_time=row_ts,
                    area=str((std_row.get("extra_fields") or {}).get("Area") or (std_row.get("extra_fields") or {}).get("Unit") or ""),
                    role=str((std_row.get("extra_fields") or {}).get("Role") or ""),
                    category="PITagList"
                )
            elif target_type in ("j5", "octave", "j5dev", "octavedev", "j5_dev"):
                payload = J5Client.build_j5_payload(std_row, mapping=None, skip_params=skip_params, received_at=row_ts)
            else:
                payload = build_destination_payload(
                    target_type=target_type,
                    source_attr=std_row,
                    mapping_rule=None,
                    received_at=row_ts,
                    skip_params=skip_params
                )

            if dry_run:
                pub_res = {
                    "status": "SUCCESS",
                    "http_code": 200,
                    "message": "[DRY RUN] Telemetry validated successfully",
                    "response_body": {"simulated": True, "payload": payload},
                    "target_endpoint": target_endpoint_url
                }
            else:
                pub_res = client.publish_data(payload, target_endpoint=target_endpoint_url)

            is_success = (pub_res.get("status") == "SUCCESS")
            if is_success:
                succeeded += 1
            else:
                failed += 1

            if stage_history:
                pub_record = {
                    "publish_id": str(uuid.uuid4())[:8],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "status": pub_res.get("status", "FAILED"),
                    "message": f"Bulk Upload: {std_row.get('tag') or std_row.get('description') or std_row.get('name')} -> {pub_res.get('status')}",
                    "record_count": 1,
                    "target_endpoint": pub_res.get("target_endpoint") or target_endpoint_url,
                    "http_code": pub_res.get("http_code"),
                    "payload_sample": payload,
                    "response_body": pub_res.get("response_body"),
                    "error_detail": pub_res.get("error_detail")
                }
                record_publish_event(pub_record)

                deliv_id = f"bulk-{str(uuid.uuid4())[:8]}"
                bulk_deliveries_to_stage.append({
                    "delivery_id": deliv_id,
                    "received_at": datetime.now(timezone.utc).isoformat(),
                    "client_ip": "Bulk Upload",
                    "notification_name": f"Bulk: {std_row.get('description') or std_row.get('tag') or 'Telemetry'}",
                    "event_type": "Bulk Upload",
                    "target_path": f"\\\\BulkUpload\\\\" + str(target_type),
                    "attribute_count": 1,
                    "attributes_summary": [
                        {
                            "name": std_row.get("description") or std_row.get("tag") or "Bulk Telemetry",
                            "tag": std_row.get("tag") or "",
                            "description": std_row.get("description") or "",
                            "value": std_row.get("value"),
                            "uom": std_row.get("uom") or "",
                            "timestamp": row_ts,
                            "quality": std_row.get("quality") or "Good",
                            "target_endpoint_url": pub_res.get("target_endpoint") or target_endpoint_url
                        }
                    ],
                    "raw_payload": payload,
                    "oracle_status": "DISPATCHED" if is_success else "FAILED",
                    "oracle_dispatch": {
                        "status": "DISPATCHED" if is_success else "FAILED",
                        "http_code": pub_res.get("http_code"),
                        "target_endpoint": pub_res.get("target_endpoint") or target_endpoint_url,
                        "target_types": [target_badge],
                        "message": pub_res.get("message") or ("Dispatched successfully" if is_success else "Dispatch failed"),
                        "dispatched_at": datetime.now(timezone.utc).isoformat(),
                        "items_count": 1,
                        "erp_response": pub_res.get("response_body"),
                        "error": pub_res.get("error_detail"),
                        "dispatches": [
                            {
                                "target_type": target_type,
                                "attribute_name": std_row.get("tag") or std_row.get("description") or "Bulk Upload",
                                "target_endpoint": pub_res.get("target_endpoint") or target_endpoint_url,
                                "status": pub_res.get("status"),
                                "http_code": pub_res.get("http_code"),
                                "payload": payload,
                                "response": pub_res.get("response_body"),
                                "error": pub_res.get("error_detail"),
                                "message": pub_res.get("message")
                            }
                        ]
                    }
                })

            results.append({
                "tag": std_row.get("tag"),
                "description": std_row.get("description"),
                "timestamp": row_ts,
                "value": std_row.get("value"),
                "status": pub_res.get("status"),
                "http_code": pub_res.get("http_code"),
                "message": pub_res.get("message"),
                "error": pub_res.get("error_detail")
            })
        except Exception as item_exc:
            failed += 1
            results.append({
                "tag": row.get("Tag") or row.get("tag") or "UNKNOWN",
                "description": row.get("Description") or row.get("description") or "",
                "timestamp": None,
                "value": None,
                "status": "FAILED",
                "http_code": None,
                "message": f"Row processing error: {str(item_exc)}",
                "error": str(item_exc)
            })

    if bulk_deliveries_to_stage:
        try:
            record_received_deliveries_batch(bulk_deliveries_to_stage)
        except Exception:
            pass

    if not dry_run and rows:
        add_log(
            "INFO" if failed == 0 else "WARNING",
            "BULK_UPLOAD",
            f"Bulk upload batch: {succeeded}/{len(rows)} rows succeeded to {target_type} ({target_endpoint_url})"
        )

    return {
        "total": len(rows),
        "succeeded": succeeded,
        "failed": failed,
        "target_type": target_type,
        "target_endpoint": target_endpoint_url,
        "results": results
    }

# -------------------------------------------------------------
# System Version, Patching & Auto-Update API (No Git Required)
# -------------------------------------------------------------
from app.updater import check_for_updates, download_and_apply_update, apply_patch_from_zip
from fastapi import Request
import tempfile


@app.get("/api/system/version")
def get_system_version():
    """Returns current software version and GitHub repository information."""
    return {
        "app_name": APP_NAME,
        "version": __version__,
        "repo": GITHUB_REPO,
        "github_url": f"https://github.com/{GITHUB_REPO}"
    }


@app.get("/api/system/updates/check")
def check_software_updates(token: str = None):
    """Check GitHub Releases for new updates/patches."""
    return check_for_updates(github_token=token)


@app.post("/api/system/updates/apply")
def apply_latest_update(token: str = None):
    """Download and apply latest update from GitHub Releases."""
    res = download_and_apply_update(github_token=token)
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("error", "Failed to apply update"))
    return res


@app.post("/api/system/updates/upload-patch")
async def upload_offline_patch(request: Request):
    """Upload and apply an offline patch ZIP archive directly via HTTP."""
    body = await request.body()
    if len(body) < 100:
        raise HTTPException(status_code=400, detail="Invalid or empty patch payload.")

    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tf:
        tf.write(body)
        tmp_path = tf.name

    try:
        res = apply_patch_from_zip(tmp_path, backup=True)
        if not res.get("success"):
            raise HTTPException(status_code=400, detail=res.get("error", "Failed to apply patch"))
        return res
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


@app.post("/api/system/restart")
def restart_server():
    """Trigger clean, detached server restart."""
    from app.updater import restart_server_process
    restart_server_process()
    return {"success": True, "message": "Server restart initiated. Reconnecting in 3 seconds..."}



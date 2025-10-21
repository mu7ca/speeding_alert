# speeding_alert.py — 1 Hz, block-of-4 averaging alerts
# For each 4 consecutive 1 Hz samples with speed >= 120 km/h:
#   -> send custom NCM alert with avg speed (km/h), lat, lon, router
# Then reset and resume. Any sample < 120 clears the block.

from csclient import EventingCSClient
import time, json
from collections import deque

APP_NAME = "speeding_alert"
THRESH_KPH = 1.0
SAMPLE_PERIOD_S = 1.0       # 1 Hz
BLOCK_SIZE = 4              # 4 seconds @ 1 Hz
ALERT_RESET_UNDER_SAMPLES = 2  # require 2 valid <120 km/h samples after an alert to re-arm

cp = EventingCSClient(APP_NAME)

def _knots_to_kph(kn):
    try: return float(kn) * 1.852
    except: return None

def _dms_to_decimal(dms):
    try:
        deg = float(dms.get("degree", 0.0))
        minutes = float(dms.get("minute", 0.0))
        seconds = float(dms.get("second", 0.0))
        sign = -1.0 if deg < 0 else 1.0
        return sign * (abs(deg) + minutes/60.0 + seconds/3600.0)
    except:
        return None

def _get(path):
    try:
        data = cp.get(path) or {}
        return data if isinstance(data, dict) else {}
    except Exception as e:
        cp.log(f"get({path}) error: {e}")
        return {}

def get_router_name():
    """
    Retrieve router name directly from /config/system/system_id
    """
    d = _get("/config/system")
    v = d.get("system_id")
    if isinstance(v, str) and v.strip():
        return v.strip()
    return "unknown-router"

def read_gps():
    """
    Returns: {"kph": float|None, "lat": float|None, "lon": float|None, "valid": bool}
    Primary: /status/gps/fix -> ground_speed_knots, latitude/longitude (DMS), lock
    """
    fix = _get("/status/gps/fix")
    if fix:
        kph = _knots_to_kph(fix.get("ground_speed_knots")) if "ground_speed_knots" in fix else None
        lat = _dms_to_decimal(fix.get("latitude", {}))
        lon = _dms_to_decimal(fix.get("longitude", {}))
        valid = bool(fix.get("lock", False)) or (lat is not None and lon is not None)
        return {"kph": kph, "lat": lat, "lon": lon, "valid": valid}

    # Fallback (coord-only; not expected to satisfy threshold logic)
    lp = _get("/status/gps/lastpos")
    if lp and lp.get("latitude") is not None and lp.get("longitude") is not None:
        return {"kph": None, "lat": lp.get("latitude"), "lon": lp.get("longitude"), "valid": True}

    return {"kph": None, "lat": None, "lon": None, "valid": False}

def make_alert(router, avg_kph, lat, lon):
    payload = {
        "router": router,
        "speed_kph": round(float(avg_kph or 0.0), 1),
        "lat": round(float(lat or 0.0), 6),
        "lon": round(float(lon or 0.0), 6),
        "maps_url": f"https://www.google.com/maps?q={round(float(lat or 0.0),6)},{round(float(lon or 0.0),6)}",
        "coords": f"{round(float(lat or 0.0),6)},{round(float(lon or 0.0),6)}"
    }
    return json.dumps(payload, separators=(",", ":"))

def main():
    cp.log("Starting speeding_alert (1 Hz, 4-sample block averaging)")
    router = get_router_name()
    cp.log(f"Router: {router}")

    # hold last 4 speeds that are >= threshold; clear on any sub-threshold/invalid
    block_speeds = []
    last_lat = None
    last_lon = None

    # re-arm logic: after an alert, require N valid sub-threshold samples
    armed = True
    under_since_alert = 0

    next_t = time.time()
    while True:
        try:
            gps = read_gps()

            # Update last known coordinates (use most recent sample in the block for alert)
            if gps["lat"] is not None and gps["lon"] is not None:
                last_lat, last_lon = gps["lat"], gps["lon"]

            kph = gps["kph"]
            valid_sample = gps["valid"] and (kph is not None)

            # Handle re-arming window after an alert
            if not armed:
                if valid_sample and kph < THRESH_KPH:
                    under_since_alert += 1
                    if under_since_alert >= ALERT_RESET_UNDER_SAMPLES:
                        armed = True
                        under_since_alert = 0
                # Do not accumulate while disarmed
                block_speeds.clear()
            else:
                if valid_sample and kph >= THRESH_KPH:
                    block_speeds.append(float(kph))
                    if len(block_speeds) == BLOCK_SIZE:
                        avg_kph = sum(block_speeds) / BLOCK_SIZE
                        msg = make_alert(router, avg_kph, last_lat, last_lon)
                        try:
                            cp.alert(msg)
                            cp.log(f"Speeding ALERT (block avg over 4s): {msg}")
                        except Exception as e:
                            cp.log(f"ERROR sending alert: {e}")
                        # reset after successful block alert (non-overlapping windows)
                        block_speeds.clear()
                        armed = False
                        under_since_alert = 0
                else:
                    # any sub-threshold/invalid sample breaks the block
                    if block_speeds:
                        cp.log("Block cleared due to sub-threshold or invalid GPS sample.")
                    block_speeds.clear()

            # pace loop to 1 Hz with drift correction
            next_t += SAMPLE_PERIOD_S
            sleep_s = max(0.0, next_t - time.time())
            if sleep_s > 0:
                time.sleep(sleep_s)
            else:
                next_t = time.time()

        except Exception as e:
            cp.log(f"Loop error: {e}")
            time.sleep(SAMPLE_PERIOD_S)

if __name__ == "__main__":
    main()

# speeding_alert.py — 1 Hz, block-of-4 averaging alerts
# For each 4 consecutive 1 Hz samples with speed >= 120 km/h:
#   -> send custom NCM alert with avg speed (km/h), lat, lon, router
# Then reset and resume. Any sample < 120 clears the block.

from csclient import EventingCSClient
import time, json
from collections import deque
from datetime import datetime  # for timestamp in alert

APP_NAME = "speeding_alert"
THRESH_KPH = 120.0
SAMPLE_PERIOD_S = 1.0       # 1 Hz
BLOCK_SIZE = 4              # 4 seconds @ 1 Hz
ALERT_RESET_UNDER_SAMPLES = 2  # require 2 valid <120 km/h samples after an alert to re-arm
EXTENSIVE_LOGS = False         # <<-- toggle detailed diagnostics ON/OFF

cp = EventingCSClient(APP_NAME)

def dbg(msg: str):
    """Conditional debug logging (only when EXTENSIVE_LOGS is True)."""
    if EXTENSIVE_LOGS:
        cp.log(msg)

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
        # Minimal introspection to help debug presence/types
        try:
            gs = fix.get("ground_speed_knots", None)
            la = fix.get("latitude", None)
            lo = fix.get("longitude", None)
            lk = fix.get("lock", None)
            dbg(f"[GPS] fix keys -> ground_speed_knots={type(gs).__name__ if gs is not None else 'None'}, "
                f"lat={'dict' if isinstance(la, dict) else 'None' if la is None else type(la).__name__}, "
                f"lon={'dict' if isinstance(lo, dict) else 'None' if lo is None else type(lo).__name__}, "
                f"lock={lk}")
        except Exception:
            pass

        kph = _knots_to_kph(fix.get("ground_speed_knots")) if "ground_speed_knots" in fix else None
        lat = _dms_to_decimal(fix.get("latitude", {}))
        lon = _dms_to_decimal(fix.get("longitude", {}))
        valid = bool(fix.get("lock", False)) or (lat is not None and lon is not None)
        return {"kph": kph, "lat": lat, "lon": lon, "valid": valid}

    # Fallback (coord-only; not expected to satisfy threshold logic)
    lp = _get("/status/gps/lastpos")
    if lp and lp.get("latitude") is not None and lp.get("longitude") is not None:
        dbg("[GPS] Using /status/gps/lastpos (no speed available)")
        return {"kph": None, "lat": lp.get("latitude"), "lon": lp.get("longitude"), "valid": True}

    dbg("[GPS] No fix and no lastpos available.")
    return {"kph": None, "lat": None, "lon": None, "valid": False}

def make_alert(router, avg_kph, lat, lon):
    coords = f"{round(float(lat or 0.0), 6)},{round(float(lon or 0.0), 6)}"
    maps_url = f"https://www.google.com/maps?q={coords}"
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    speed_txt = f"{round(float(avg_kph or 0.0), 1)} km/h"

    # One-line, human-readable payload (no quotes/brackets)
    return (f"Speeding Alert | Router: {router} | Speed: {speed_txt} | "
            f"Location: {coords} | Google Maps: {maps_url} | "
            f"Timestamp: {timestamp} | Threshold: {THRESH_KPH} km/h")

def main():
    cp.log("Starting speeding_alert (1 Hz, 4-sample block averaging)")
    router = get_router_name()
    dbg(f"Router: {router}")
    dbg(f"Config -> THRESH_KPH={THRESH_KPH}, BLOCK_SIZE={BLOCK_SIZE}, "
        f"SAMPLE_PERIOD_S={SAMPLE_PERIOD_S}s, ALERT_RESET_UNDER_SAMPLES={ALERT_RESET_UNDER_SAMPLES}, "
        f"EXTENSIVE_LOGS={EXTENSIVE_LOGS}")

    # hold last 4 speeds that are >= threshold; clear on any sub-threshold/invalid
    block_speeds = []
    last_lat = None
    last_lon = None

    # re-arm logic: after an alert, require N valid sub-threshold samples
    armed = True
    under_since_alert = 0
    sample_idx = 0

    next_t = time.time()
    while True:
        try:
            gps = read_gps()

            # Update last known coordinates (use most recent sample in the block for alert)
            if gps["lat"] is not None and gps["lon"] is not None:
                last_lat, last_lon = gps["lat"], gps["lon"]

            kph = gps["kph"]
            valid_sample = gps["valid"] and (kph is not None)

            # Per-sample diagnostic
            sample_idx += 1
            dbg(f"[SAMPLE {sample_idx}] armed={armed} kph={kph if kph is not None else 'None'} "
                f"valid={valid_sample} coords=({last_lat},{last_lon}) "
                f"block_len={len(block_speeds)} threshold={THRESH_KPH}")

            # Handle re-arming window after an alert
            if not armed:
                if valid_sample:
                    if kph < THRESH_KPH:
                        under_since_alert += 1
                        dbg(f"[RE-ARM] sub-threshold count={under_since_alert}/{ALERT_RESET_UNDER_SAMPLES} (kph={kph})")
                        if under_since_alert >= ALERT_RESET_UNDER_SAMPLES:
                            armed = True
                            under_since_alert = 0
                            dbg("[RE-ARM] Alert logic re-armed.")
                    else:
                        # If speed pops back above threshold while disarmed, keep waiting for sub-threshold samples.
                        dbg(f"[RE-ARM] still disarmed; kph={kph} >= threshold, waiting for {ALERT_RESET_UNDER_SAMPLES} sub-threshold samples.")
                else:
                    if gps["kph"] is None:
                        dbg("[RE-ARM] invalid sample: kph is None; cannot count toward re-arm.")
                    elif not gps["valid"]:
                        dbg("[RE-ARM] invalid sample: GPS not valid; cannot count toward re-arm.")
                # Do not accumulate while disarmed
                if block_speeds:
                    dbg("[RE-ARM] clearing any partial block while disarmed.")
                block_speeds.clear()

            else:
                # ARMED path: either contribute to block or clear it
                if valid_sample and kph >= THRESH_KPH:
                    block_speeds.append(float(kph))
                    dbg(f"[BLOCK] appended kph={kph}; block={block_speeds}")
                    if len(block_speeds) == BLOCK_SIZE:
                        avg_kph = sum(block_speeds) / BLOCK_SIZE
                        msg = make_alert(router, avg_kph, last_lat, last_lon)
                        try:
                            cp.alert(msg)
                            cp.log(f"[ALERT] Speeding (avg {avg_kph:.2f} km/h): {msg}")
                        except Exception as e:
                            cp.log(f"[ALERT ERROR] sending alert failed: {e}")
                        # reset after successful block alert (non-overlapping windows)
                        block_speeds.clear()
                        armed = False
                        under_since_alert = 0
                        dbg("[STATE] Disarmed after alert; waiting for sub-threshold samples to re-arm.")
                else:
                    # any sub-threshold/invalid sample breaks the block
                    if not valid_sample:
                        reason = []
                        if not gps["valid"]: reason.append("gps_valid=False")
                        if kph is None: reason.append("kph=None")
                        dbg(f"[BLOCK CLEAR] invalid sample -> {', '.join(reason)}")
                    else:
                        dbg(f"[BLOCK CLEAR] kph={kph} < threshold={THRESH_KPH}")
                    if block_speeds:
                        dbg(f"[BLOCK CLEAR] clearing partial block: {block_speeds}")
                    block_speeds.clear()

            # pace loop to 1 Hz with drift correction
            next_t += SAMPLE_PERIOD_S
            sleep_s = max(0.0, next_t - time.time())
            if sleep_s > 0:
                time.sleep(sleep_s)
            else:
                dbg(f"[TIMING] loop lagged by {-sleep_s:.3f}s; correcting scheduler baseline.")
                next_t = time.time()

        except Exception as e:
            cp.log(f"[LOOP ERROR] {e}")
            time.sleep(SAMPLE_PERIOD_S)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        cp.log("Stopped speeding_alert")

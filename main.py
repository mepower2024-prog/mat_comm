# main.py
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, validator
from typing import Optional, List
from datetime import datetime, timezone
import sqlite3
import threading
import uvicorn
from fastapi import Request
import json

DATABASE_URL = "mat_comm_db.db"

# --- Threading lock for sqlite writes (sqlite is limited with concurrency) ---
db_lock = threading.Lock()

# --- Pydantic models for each meter type (what the meter posts) ---
class BaseReading(BaseModel):
    meter_id: str
    V_R: float
    V_Y: float
    V_B: float
    I_R: float
    I_Y: float
    I_B: float
    P: float
    Q: float
    V: float
    I: float
    P: float
    SOC: float
    timestamp: str

    @validator("timestamp")
    def parse_timestamp(cls, v):
        # flexible parsing: try ISO with Z, then isoformat, then space separated
        try:
            if v.endswith("Z"):
                v = v.replace("Z", "+00:00")
            dt = datetime.fromisoformat(v)
            # normalize to UTC
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            return dt.isoformat()
        except Exception:
            # fallback attempts with common formats
            fmts = [
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%dT%H:%M:%S.%f",
                "%Y-%m-%d %H:%M:%S.%f",
            ]
            for f in fmts:
                try:
                    dt = datetime.strptime(v, f)
                    dt = dt.replace(tzinfo=timezone.utc)
                    return dt.isoformat()
                except Exception:
                    continue
            raise ValueError("timestamp must be ISO format or 'YYYY-MM-DD HH:MM:SS'")

# Battery: I, V, P, SOC, on/off stored in status table too
class BatteryReading(BaseReading):
    V: Optional[float]
    I: Optional[float]
    P: Optional[float]
    SOC: Optional[float]

# PV: V, I, P, Irradiance, Temp
class PVReading(BaseReading):
    V: Optional[float]
    I: Optional[float]
    P: Optional[float]
    irradiance: Optional[float]
    temperature: Optional[float]

# Load: 3-phase voltages, 3-phase currents, P and Q
class LoadReading(BaseReading):
    V_R: Optional[float]
    V_Y: Optional[float]
    V_B: Optional[float]
    I_R: Optional[float]
    I_Y: Optional[float]
    I_B: Optional[float]
    P: Optional[float]
    Q: Optional[float]

# Switch model from frontend
class SwitchPayload(BaseModel):
    on: bool

# --- Initialize DB and tables ---
def init_database():
    conn = sqlite3.connect(DATABASE_URL, timeout=30, check_same_thread=False)
    cur = conn.cursor()

    # status table for all meters' on/off and last_update
    cur.execute("""
        CREATE TABLE IF NOT EXISTS meter_status (
            meter_id TEXT PRIMARY KEY,
            meter_type TEXT NOT NULL,
            is_on INTEGER DEFAULT 0,
            last_update TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # battery table
    cur.execute("""
        CREATE TABLE IF NOT EXISTS battery_readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meter_id TEXT,
            timestamp TEXT,
            V REAL,
            I REAL,
            P REAL,
            SOC REAL
        )
    """)

    # pv table
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pv_readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meter_id TEXT,
            timestamp TEXT,
            V REAL,
            I REAL,
            P REAL,
            irradiance REAL,
            temperature REAL
        )
    """)

    # three load tables: load1, load2, load3
    for i in (1, 2, 3):
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS load{i}_readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                meter_id TEXT,
                timestamp TEXT,
                V_R REAL, V_Y REAL, V_B REAL,
                I_R REAL, I_Y REAL, I_B REAL,
                P REAL,
                Q REAL
            )
        """)

    # Insert initial meter_status rows (5 meters total)
    sample_meters = [
        ("battery_01", "battery"),
        ("pv_01", "pv"),
        ("load_01", "load"),
        ("load_02", "load"),
        ("load_03", "load"),
    ]
    for meter_id, mtype in sample_meters:
        cur.execute("""
            INSERT OR IGNORE INTO meter_status (meter_id, meter_type, is_on)
            VALUES (?, ?, ?)
        """, (meter_id, mtype, 0))

    conn.commit()
    conn.close()
    print("✅ DB initialized (v2)")

# --- Helper DB functions ---
def get_conn():
    return sqlite3.connect(DATABASE_URL, timeout=30, check_same_thread=False)

def iso_to_utc_str(iso_ts: str) -> str:
    # input is normalized iso from validator (with tzinfo)
    try:
        dt = datetime.fromisoformat(iso_ts)
        dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

# --- FastAPI app ---
app = FastAPI(title="Energy Monitoring API v2 - separate meter tables")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "https://energy-monitoring-frontend.onrender.com",
        "*"  # restrict in production
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.on_event("startup")
def startup():
    init_database()

# --- Endpoints for posting readings ---
@app.post("/api/battery/data", status_code=201)
def post_battery(reading: BatteryReading):
    ts = iso_to_utc_str(reading.timestamp)
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute("""
                INSERT INTO battery_readings (meter_id, timestamp, V, I, P, SOC)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (reading.meter_id, ts, reading.V, reading.I, reading.P, reading.SOC))
            # update status last_update
            cur.execute("""
                UPDATE meter_status SET last_update = ?, is_on = is_on
                WHERE meter_id = ?
            """, (ts, reading.meter_id))
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise HTTPException(status_code=500, detail=str(e))
        finally:
            conn.close()
    return {"status": "ok", "meter_id": reading.meter_id, "timestamp": ts}

@app.post("/api/pv/data", status_code=201)
def post_pv(reading: PVReading):
    ts = iso_to_utc_str(reading.timestamp)
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute("""
                INSERT INTO pv_readings (meter_id, timestamp, V, I, P, irradiance, temperature)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (reading.meter_id, ts, reading.V, reading.I, reading.P, reading.irradiance, reading.temperature))

            cur.execute("""
                UPDATE meter_status SET last_update = ? WHERE meter_id = ?
            """, (ts, reading.meter_id))

            conn.commit()
        except Exception as e:
            conn.rollback()
            raise HTTPException(status_code=500, detail=str(e))
        finally:
            conn.close()
    return {"status": "ok", "meter_id": reading.meter_id, "timestamp": ts}

@app.post("/api/load/{load_id}/data", status_code=201)
def post_load(load_id: int, reading: LoadReading):
    if load_id not in (1, 2, 3):
        raise HTTPException(status_code=400, detail="load_id must be 1, 2 or 3")
    ts = iso_to_utc_str(reading.timestamp)
    table = f"load{load_id}_readings"
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(f"""
                INSERT INTO {table} (meter_id, timestamp, V_R, V_Y, V_B, I_R, I_Y, I_B, P, Q)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (reading.meter_id, ts, reading.V_R, reading.V_Y, reading.V_B,
                  reading.I_R, reading.I_Y, reading.I_B, reading.P, reading.Q))

            cur.execute("""
                UPDATE meter_status SET last_update = ? WHERE meter_id = ?
            """, (ts, reading.meter_id))

            conn.commit()
        except Exception as e:
            conn.rollback()
            raise HTTPException(status_code=500, detail=str(e))
        finally:
            conn.close()
    return {"status": "ok", "meter_id": reading.meter_id, "timestamp": ts}

# --- Endpoints to get meter list and statuses ---
@app.get("/api/meters")
def get_meters():
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT meter_id, meter_type, is_on, last_update FROM meter_status")
        rows = cur.fetchall()
        meters = []
        for r in rows:
            meters.append({
                "meter_id": r[0],
                "meter_type": r[1],
                "is_on": bool(r[2]),
                "last_update": r[3]
            })
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()
    return {"meters": meters}

# --- Endpoint for front-end toggling on/off for a meter ---
@app.post("/api/meter/{meter_id}/switch")
def switch_meter(meter_id: str, payload: SwitchPayload):
    ts = datetime.utcnow().replace(tzinfo=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        try:
            # ensure meter exists
            cur.execute("SELECT meter_id FROM meter_status WHERE meter_id = ?", (meter_id,))
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="meter not found")
            cur.execute("""
                UPDATE meter_status SET is_on = ?, last_update = ? WHERE meter_id = ?
            """, (1 if payload.on else 0, ts, meter_id))
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except Exception as e:
            conn.rollback()
            raise HTTPException(status_code=500, detail=str(e))
        finally:
            conn.close()
    return {"status": "ok", "meter_id": meter_id, "is_on": payload.on, "last_update": ts}

# --- Endpoints to get readings for each meter (recent N, default 100) ---
@app.get("/api/battery/readings")
def get_battery_readings(limit: int = 100):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT meter_id, timestamp, V, I, P, SOC FROM battery_readings
            ORDER BY timestamp DESC LIMIT ?
        """, (limit,))
        rows = cur.fetchall()
        readings = []
        for r in rows:
            readings.append({
                "meter_id": r[0],
                "timestamp": r[1],
                "V": r[2],
                "I": r[3],
                "P": r[4],
                "SOC": r[5]
            })
    finally:
        conn.close()
    return {"meter": "battery", "readings": readings}
@app.post("/api/battery/data", status_code=201)
def post_battery_data(reading: BatteryReading):
    """
    Save battery readings into battery_readings table.
    """
    ts = iso_to_utc_str(reading.timestamp)

    with db_lock:
        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute("""
                INSERT INTO battery_readings (meter_id, timestamp, V, I, P, SOC)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                reading.meter_id,
                ts,
                reading.V,
                reading.I,
                reading.P,
                reading.SOC,
            ))

            cur.execute("""
                UPDATE meter_status SET last_update = ? WHERE meter_id = ?
            """, (ts, reading.meter_id))

            conn.commit()

        except Exception as e:
            conn.rollback()
            raise HTTPException(status_code=500, detail=str(e))

        finally:
            conn.close()

    return {
        "status": "ok",
        "meter_id": reading.meter_id,
        "timestamp": ts
    }

@app.get("/api/pv/readings")
def get_pv_readings(limit: int = 100):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT meter_id, timestamp, V, I, P, irradiance, temperature FROM pv_readings
            ORDER BY timestamp DESC LIMIT ?
        """, (limit,))
        rows = cur.fetchall()
        readings = []
        for r in rows:
            readings.append({
                "meter_id": r[0],
                "timestamp": r[1],
                "V": r[2],
                "I": r[3],
                "P": r[4],
                "irradiance": r[5],
                "temperature": r[6]
            })
    finally:
        conn.close()
    return {"meter": "pv", "readings": readings}

@app.get("/api/load/{load_id}/readings")
def get_load_readings(load_id: int, limit: int = 100):
    if load_id not in (1, 2, 3):
        raise HTTPException(status_code=400, detail="load_id must be 1,2 or 3")
    table = f"load{load_id}_readings"
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(f"""
            SELECT meter_id, timestamp, V_R, V_Y, V_B, I_R, I_Y, I_B, P, Q FROM {table}
            ORDER BY timestamp DESC LIMIT ?
        """, (limit,))
        rows = cur.fetchall()
        readings = []
        for r in rows:
            readings.append({
                "meter_id": r[0],
                "timestamp": r[1],
                "voltages": {"V_R": r[2], "V_Y": r[3], "V_B": r[4]},
                "currents": {"I_R": r[5], "I_Y": r[6], "I_B": r[7]},
                "P": r[8],
                "Q": r[9]
            })
    finally:
        conn.close()
    return {"meter": f"load{load_id}", "readings": readings}

# --- Small helper: get current status of a single meter ---
@app.get("/api/meter/{meter_id}/status")
def get_meter_status(meter_id: str):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT meter_id, meter_type, is_on, last_update FROM meter_status WHERE meter_id = ?", (meter_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="meter not found")
        return {"meter_id": row[0], "meter_type": row[1], "is_on": bool(row[2]), "last_update": row[3]}
    finally:
        conn.close()
@app.middleware("http")
async def log_requests(request: Request, call_next):
    if request.url.path.startswith("/api/battery"):
        body = await request.body()
        try:
            print("\n--- RAW BATTERY POST BODY ---")
            print(body.decode())
        except:
            pass
    response = await call_next(request)
    return response
# --- If you want to run locally ---
if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)

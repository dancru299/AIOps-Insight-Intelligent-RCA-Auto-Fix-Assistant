import contextvars
import json
import logging
import time
import uuid
import os
import traceback
from typing import Dict, Any

from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
import psutil
from prometheus_client import Counter, Histogram, Gauge, generate_latest

# --- SETUP STRUCTURAL LOGGING ---
correlation_id_ctx = contextvars.ContextVar("correlation_id", default="")

class JsonFormatter(logging.Formatter):
    def format(self, record):
        corr_id = correlation_id_ctx.get()
        log_record = {
            "timestamp": self.formatTime(record, self.datefmt) or time.strftime('%Y-%m-%dT%H:%M:%S%z'),
            "level": record.levelname,
            "service": "user-service",
            "message": record.getMessage(),
            "correlation_id": corr_id,
        }
        if record.exc_info:
            log_record["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_record)

def setup_logging():
    handler = logging.StreamHandler()
    formatter = JsonFormatter()
    handler.setFormatter(formatter)
    
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    for h in root_logger.handlers[:]:
        root_logger.removeHandler(h)
    root_logger.addHandler(handler)
    
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

setup_logging()
logger = logging.getLogger("user-service")

# --- PROMETHEUS METRICS ---
REQUEST_COUNT = Counter(
    "http_requests_total", 
    "Total HTTP requests received", 
    ["service", "method", "endpoint", "status"]
)
REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds", 
    "HTTP request latency in seconds", 
    ["service", "method", "endpoint"]
)
ACTIVE_REQUESTS = Gauge(
    "http_active_requests", 
    "Number of active HTTP requests", 
    ["service", "method", "endpoint"]
)
SYSTEM_MEMORY = Gauge(
    "system_memory_usage_bytes", 
    "Memory usage in bytes", 
    ["service"]
)

# --- INJECTABLE FAULTS STATE ---
db_connection_fail = False

app = FastAPI(title="User Service")

# --- MOCK USER DATABASE ---
MOCK_USERS = {
    1: {"id": 1, "name": "Nguyen Van A", "email": "a.nguyen@example.com", "status": "active"},
    2: {"id": 2, "name": "Tran Thi B", "email": "b.tran@example.com", "status": "active"},
    3: {"id": 3, "name": "Le Van C", "email": "c.le@example.com", "status": "suspended"},
}

# --- MIDDLEWARES ---
@app.middleware("http")
async def log_and_metrics_middleware(request: Request, call_next):
    corr_id = request.headers.get("X-Correlation-ID", str(uuid.uuid4()))
    token = correlation_id_ctx.set(corr_id)
    
    method = request.method
    endpoint = request.url.path
    
    if endpoint == "/metrics":
        response = await call_next(request)
        correlation_id_ctx.reset(token)
        return response

    ACTIVE_REQUESTS.labels(service="user-service", method=method, endpoint=endpoint).inc()
    start_time = time.time()
    
    logger.info(f"Incoming request: {method} {endpoint}")
    
    try:
        response = await call_next(request)
        duration = time.time() - start_time
        status_code = str(response.status_code)
        
        REQUEST_COUNT.labels(service="user-service", method=method, endpoint=endpoint, status=status_code).inc()
        REQUEST_LATENCY.labels(service="user-service", method=method, endpoint=endpoint).observe(duration)
        
        response.headers["X-Correlation-ID"] = corr_id
        logger.info(f"Request completed: {method} {endpoint} - Status {status_code} in {duration:.4f}s")
        return response
    except Exception as e:
        duration = time.time() - start_time
        REQUEST_COUNT.labels(service="user-service", method=method, endpoint=endpoint, status="500").inc()
        REQUEST_LATENCY.labels(service="user-service", method=method, endpoint=endpoint).observe(duration)
        logger.error(f"Request failed: {method} {endpoint} - Error: {str(e)}", exc_info=True)
        return Response(content="Internal Server Error", status_code=500)
    finally:
        ACTIVE_REQUESTS.labels(service="user-service", method=method, endpoint=endpoint).dec()
        correlation_id_ctx.reset(token)

# --- ENDPOINTS ---
@app.get("/users/{user_id}")
async def get_user(user_id: int):
    global db_connection_fail
    logger.info(f"Retrieving user details for user_id={user_id}")
    
    # Simulate DB Connection Failure
    if db_connection_fail:
        # Create a realistic SQLAlchemy / PostgreSQL driver exception
        err_msg = "sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 10 reached, connection timed out, timeout 30.00"
        logger.error(f"Database error occurred: {err_msg}")
        
        # Raise HTTPException with 500 code and mock db driver traceback in detail
        raise HTTPException(
            status_code=500,
            detail={
                "error": "Internal Server Error",
                "message": "Database connection timeout. Pool exhausted.",
                "traceback": "Traceback (most recent call last):\n  File \"/app/app.py\", line 104, in get_user\n    db_conn = db_pool.acquire(timeout=30.0)\n  File \"/usr/local/lib/python3.10/site-packages/sqlalchemy/pool/impl.py\", line 150, in acquire\n    raise TimeoutError(\"QueuePool limit of size 5 overflow 10 reached...\")\nsqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 10 reached, connection timed out, timeout 30.00"
            }
        )
        
    if user_id not in MOCK_USERS:
        logger.warning(f"User user_id={user_id} not found in database.")
        raise HTTPException(status_code=404, detail="User not found")
        
    user_info = MOCK_USERS[user_id]
    logger.info(f"User query successful. user_id={user_id}, name={user_info['name']}")
    return user_info

# --- INJECTION CONTROLLERS ---
@app.post("/inject/db-fail")
async def inject_db_fail():
    global db_connection_fail
    db_connection_fail = True
    logger.warning("INJECTION: Simulating database connection failure. All DB queries will now fail.")
    return {"status": "DB connection failure injected"}

@app.post("/reset")
async def reset_service():
    global db_connection_fail
    db_connection_fail = False
    logger.info("Service reset. Cleared DB connection failures.")
    return {"status": "Service reset completed"}

@app.get("/metrics", response_class=PlainTextResponse)
def metrics():
    process = psutil.Process(os.getpid())
    SYSTEM_MEMORY.labels(service="user-service").set(process.memory_info().rss)
    return generate_latest()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8003)

import asyncio
import contextvars
import json
import logging
import time
import uuid
import os
import gc
from typing import Dict, Any

from fastapi import FastAPI, Request, Response, HTTPException, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
import httpx
import psutil
from prometheus_client import Counter, Histogram, Gauge, generate_latest, CONTENT_TYPE_LATEST

# --- SETUP STRUCTURAL LOGGING ---
correlation_id_ctx = contextvars.ContextVar("correlation_id", default="")

class JsonFormatter(logging.Formatter):
    def format(self, record):
        corr_id = correlation_id_ctx.get()
        log_record = {
            "timestamp": self.formatTime(record, self.datefmt) or time.strftime('%Y-%m-%dT%H:%M:%S%z'),
            "level": record.levelname,
            "service": "booking-service",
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
    
    # Silence verbose uvicorn access logs
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

setup_logging()
logger = logging.getLogger("booking-service")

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

# --- SERVICE URLS ---
USER_SERVICE_URL = os.getenv("USER_SERVICE_URL", "http://user-service:8003")
PAYMENT_SERVICE_URL = os.getenv("PAYMENT_SERVICE_URL", "http://payment-service:8002")

# --- INJECTABLE FAULTS STATE ---
# Memory leak state
leaked_memory_list = []
leak_task = None

app = FastAPI(title="Booking Service")

# --- MIDDLEWARES ---
@app.middleware("http")
async def log_and_metrics_middleware(request: Request, call_next):
    # Correlation ID propagation
    corr_id = request.headers.get("X-Correlation-ID", str(uuid.uuid4()))
    token = correlation_id_ctx.set(corr_id)
    
    method = request.method
    endpoint = request.url.path
    
    # Exclude /metrics from logging/metrics collection to avoid noise
    if endpoint == "/metrics":
        response = await call_next(request)
        correlation_id_ctx.reset(token)
        return response

    ACTIVE_REQUESTS.labels(service="booking-service", method=method, endpoint=endpoint).inc()
    start_time = time.time()
    
    logger.info(f"Incoming request: {method} {endpoint}")
    
    try:
        response = await call_next(request)
        duration = time.time() - start_time
        status_code = str(response.status_code)
        
        REQUEST_COUNT.labels(service="booking-service", method=method, endpoint=endpoint, status=status_code).inc()
        REQUEST_LATENCY.labels(service="booking-service", method=method, endpoint=endpoint).observe(duration)
        
        response.headers["X-Correlation-ID"] = corr_id
        logger.info(f"Request completed: {method} {endpoint} - Status {status_code} in {duration:.4f}s")
        return response
    except Exception as e:
        duration = time.time() - start_time
        REQUEST_COUNT.labels(service="booking-service", method=method, endpoint=endpoint, status="500").inc()
        REQUEST_LATENCY.labels(service="booking-service", method=method, endpoint=endpoint).observe(duration)
        logger.error(f"Request failed: {method} {endpoint} - Error: {str(e)}", exc_info=True)
        return Response(content="Internal Server Error", status_code=500)
    finally:
        ACTIVE_REQUESTS.labels(service="booking-service", method=method, endpoint=endpoint).dec()
        correlation_id_ctx.reset(token)

# --- ENDPOINTS ---
class BookingRequest(BaseModel):
    user_id: int
    amount: float

@app.post("/bookings")
async def create_booking(payload: BookingRequest):
    corr_id = correlation_id_ctx.get()
    headers = {"X-Correlation-ID": corr_id}
    
    logger.info(f"Processing booking for user={payload.user_id}, amount={payload.amount}")
    
    # 1. Check User Service
    user_url = f"{USER_SERVICE_URL}/users/{payload.user_id}"
    logger.info(f"Checking user status from {user_url}")
    try:
        async with httpx.AsyncClient() as client:
            user_response = await client.get(user_url, headers=headers, timeout=5.0)
    except httpx.RequestError as exc:
        logger.error(f"Failed to communicate with user-service: {exc}")
        raise HTTPException(status_code=503, detail="User service unavailable")
        
    if user_response.status_code != 200:
        logger.warning(f"User service returned status {user_response.status_code}: {user_response.text}")
        raise HTTPException(
            status_code=user_response.status_code, 
            detail=f"User validation failed: {user_response.text}"
        )
    
    user_data = user_response.json()
    logger.info(f"User validated successfully: {user_data.get('name')}")
    
    # 2. Process Payment
    payment_url = f"{PAYMENT_SERVICE_URL}/payments"
    payment_payload = {"user_id": payload.user_id, "amount": payload.amount}
    logger.info(f"Initiating payment to {payment_url}")
    try:
        async with httpx.AsyncClient() as client:
            payment_response = await client.post(payment_url, json=payment_payload, headers=headers, timeout=5.0)
    except httpx.TimeoutException:
        logger.error("Payment service request timed out after 5.0 seconds")
        raise HTTPException(status_code=504, detail="Payment gateway timeout")
    except httpx.RequestError as exc:
        logger.error(f"Failed to communicate with payment-service: {exc}")
        raise HTTPException(status_code=503, detail="Payment service unavailable")
        
    if payment_response.status_code != 200:
        logger.warning(f"Payment service failed with status {payment_response.status_code}: {payment_response.text}")
        raise HTTPException(
            status_code=payment_response.status_code, 
            detail=f"Payment processing failed: {payment_response.text}"
        )
        
    payment_data = payment_response.json()
    logger.info(f"Payment processed successfully, txn={payment_data.get('transaction_id')}")
    
    # 3. Complete Booking
    booking_id = f"bk-{uuid.uuid4().hex[:8]}"
    logger.info(f"Booking completed successfully. booking_id={booking_id}")
    return {
        "status": "success",
        "booking_id": booking_id,
        "user": user_data,
        "payment": payment_data
    }

@app.get("/deployment-history")
async def get_deployment_history():
    history_path = os.path.join(os.path.dirname(__file__), "deployment_history.json")
    if os.path.exists(history_path):
        with open(history_path, "r") as f:
            return json.load(f)
    return []

# --- INJECTION CONTROLLERS ---
@app.post("/inject/memory-leak")
async def inject_memory_leak():
    global leak_task
    if leak_task and not leak_task.done():
        return {"status": "Memory leak already running"}
        
    logger.warning("INJECTION: Spawning memory leak background task.")
    
    async def leak_loop():
        # Continually append blocks to consume memory
        while True:
            # Append 20MB block of data
            leaked_memory_list.append("x" * (20 * 1024 * 1024))
            process = psutil.Process(os.getpid())
            mem_mb = process.memory_info().rss / (1024 * 1024)
            logger.warning(f"MEMORY LEAK ACTIVE: Appended 20MB. Current RSS: {mem_mb:.2f} MB")
            await asyncio.sleep(2)
            
    leak_task = asyncio.create_task(leak_loop())
    return {"status": "Memory leak successfully injected and running"}

@app.post("/reset")
async def reset_service():
    global leak_task, leaked_memory_list
    if leak_task:
        leak_task.cancel()
        try:
            await leak_task
        except asyncio.CancelledError:
            pass
        leak_task = None
        
    leaked_memory_list.clear()
    gc.collect()
    logger.info("Service reset. Cleared memory leaks and collected garbage.")
    return {"status": "Service reset completed"}

@app.get("/metrics", response_class=PlainTextResponse)
def metrics():
    # Update system memory gauge before serving metrics
    process = psutil.Process(os.getpid())
    SYSTEM_MEMORY.labels(service="booking-service").set(process.memory_info().rss)
    return generate_latest()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)

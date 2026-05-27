import asyncio
import contextvars
import json
import logging
import time
import uuid
import os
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
            "service": "payment-service",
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
logger = logging.getLogger("payment-service")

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
injected_latency = 0.0  # seconds to sleep per request

app = FastAPI(title="Payment Service")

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

    ACTIVE_REQUESTS.labels(service="payment-service", method=method, endpoint=endpoint).inc()
    start_time = time.time()
    
    logger.info(f"Incoming request: {method} {endpoint}")
    
    try:
        response = await call_next(request)
        duration = time.time() - start_time
        status_code = str(response.status_code)
        
        REQUEST_COUNT.labels(service="payment-service", method=method, endpoint=endpoint, status=status_code).inc()
        REQUEST_LATENCY.labels(service="payment-service", method=method, endpoint=endpoint).observe(duration)
        
        response.headers["X-Correlation-ID"] = corr_id
        logger.info(f"Request completed: {method} {endpoint} - Status {status_code} in {duration:.4f}s")
        return response
    except Exception as e:
        duration = time.time() - start_time
        REQUEST_COUNT.labels(service="payment-service", method=method, endpoint=endpoint, status="500").inc()
        REQUEST_LATENCY.labels(service="payment-service", method=method, endpoint=endpoint).observe(duration)
        logger.error(f"Request failed: {method} {endpoint} - Error: {str(e)}", exc_info=True)
        return Response(content="Internal Server Error", status_code=500)
    finally:
        ACTIVE_REQUESTS.labels(service="payment-service", method=method, endpoint=endpoint).dec()
        correlation_id_ctx.reset(token)

# --- ENDPOINTS ---
class PaymentRequest(BaseModel):
    user_id: int
    amount: float

@app.post("/payments")
async def process_payment(payload: PaymentRequest):
    global injected_latency
    logger.info(f"Processing payment for user_id={payload.user_id}, amount=${payload.amount}")
    
    # Simulate Latency Failure Injection
    if injected_latency > 0:
        logger.warning(f"LATENCY ACTIVE: Sleeping for {injected_latency}s before responding.")
        await asyncio.sleep(injected_latency)
        
    transaction_id = f"tx-{uuid.uuid4().hex[:8]}"
    logger.info(f"Payment processed successfully. transaction_id={transaction_id}")
    return {
        "status": "approved",
        "transaction_id": transaction_id,
        "amount": payload.amount,
        "timestamp": time.time()
    }

# --- INJECTION CONTROLLERS ---
class LatencyInjectionRequest(BaseModel):
    seconds: float = 10.0

@app.post("/inject/timeout")
async def inject_timeout(payload: LatencyInjectionRequest):
    global injected_latency
    injected_latency = payload.seconds
    logger.warning(f"INJECTION: Set latency penalty to {injected_latency}s per request.")
    return {"status": "Timeout injected", "injected_latency_seconds": injected_latency}

@app.post("/reset")
async def reset_service():
    global injected_latency
    injected_latency = 0.0
    logger.info("Service reset. Cleared latency/timeout injection.")
    return {"status": "Service reset completed"}

@app.get("/metrics", response_class=PlainTextResponse)
def metrics():
    process = psutil.Process(os.getpid())
    SYSTEM_MEMORY.labels(service="payment-service").set(process.memory_info().rss)
    return generate_latest()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)

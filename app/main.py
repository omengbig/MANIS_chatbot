import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import settings
from app.core.init_db import init_db

DASHBOARD_HTML_PATH = Path(__file__).resolve().parent / "static" / "dashboard.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: ensure tables exist and seed default services/schedules
    init_db()
    from app.core.maintenance import maintenance_loop

    from app.services.message_queue import message_queue_loop

    tasks = [asyncio.create_task(maintenance_loop()), asyncio.create_task(message_queue_loop())]
    yield
    for task in tasks:
        task.cancel()


app = FastAPI(
    title=settings.APP_NAME,
    description="Universal AI Booking Engine supporting WhatsApp bots, Flutter mobile apps, and REST API clients.",
    version="1.2.0",
    lifespan=lifespan,
)

# Enable CORS for Flutter web / dashboards / mobile clients
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


import time
from fastapi import Request
from app.core.error_store import explain_error, record_event

STATUS_TEXT = {200: "OK", 201: "Created", 204: "Done", 400: "Bad request", 401: "Not allowed (missing key)",
               403: "Forbidden", 404: "Not found: no such address", 405: "Wrong method for this address",
               409: "Conflict with existing data", 422: "Rejected: the data sent is invalid",
               500: "Server error while handling this", 502: "Could not reach another service (bridge or Gemini)",
               503: "Service unavailable"}


@app.middleware("http")
async def log_api_requests(request: Request, call_next):
    """Feeds every API call into the dashboard's Live activity tab."""
    path = request.url.path
    if not path.startswith(("/api/", "/webhook/")) or path.endswith("/dashboard/activity"):
        return await call_next(request)
    referer = request.headers.get("referer", "")
    source = "dashboard" if referer.startswith(str(request.base_url)) else (
        "whatsapp bridge" if path.startswith("/webhook/") else "app / other client")
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception as exc:
        record_event("api", f"{request.method} {path} crashed: {explain_error(path, exc)}",
                     f"{type(exc).__name__}: {exc}", level="error", source=source)
        raise
    code = response.status_code
    record_event("api", f"{request.method} {path} → {code} {STATUS_TEXT.get(code, '')}".strip(),
                 request.url.query, level="error" if code >= 500 else "warn" if code >= 400 else "info",
                 ms=int((time.perf_counter() - started) * 1000), source=source)
    return response


from fastapi.responses import JSONResponse
from app.core.error_store import record_error


@app.exception_handler(Exception)
async def unhandled_error_as_json(request: Request, exc: Exception):
    """Any unexpected server error comes back as JSON naming the cause, not a bare
    "Internal Server Error", so the dashboard can show what went wrong."""
    path = request.url.path
    record_error(f"{request.method} {path}", exc)
    message = " ".join(str(exc).split())[:300]
    return JSONResponse(
        status_code=500,
        content={"detail": f"{explain_error(path, exc)} ({type(exc).__name__}: {message})"},
    )


from app.api.v1.booking_router import router as booking_router
from app.api.v1.chat_router import router as chat_router
from app.api.v1.bridge_router import router as bridge_router
from app.api.v1.dashboard_router import router as dashboard_router

# Include API routers
app.include_router(booking_router, prefix=settings.API_V1_PREFIX)
app.include_router(chat_router, prefix=settings.API_V1_PREFIX)
app.include_router(dashboard_router, prefix=settings.API_V1_PREFIX)
app.include_router(bridge_router)   # Personal QR Bridge webhook (/webhook/wa-bridge)

# The owner app calls /api/v1/services; same handler as /api/v1/bookings/services.
from app.api.v1.booking_router import get_services
from app.schemas.booking import ServiceResponse
app.add_api_route(f"{settings.API_V1_PREFIX}/services", get_services, methods=["GET"],
                  response_model=list[ServiceResponse], tags=["Bookings & Availability"],
                  summary="List Active Services (owner app alias)")


@app.get("/", tags=["Dashboard & UI"], response_class=FileResponse)
def serve_dashboard_root():
    """Serves the Bot Control Panel & QR Login Dashboard at root URL."""
    if DASHBOARD_HTML_PATH.exists():
        return FileResponse(DASHBOARD_HTML_PATH)
    return {"message": "Dashboard UI not found."}


@app.get("/dashboard", tags=["Dashboard & UI"], response_class=FileResponse)
def serve_dashboard():
    """Serves the Bot Control Panel & QR Login Dashboard."""
    if DASHBOARD_HTML_PATH.exists():
        return FileResponse(DASHBOARD_HTML_PATH)
    return {"message": "Dashboard UI not found."}


@app.get("/health", tags=["Health"])
def health_check():
    return {
        "status": "healthy",
        "app_name": settings.APP_NAME,
        "environment": settings.APP_ENV,
        "database": "connected",
        "timezone": settings.DEFAULT_TIMEZONE,
        "docs_url": "/docs",
        "dashboard_url": "/dashboard",
    }

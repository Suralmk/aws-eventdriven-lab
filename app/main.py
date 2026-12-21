import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import APP_VERSION, get_settings
from app.routes import router

logging.basicConfig(
    level=get_settings().log_level.upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

app = FastAPI(
    title="Order Events API",
    description="Publishes order and payment events to SNS / SQS for the aws-eventdriven-lab pipeline.",
    version=APP_VERSION,
)
app.include_router(router)

# The web/ console calls the API from the browser. Only listed origins get
# CORS headers; the API key still guards every business endpoint.
if origins := get_settings().cors_origin_list:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-API-Key"],
        max_age=600,
    )

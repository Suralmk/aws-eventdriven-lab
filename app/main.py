import logging

from fastapi import FastAPI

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

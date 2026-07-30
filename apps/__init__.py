from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from apps.routes import router
from apps.config import TELNYX_API_KEY
import httpx
import json


def create_app() -> FastAPI:
    app = FastAPI(
        title="Medicraft Voice AI API",
        description="Voice AI-enabled conversation and data extraction system",
        version="1.0.0",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(router)

    return app
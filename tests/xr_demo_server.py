"""Loopback-only Rider API for XR tests. No configured devices or saved state."""

import argparse
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT.parents[1])]


@asynccontextmanager
async def demo_lifespan(app):
    from venom_module_rider.service import RiderService

    service = RiderService(())
    app.state.rider = service
    try:
        await service.select("demo", service.session, persist=False)
        if not service.in_process_demo or len(service.devices) != 1:
            raise RuntimeError("The XR fixture requires an isolated simulator")
        yield
    finally:
        await service.close()


def create_app():
    from venom_module_rider.api.routes import router

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(router)
    # Use the real panel routes, never the host startup or background services.
    app.router.lifespan_context = demo_lifespan
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18871)
    args = parser.parse_args()
    uvicorn.run(create_app(), host="127.0.0.1", port=args.port, access_log=False)

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .admin_projects import router as admin_projects_router
from .api import router
from .build_info import REGISTRY_VERSION
from .client_events import router as client_events_router
from .config import Settings, get_settings
from .logging_config import configure_logging
from .middleware import SecurityMiddleware
from .server_directory import router as server_directory_router
from .sso import router as sso_router
from .working_copies import router as working_copies_router
from .workspace import router as workspace_router


@asynccontextmanager
async def lifespan(_: FastAPI):
    logging.getLogger("data_registry").info("registry_started")
    yield
    logging.getLogger("data_registry").info("registry_stopped")


def create_app(settings: Settings | None = None) -> FastAPI:
    configure_logging()
    settings = settings or get_settings()
    application = FastAPI(
        title="Icy Seas Data Registry",
        version=REGISTRY_VERSION,
        lifespan=lifespan,
        docs_url=None if settings.environment != "development" else "/docs",
        redoc_url=None if settings.environment != "development" else "/redoc",
        openapi_url=None if settings.environment != "development" else "/openapi.json",
    )
    application.add_middleware(SecurityMiddleware, settings=settings)

    @application.get("/", include_in_schema=False)
    def landing_page() -> FileResponse:
        return FileResponse(
            Path(__file__).parent / "landing" / "index.html",
            media_type="text/html",
            headers={
                "Cache-Control": "public, max-age=300",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; "
                    "connect-src 'self'; "
                    "img-src 'self'; frame-ancestors 'none'; base-uri 'none'"
                ),
            },
        )

    @application.get("/favicon.svg", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(
            Path(__file__).parent / "landing" / "favicon.svg",
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @application.get("/landing.js", include_in_schema=False)
    def landing_script() -> FileResponse:
        return FileResponse(
            Path(__file__).parent / "landing" / "landing.js",
            media_type="text/javascript",
            headers={"Cache-Control": "public, max-age=300"},
        )

    application.include_router(router)
    application.include_router(sso_router)
    application.include_router(server_directory_router)
    application.include_router(workspace_router)
    application.include_router(working_copies_router)
    application.include_router(admin_projects_router)
    application.include_router(client_events_router)
    application.mount(
        "/admin",
        StaticFiles(directory=Path(__file__).parent / "admin", html=True),
        name="admin-console",
    )
    return application


app = create_app()

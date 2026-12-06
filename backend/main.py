from contextlib import asynccontextmanager
from pathlib import Path

from alembic.config import Config
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from sqlalchemy.orm import sessionmaker

from alembic import command
from backend.api.auth import router as auth_router
from backend.api.routes import router
from backend.compliance import router as compliance_router
from backend.database import models  # noqa: F401
from backend.database.db import make_engine
from backend.publishing import router as publishing_router
from backend.security.auth import LocalAuth
from backend.security.web import BodySizeLimitMiddleware, SecurityHeadersMiddleware
from backend.settings import settings


def create_app(
    *,
    database_url: str | None = None,
    auth_username: str | None = None,
    auth_password: str | None = None,
    auth_secret: str | None = None,
    start_analysis_worker: bool = True,
    start_build_worker: bool | None = None,
    start_publishing_worker: bool | None = None,
    start_capture_worker: bool | None = None,
    start_console_browser_worker: bool | None = None,
    start_orchestration_worker: bool | None = None,
) -> FastAPI:
    resolved_database_url = database_url or settings.database_url
    resolved_username = auth_username or settings.auth_username
    resolved_password = auth_password or (
        settings.auth_password.get_secret_value() if settings.auth_password else None
    )
    resolved_secret = auth_secret or (
        settings.auth_secret.get_secret_value() if settings.auth_secret else None
    )
    auth_values = (resolved_username, resolved_password, resolved_secret)
    local_auth = LocalAuth(*auth_values) if all(auth_values) else None
    run_build_worker = start_analysis_worker if start_build_worker is None else start_build_worker
    run_publishing_worker = (
        start_analysis_worker if start_publishing_worker is None else start_publishing_worker
    )
    run_capture_worker = (
        start_analysis_worker if start_capture_worker is None else start_capture_worker
    )
    run_console_browser_worker = (
        start_analysis_worker
        if start_console_browser_worker is None
        else start_console_browser_worker
    )
    run_orchestration_worker = (
        start_analysis_worker if start_orchestration_worker is None else start_orchestration_worker
    )
    database_engine = make_engine(resolved_database_url)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if application.state.auth is None:
            raise RuntimeError(
                "Configure APP_USERNAME, APP_PASSWORD, and APP_AUTH_SECRET before starting the API"
            )
        config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        config.set_main_option(
            "script_location", str(Path(__file__).resolve().parents[1] / "alembic")
        )
        config.set_main_option("sqlalchemy.url", resolved_database_url.replace("%", "%%"))
        command.upgrade(config, "head")
        from backend.console_agent import ConsoleBrowserWorker
        from backend.workers.analysis import AnalysisWorker
        from backend.workers.builds import BuildWorker
        from backend.workers.capture import CaptureWorker
        from backend.workers.publishing import PublishingWorker

        if start_analysis_worker:
            worker = AnalysisWorker(application.state.session_factory)
            application.state.analysis_worker = worker
            worker.start()
        if run_build_worker:
            build_worker = BuildWorker(application.state.session_factory)
            application.state.build_worker = build_worker
            build_worker.start()
        if run_publishing_worker:
            publishing_worker = PublishingWorker(application.state.session_factory)
            application.state.publishing_worker = publishing_worker
            publishing_worker.start()
        if run_capture_worker:
            capture_worker = CaptureWorker(application.state.session_factory)
            application.state.capture_worker = capture_worker
            capture_worker.start()
        if run_console_browser_worker:
            console_browser_worker = ConsoleBrowserWorker(application.state.session_factory)
            application.state.console_browser_worker = console_browser_worker
            console_browser_worker.start()
        if run_orchestration_worker:
            from backend.orchestration.engine import OrchestrationWorker

            orchestration_worker = OrchestrationWorker(application.state.session_factory)
            application.state.orchestration_worker = orchestration_worker
            orchestration_worker.start()
        yield
        if getattr(application.state, "orchestration_worker", None):
            application.state.orchestration_worker.stop()
        if getattr(application.state, "build_worker", None):
            application.state.build_worker.stop()
        if getattr(application.state, "publishing_worker", None):
            application.state.publishing_worker.stop()
        if getattr(application.state, "capture_worker", None):
            application.state.capture_worker.stop()
        if getattr(application.state, "console_browser_worker", None):
            application.state.console_browser_worker.stop()
        if getattr(application.state, "analysis_worker", None):
            application.state.analysis_worker.stop()
        database_engine.dispose()

    application = FastAPI(
        title="PlayPublish AI",
        version="0.3.0",
        lifespan=lifespan,
        # Interactive API documentation is opt-in (EXPOSE_API_DOCS) and still requires the
        # deployment to be loopback-only; the schema reveals every route.
        docs_url="/api/docs" if settings.expose_api_docs else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if settings.expose_api_docs else None,
    )
    application.state.auth = local_auth
    application.state.database_url = resolved_database_url
    application.state.engine = database_engine
    application.state.session_factory = sessionmaker(
        bind=database_engine, autoflush=False, expire_on_commit=False
    )
    application.add_middleware(
        CORSMiddleware,
        # Explicit origins only (never "*"): the dashboard sends the HttpOnly session cookie.
        allow_origins=settings.allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Content-Type", "Authorization", "Idempotency-Key", "X-CSRF-Token"],
        expose_headers=["Retry-After", "Content-Disposition"],
        max_age=600,
    )
    application.add_middleware(
        BodySizeLimitMiddleware, max_bytes=settings.max_request_body_mb * 1024 * 1024
    )
    application.add_middleware(SecurityHeadersMiddleware, hsts=settings.app_env == "production")
    application.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_host_list)
    application.include_router(auth_router, prefix="/api/v1")
    from backend.dashboard import router as dashboard_router

    # /applications/summaries must be matched before parametrised /applications/{id} routes.
    application.include_router(dashboard_router, prefix="/api/v1")
    application.include_router(router, prefix="/api/v1")
    application.include_router(compliance_router, prefix="/api/v1")
    application.include_router(publishing_router, prefix="/api/v1")
    from backend.console_agent import router as console_browser_router

    application.include_router(console_browser_router, prefix="/api/v1")
    from backend.orchestration.routes import router as orchestration_router

    application.include_router(orchestration_router, prefix="/api/v1")
    return application


app = create_app()

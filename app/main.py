import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.database import async_session
from app.core.media_files import MediaFiles
from app.core.media_rewrite import LocalMediaRewriteMiddleware
from app.core.trailing_slash import StripTrailingSlashMiddleware
from app.services import auto_translate, campaigns, exchange_rates, indexnow, storefront_cache
from app.services import review_requests, transfer_reminders
from app.services import customer_notifications, stock_alerts
from app.services.order_tasks import cancel_expired_pending_orders
from app.services.shipping.sync import sync_shipments

logger = logging.getLogger(__name__)


def _app_logging() -> None:
    """The app's own lines (app.*) in the service log at INFO, beside uvicorn's.

    Uvicorn configures only its loggers; without this, app.* has no handler and
    only warnings and errors reach journald (through logging's last resort) —
    a sweep that ran, a translation written, the scheduler starting: none of
    it showed. They still propagate, so pytest's caplog sees them too.
    """
    app_logger = logging.getLogger("app")
    if not any(getattr(h, "_app_log", False) for h in app_logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
        handler._app_log = True  # type: ignore[attr-defined]
        app_logger.addHandler(handler)
    app_logger.setLevel(logging.INFO)


_app_logging()


async def _run_sla_check() -> None:
    """Scheduled job: cancel expired bank-transfer orders."""
    async with async_session() as db:
        try:
            count = await cancel_expired_pending_orders(db)
            if count:
                logger.info("SLA job: cancelled %d expired order(s).", count)
        except Exception:
            logger.exception("SLA job failed")


async def _run_transfer_reminders() -> None:
    """Scheduled job: the 2nd- and 24th-hour unpaid havale/EFT reminders."""
    try:
        await transfer_reminders.send_due(async_session)
    except Exception:
        logger.exception("Transfer reminder job failed")


async def _run_review_requests() -> None:
    """Scheduled job: the one review request e-mail, 24 h after delivery."""
    try:
        await review_requests.send_due(async_session)
    except Exception:
        logger.exception("Review request job failed")


async def _run_shipment_sync() -> None:
    """Scheduled job: Yurtiçi tracking numbers and statuses for open shipments."""
    async with async_session() as db:
        try:
            count = await sync_shipments(db)
            if count:
                logger.info("Shipment sync: %d shipment(s) updated.", count)
        except Exception:
            logger.exception("Shipment sync failed")


async def _run_stock_alerts() -> None:
    """Scheduled job: "Gelince Haber Ver" notices still pending for a colour now in stock."""
    try:
        await stock_alerts.notify_back_in_stock(async_session)
    except Exception:
        logger.exception("Back-in-stock notices failed")


async def _run_notification_scan() -> None:
    """Scheduled job: "Bildirimler"'s automatic triggers (price drops, back in stock, new products)."""
    try:
        await customer_notifications.scan_job(async_session)
    except Exception:
        logger.exception("Notification scan failed")


async def _run_rates_check() -> None:
    """Scheduled job: a new TCMB bulletin drops the storefront's cached prices."""
    try:
        await exchange_rates.check_for_new_bulletin()
    except Exception:
        logger.exception("Exchange-rate check failed")


async def _run_campaign_resume() -> None:
    """Scheduled job: finish the e-mail campaigns a restart cut off."""
    try:
        await campaigns.resume_stale(async_session)
    except Exception:
        logger.exception("Campaign resume failed")


async def _run_translation_sweep() -> None:
    """Scheduled job: English and Arabic drafts for what was saved without them."""
    try:
        count = await auto_translate.sweep()
        if count:
            logger.info("Translation sweep: %d row(s) drafted.", count)
    except Exception:
        logger.exception("Translation sweep failed")


#: Every job: a run up to 5 minutes late still runs (APScheduler's default is
#: 1 second, and on a one-core server a busy moment would skip it silently),
#: and runs missed meanwhile are made up once, not one by one.
JOB_DEFAULTS = {"misfire_grace_time": 300, "coalesce": True}
#: The first translation sweep a minute after startup, not a full interval later.
FIRST_SWEEP_AFTER = timedelta(minutes=1)


def build_scheduler() -> AsyncIOScheduler:
    """The background jobs, not yet started; says once whether auto-translation is on."""
    scheduler = AsyncIOScheduler(job_defaults=JOB_DEFAULTS)
    scheduler.add_job(_run_sla_check, "interval", hours=1, id="sla_check")
    scheduler.add_job(_run_shipment_sync, "interval", hours=1, id="shipment_sync")
    scheduler.add_job(_run_campaign_resume, "interval", minutes=5, id="campaign_resume")
    scheduler.add_job(_run_transfer_reminders, "interval", minutes=10, id="transfer_reminders")
    scheduler.add_job(_run_review_requests, "interval", minutes=30, id="review_requests")
    scheduler.add_job(_run_stock_alerts, "interval", minutes=15, id="stock_alerts")
    scheduler.add_job(_run_rates_check, "interval", minutes=15, id="rates_check")
    scheduler.add_job(_run_notification_scan, "interval", minutes=5, id="notification_scan")
    if auto_translate.enabled():
        scheduler.add_job(
            _run_translation_sweep,
            "interval",
            minutes=15,
            id="translation_sweep",
            next_run_time=datetime.now(timezone.utc) + FIRST_SWEEP_AFTER,
        )
        logger.info(
            "Auto-translation on (model %s): first sweep in a minute, then every 15 minutes.",
            settings.AUTO_TRANSLATE_MODEL,
        )
    else:
        logger.warning("Auto-translation off: ANTHROPIC_API_KEY is not set.")
    return scheduler


@asynccontextmanager
async def lifespan(application: FastAPI):
    if not settings.BACKGROUND_JOBS:
        logger.warning("Background jobs off (BACKGROUND_JOBS=false): no SLA check, shipment sync, campaigns or translations.")
        yield
        return
    scheduler = build_scheduler()
    scheduler.start()
    logger.info("SLA scheduler started (every 1 hour).")
    yield
    scheduler.shutdown()
    logger.info("SLA scheduler stopped.")
    # A restart (every deploy) must not drop what is still gathering.
    for pending in (indexnow.flush, storefront_cache.flush, stock_alerts.drain):
        try:
            await asyncio.wait_for(pending(), timeout=5)
        except Exception:  # noqa: BLE001 — both are hints; shutting down matters more
            logger.warning("Shutdown flush failed", exc_info=True)


app = FastAPI(
    title="Nargile Malzemesi API",
    version="0.1.0",
    debug=settings.DEBUG,
    lifespan=lifespan,
    # The interactive docs and the schema are for development only: in
    # production (DEBUG off) the API does not describe itself to strangers.
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url="/redoc" if settings.DEBUG else None,
    openapi_url="/openapi.json" if settings.DEBUG else None,
    # Never answer with a slash redirect: its Location carries the Host the API
    # was reached on, which behind the storefront's proxy is not the page's
    # (see app/core/trailing_slash.py). Both spellings are served instead.
    redirect_slashes=False,
)
app.add_middleware(StripTrailingSlashMiddleware)

if settings.REWRITE_LOCAL_MEDIA_URLS:
    app.add_middleware(
        LocalMediaRewriteMiddleware,
        local_origins=settings.LOCAL_MEDIA_ORIGINS,
        public_url=settings.PUBLIC_MEDIA_URL,
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_origin_regex=settings.CORS_ORIGIN_REGEX,
    allow_methods=["*"],
    allow_headers=["*"],
    # Paginated admin lists report their total here.
    expose_headers=["X-Total-Count"],
)

app.include_router(api_router)

# Uploaded media. Only validated raster images are ever written here; an
# address to a JPEG/PNG since converted to WebP is sent on to it (MediaFiles).
settings.MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
app.mount("/media", MediaFiles(directory=settings.MEDIA_ROOT), name="media")


@app.get("/health")
async def health():
    return {"status": "ok"}

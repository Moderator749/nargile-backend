from fastapi import APIRouter

from app.api.v1.announcements import router as announcements_router
from app.api.v1.auth import router as auth_router
from app.api.v1.categories import router as categories_router
from app.api.v1.products import router as products_router
from app.api.v1.orders import router as orders_router
from app.api.v1.account import router as account_router
from app.api.v1.admin_catalog import router as admin_catalog_router
from app.api.v1.admin_customers import router as admin_customers_router
from app.api.v1.admin_dashboard import router as admin_dashboard_router
from app.api.v1.admin_reports import router as admin_reports_router
from app.api.v1.admin_team import router as admin_team_router
from app.api.v1.admin_notes import router as admin_notes_router
from app.api.v1.admin_users import router as admin_users_router
from app.api.v1.admin_communications import router as admin_communications_router
from app.api.v1.password_reset import router as password_reset_router
from app.api.v1.admin_orders import router as admin_orders_router
from app.api.v1.admin_pricing import router as admin_pricing_router
from app.api.v1.admin_promotions import router as admin_promotions_router
from app.api.v1.admin_taxonomy import router as admin_taxonomy_router
from app.api.v1.admin_uploads import router as admin_uploads_router
from app.api.v1.brands import router as brands_router
from app.api.v1.home_content import admin as admin_home_content_router
from app.api.v1.home_content import router as home_content_router
from app.api.v1.home_settings import router as home_settings_router
from app.api.v1.legal import router as legal_router
from app.api.v1.settings import router as settings_router
from app.api.v1.exchange_rates import router as exchange_rates_router
from app.api.v1.payments import router as payments_router
from app.api.v1.cari_payments import admin_router as admin_cari_payments_router
from app.api.v1.cari_payments import router as cari_payments_router
from app.api.v1.track import router as track_router
from app.api.v1.stock_alerts import router as stock_alerts_router
from app.api.v1.wholesale import admin_router as admin_wholesale_router
from app.api.v1.reviews import admin_router as admin_reviews_router
from app.api.v1.reviews import router as reviews_router
from app.api.v1.guides import admin_router as admin_guides_router
from app.api.v1.guides import router as guides_router
from app.api.v1.wholesale import router as wholesale_router
from app.api.v1.newsletter import router as newsletter_router
from app.api.v1.integrations import router as integrations_router
from app.api.v1.access import admin as admin_access_router
from app.api.v1.access import router as access_router
from app.api.v1.admin_aroma_kiosk import router as admin_aroma_kiosk_router
from app.api.v1.customer_notifications import admin as admin_notifications_router
from app.api.v1.customer_notifications import router as notifications_router

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(auth_router)
api_router.include_router(categories_router)
api_router.include_router(products_router)
api_router.include_router(orders_router)
api_router.include_router(payments_router)
api_router.include_router(cari_payments_router)
api_router.include_router(admin_cari_payments_router)
api_router.include_router(admin_catalog_router)
api_router.include_router(admin_orders_router)
api_router.include_router(admin_pricing_router)
api_router.include_router(announcements_router)
api_router.include_router(admin_promotions_router)
api_router.include_router(exchange_rates_router)
api_router.include_router(brands_router)
api_router.include_router(admin_taxonomy_router)
api_router.include_router(home_content_router)
api_router.include_router(admin_home_content_router)
api_router.include_router(home_settings_router)
api_router.include_router(account_router)
api_router.include_router(admin_customers_router)
api_router.include_router(admin_dashboard_router)
api_router.include_router(admin_reports_router)
api_router.include_router(admin_team_router)
api_router.include_router(admin_notes_router)
api_router.include_router(admin_users_router)
api_router.include_router(admin_communications_router)
api_router.include_router(password_reset_router)
api_router.include_router(admin_uploads_router)
api_router.include_router(legal_router)
api_router.include_router(settings_router)
api_router.include_router(newsletter_router)
api_router.include_router(access_router)
api_router.include_router(admin_access_router)
api_router.include_router(integrations_router)
api_router.include_router(track_router)
api_router.include_router(stock_alerts_router)
api_router.include_router(wholesale_router)
api_router.include_router(admin_wholesale_router)
api_router.include_router(reviews_router)
api_router.include_router(admin_reviews_router)
api_router.include_router(guides_router)
api_router.include_router(admin_guides_router)
api_router.include_router(admin_aroma_kiosk_router)
api_router.include_router(notifications_router)
api_router.include_router(admin_notifications_router)

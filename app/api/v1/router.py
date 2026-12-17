from fastapi import APIRouter

from app.api.v1.admin import access as admin_access
from app.api.v1.admin import analytics as admin_analytics
from app.api.v1.admin import backups as admin_backups
from app.api.v1.admin import banners as admin_banners
from app.api.v1.admin import catalog as admin_catalog
from app.api.v1.admin import customers as admin_customers
from app.api.v1.admin import images as admin_images
from app.api.v1.admin import menus as admin_menus
from app.api.v1.admin import orders as admin_orders
from app.api.v1.admin import promotions as admin_promotions
from app.api.v1.admin import providers as admin_providers
from app.api.v1.admin import ranking as admin_ranking
from app.api.v1.admin import reviews as admin_reviews
from app.api.v1.admin import search as admin_search
from app.api.v1.admin import sources as admin_sources
from app.api.v1.admin import store_order as admin_store_order
from app.api.v1.admin import stores as admin_stores
from app.api.v1.admin import system as admin_system
from app.api.v1.public import (
    auth,
    banners,
    media,
    orders,
    products,
    promotions,
    recommendations,
    reviews,
    search,
    stores,
    tracking,
    users,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(search.router)  # before products: /products/search vs /products/{id}
api_router.include_router(products.router)
api_router.include_router(media.router)
api_router.include_router(reviews.router)
api_router.include_router(tracking.router)
api_router.include_router(recommendations.router)
api_router.include_router(orders.router)
api_router.include_router(stores.router)
api_router.include_router(banners.router)
api_router.include_router(promotions.router)
api_router.include_router(admin_providers.router)
api_router.include_router(admin_catalog.router)
api_router.include_router(admin_images.router)
api_router.include_router(admin_search.router)
api_router.include_router(admin_reviews.router)
api_router.include_router(admin_ranking.router)
api_router.include_router(admin_analytics.router)
api_router.include_router(admin_access.router)
api_router.include_router(admin_menus.router)
api_router.include_router(admin_sources.router)
api_router.include_router(admin_system.router)
api_router.include_router(admin_backups.admin_router)
api_router.include_router(admin_backups.public_router)
api_router.include_router(admin_orders.router)
api_router.include_router(admin_customers.router)
api_router.include_router(admin_stores.router)
api_router.include_router(admin_banners.router)
api_router.include_router(admin_promotions.router)
api_router.include_router(admin_store_order.router)

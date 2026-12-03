from fastapi import APIRouter

from app.api.v1.admin import catalog as admin_catalog
from app.api.v1.admin import images as admin_images
from app.api.v1.admin import providers as admin_providers
from app.api.v1.admin import search as admin_search
from app.api.v1.public import auth, media, products, search, users

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(search.router)  # before products: /products/search vs /products/{id}
api_router.include_router(products.router)
api_router.include_router(media.router)
api_router.include_router(admin_providers.router)
api_router.include_router(admin_catalog.router)
api_router.include_router(admin_images.router)
api_router.include_router(admin_search.router)

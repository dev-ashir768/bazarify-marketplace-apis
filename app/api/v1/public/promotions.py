"""Home-page shelves for live promotions flagged "show on home"."""

from fastapi import APIRouter

from app.core.deps import SessionDep
from app.modules.promotions.schemas import PromotionShelf
from app.modules.promotions.service import PromotionService, promotion_filter
from app.modules.search.client import get_client
from app.modules.search.query import SearchParams
from app.modules.search.service import SearchService

router = APIRouter(tags=["promotions"])


@router.get("/promotions/home", response_model=list[PromotionShelf])
async def home_shelves(session: SessionDep) -> list[PromotionShelf]:
    search = SearchService(session, get_client())
    shelves: list[PromotionShelf] = []
    for promo in await PromotionService(session).live_on_home():
        result = await search.search(
            SearchParams(
                only=promotion_filter(promo),
                in_stock=True,
                limit=promo.home_limit,
                with_facets=False,
            )
        )
        if result.items:  # an empty shelf would be a blank heading
            shelves.append(
                PromotionShelf(id=str(promo.id), title=promo.home_title or promo.name, items=result.items)
            )
    return shelves

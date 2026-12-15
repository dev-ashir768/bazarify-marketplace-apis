"""Product search (SRS 9). Registered before the products router so /products/search and
/products/suggest are not captured by /products/{id_or_slug}."""

from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.core.deps import OptionalUser, SessionDep, VisitorSession
from app.core.exceptions import AppError
from app.core.rate_limit import ip_rate_limit
from app.modules.search.client import get_client
from app.modules.search.query import MAX_WINDOW, Diversify, SearchParams, SearchSort
from app.modules.search.schemas import SearchResponse, SuggestResponse
from app.modules.search.service import SearchService
from app.modules.tracking.service import TrackingService

router = APIRouter(tags=["search"])


def _parse_attrs(values: list[str]) -> dict[str, list[str]]:
    """`attr=size:M&attr=size:L&attr=color:Red` -> {"size": ["M", "L"], "color": ["Red"]}."""
    out: dict[str, list[str]] = {}
    for item in values:
        name, sep, value = item.partition(":")
        if not sep or not name.strip() or not value.strip():
            raise AppError(f"Invalid attr filter '{item}', expected name:value")
        out.setdefault(name.strip().lower(), []).append(value.strip())
    return out


@router.get(
    "/products/search",
    response_model=SearchResponse,
    dependencies=[Depends(ip_rate_limit("search", limit=120, window_s=60))],
)
async def search_products(
    session: SessionDep,
    user: OptionalUser,
    session_id: VisitorSession,
    q: Annotated[str | None, Query(max_length=200)] = None,
    category: Annotated[str | None, Query(description="Category path; includes subcategories")] = None,
    store: Annotated[str | None, Query(description="Store slug (store page)")] = None,
    attr: Annotated[list[str], Query(description="name:value; repeat for multiple")] = [],  # noqa: B006
    min_price: Annotated[Decimal | None, Query(ge=0)] = None,
    max_price: Annotated[Decimal | None, Query(ge=0)] = None,
    in_stock: bool | None = None,
    sort: SearchSort = "relevance",
    diversify: Annotated[
        Diversify | None,
        Query(description="category: round-robin root categories (home Product Wise)"),
    ] = None,
    facets: bool = True,
    limit: Annotated[int, Query(ge=1, le=100)] = 24,
    offset: Annotated[int, Query(ge=0, le=MAX_WINDOW)] = 0,
) -> SearchResponse:
    if offset + limit > MAX_WINDOW:
        raise AppError(f"offset + limit must be <= {MAX_WINDOW}; narrow the search instead")
    params = SearchParams(
        q=(q or "").strip() or None,
        category=category,
        store=store,
        attrs=_parse_attrs(attr),
        min_price=min_price,
        max_price=max_price,
        in_stock=in_stock,
        sort=sort,
        limit=limit,
        offset=offset,
        with_facets=facets,
        diversify=diversify,
    )
    result = await SearchService(session, get_client()).search(params)
    if params.q or category or attr or store:  # plain browsing isn't a search
        filters = {
            k: v
            for k, v in {
                "category": category,
                "store": store,
                "attr": attr,
                "min_price": str(min_price) if min_price is not None else None,
                "max_price": str(max_price) if max_price is not None else None,
                "in_stock": in_stock,
                "sort": sort,
            }.items()
            if v not in (None, [], "")
        }
        search_id = await TrackingService(session).record_search(
            params.q, filters, result.total, user.id if user else None, session_id
        )
        result.search_id = str(search_id)
    return result


@router.get(
    "/products/suggest",
    response_model=SuggestResponse,
    dependencies=[Depends(ip_rate_limit("suggest", limit=300, window_s=60))],
)
async def suggest_products(
    session: SessionDep,
    q: Annotated[str, Query(min_length=1, max_length=100)],
    limit: Annotated[int, Query(ge=1, le=20)] = 8,
) -> SuggestResponse:
    return await SearchService(session, get_client()).suggest(q.strip(), limit)

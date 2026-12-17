"""Model registry: import every module's models so Alembic sees full metadata."""

from app.core.db import Base
from app.modules.analytics import models as analytics_models  # noqa: F401
from app.modules.audit import models as audit_models  # noqa: F401
from app.modules.catalog import models as catalog_models  # noqa: F401
from app.modules.content import models as content_models  # noqa: F401
from app.modules.images import models as images_models  # noqa: F401
from app.modules.menus import models as menus_models  # noqa: F401
from app.modules.notifications import models as notifications_models  # noqa: F401
from app.modules.orders import models as orders_models  # noqa: F401
from app.modules.pricing import models as pricing_models  # noqa: F401
from app.modules.promotions import models as promotions_models  # noqa: F401
from app.modules.providers import models as providers_models  # noqa: F401
from app.modules.ranking import models as ranking_models  # noqa: F401
from app.modules.recommendations import models as recommendations_models  # noqa: F401
from app.modules.reviews import models as reviews_models  # noqa: F401
from app.modules.sources import models as sources_models  # noqa: F401
from app.modules.storeorder import models as storeorder_models  # noqa: F401
from app.modules.stores import models as stores_models  # noqa: F401
from app.modules.system import models as system_models  # noqa: F401
from app.modules.tracking import models as tracking_models  # noqa: F401
from app.modules.users import models as users_models  # noqa: F401

__all__ = ["Base"]

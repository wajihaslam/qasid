"""API router registration.

Each entry is the dotted path of a module that defines ``router: fastapi.APIRouter``.
Add one line per feature, for example ``"app.api.routers.messages",``.
"""

ROUTER_MODULES: list[str] = [
    "app.api.routers.messages",
    "app.api.routers.providers",
    "app.api.routers.admin",
    "app.api.routers.templates",
]

"""Admin UI router registration.

Each entry is the dotted path of a module that defines ``router: fastapi.APIRouter``.
Add one line per feature, for example ``"app.admin.pages.templates",``.
"""

ROUTER_MODULES: list[str] = [
    "app.admin.pages.auth",
    "app.admin.pages.account",
    "app.admin.pages.dashboard",
    "app.admin.pages.templates",
    "app.admin.pages.messages",
    "app.admin.pages.providers",
    "app.admin.pages.preview",
]

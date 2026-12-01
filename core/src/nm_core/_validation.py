import re

SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
ROUTE = re.compile(r"(?:/[A-Za-z0-9_.-]+)+")


def service_slug(name: str) -> str:
    if not isinstance(name, str) or not SLUG.fullmatch(name):
        raise ValueError("service name must be a lowercase slug")
    return name


def service_route(route: str) -> str:
    if (
        not isinstance(route, str)
        or not ROUTE.fullmatch(route)
        or any(segment in {".", ".."} for segment in route.split("/"))
    ):
        raise ValueError(
            "route must be a literal absolute path; '/' is reserved for the dashboard"
        )
    return route

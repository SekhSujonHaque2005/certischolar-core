import inspect
import re
from pathlib import Path

import yaml
from django.urls import URLResolver, get_resolver

from apps.documents.official_sources import SOURCES


def referenced_nodes(node):
    if isinstance(node, dict):
        if "$ref" in node:
            yield node["$ref"]
        for value in node.values():
            yield from referenced_nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from referenced_nodes(item)


def mounted_operations(patterns, prefix=""):
    for pattern in patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            if route.startswith(("api/", "internal/")):
                yield from mounted_operations(pattern.url_patterns, route)
        elif route.startswith(("api/v1/", "internal/v1/")) or route in {"", "healthz", "readyz"}:
            view = pattern.callback
            while view:
                allowed = inspect.getclosurevars(view).nonlocals.get("request_method_list")
                if allowed:
                    break
                view = getattr(view, "__wrapped__", None)
            assert view, f"{route} lacks explicit HTTP method handling"
            path = "/" + re.sub(r"<\w+:(\w+)>", r"{\1}", route)
            for method in allowed:
                yield path, method.lower()


def test_core_openapi_covers_every_mounted_api_operation():
    path = Path(__file__).resolve().parents[2] / "contracts/openapi/v1/certischolar-api.yaml"
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    documented = {(route, method) for route, handlers in spec["paths"].items() for method in handlers}
    assert documented == set(mounted_operations(get_resolver().url_patterns))
    ids = [operation["operationId"] for handlers in spec["paths"].values() for operation in handlers.values()]
    assert len(ids) == len(set(ids))
    assert set(spec["components"]["schemas"]["DocumentSourceCode"]["enum"]) == SOURCES.keys()
    for reference in set(referenced_nodes(spec)):
        if reference.startswith("#/"):
            target = spec
            for part in reference[2:].split("/"):
                assert part in target, f"Unresolved OpenAPI reference {reference}"
                target = target[part]

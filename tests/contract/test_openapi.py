import json
from pathlib import Path

from ledgerflow.api.app import create_app


def test_openapi_snapshot_is_current():
    expected = json.loads(
        (Path(__file__).parents[2] / "contracts" / "openapi.json").read_text(encoding="utf-8-sig")
    )
    assert create_app().openapi() == expected


def test_error_envelope_has_a_safe_documented_example():
    schema = create_app().openapi()
    examples = schema["components"]["schemas"]["ErrorResponse"].get("examples", [])
    assert examples
    assert examples[0]["error"]["details"] == [{"field": "body.amount_minor", "code": "int_type"}]


def test_every_route_has_operation_id_response_model_and_error_envelope():
    schema = create_app().openapi()
    for path_item in schema["paths"].values():
        for method, operation in path_item.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            assert operation.get("operationId")
            success_code = next(
                code for code in ("200", "201", "202") if code in operation["responses"]
            )
            success = operation["responses"][success_code]
            if operation["operationId"] == "merchantEvents":
                assert "text/event-stream" in success.get("content", {})
                continue
            assert "application/json" in success.get("content", {})
            if not operation["operationId"].startswith("health"):
                assert "401" in operation["responses"]
            for code, response in operation["responses"].items():
                if (
                    code.startswith(("4", "5"))
                    and code != "503"
                    or code == "503"
                    and not operation["operationId"].startswith("health")
                ):
                    media = response.get("content", {}).get("application/json", {})
                    assert media.get("schema", {}).get("$ref", "").endswith("/ErrorResponse")


def test_every_route_that_reads_a_body_documents_it():
    app = create_app()
    schema = app.openapi()

    def reads_body(dependant) -> bool:
        return dependant.call.__name__.startswith("parse_") or any(
            map(reads_body, dependant.dependencies)
        )

    routes = [
        route
        for included in app.routes
        for route in getattr(getattr(included, "original_router", None), "routes", [])
        if reads_body(route.dependant)
    ]
    assert len(routes) >= 8
    for route in routes:
        (method,) = route.methods
        operation = schema["paths"][route.path][method.lower()]
        assert operation["requestBody"]["content"]["application/json"]["schema"]["properties"], (
            route.path
        )

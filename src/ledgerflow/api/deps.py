from collections.abc import Generator
from typing import Any, TypeVar

from fastapi import Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from ledgerflow.auth.keys import Principal, authenticate

T = TypeVar("T", bound=BaseModel)


def body_dependency(schema: type[T]):
    """Read and validate JSON after actor authorization has succeeded."""

    async def parse_body(request: Request) -> T:
        try:
            return schema.model_validate(await request.json())
        except ValidationError as exc:
            errors = [{**error, "loc": ("body", *error.get("loc", ()))} for error in exc.errors()]
            raise RequestValidationError(errors) from None
        except (ValueError, TypeError):
            raise HTTPException(422, detail="validation_error") from None

    parse_body.__name__ = f"parse_{schema.__name__}"
    return parse_body


def body_docs(schema: type[BaseModel]) -> dict[str, Any]:
    """OpenAPI description of a body that body_dependency reads itself."""
    content = {"application/json": {"schema": schema.model_json_schema()}}
    return {"requestBody": {"required": True, "content": content}}


def session_dep(request: Request) -> Generator[Session, None, None]:
    session = request.app.state.session_factory()
    try:
        yield session
    finally:
        session.close()


def principal_dep(request: Request, authorization: str | None = Header(default=None)) -> Principal:
    raw = authorization[7:] if authorization and authorization.startswith("Bearer ") else None
    with request.app.state.session_factory() as session:
        principal = authenticate(session, raw)
    if principal is None:
        raise HTTPException(status_code=401, detail="unauthorized")
    return principal


def require(principal: Principal, merchant_id: str, scope: str) -> None:
    if principal.merchant_id != merchant_id:
        raise HTTPException(status_code=404, detail="not_found")
    if scope not in principal.scopes:
        raise HTTPException(status_code=403, detail="forbidden")

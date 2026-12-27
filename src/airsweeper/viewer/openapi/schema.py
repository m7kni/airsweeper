"""Small constructors for the parts of OpenAPI that repeat across viewer routes."""

from __future__ import annotations

from typing import Any

type Schema = dict[str, Any]

S: Schema = {"type": "string"}
B: Schema = {"type": "boolean"}
I: Schema = {"type": "integer"}
N: Schema = {"type": "number"}
ANY: Schema = {}
T = S | {"format": "date-time", "description": "Include the UTC offset. Replies use UTC."}
UUID = S | {"format": "uuid"}
KEY = S | {"pattern": "^[0-9a-f]{32}([0-9a-f]{32})?$"}
REC = S | {"pattern": "^[0-9a-f]{32}$"}
BINARY = S | {"format": "binary"}
AFTER = S | {"description": "Opaque continuation for the same request. Stop at null."}
MARKER = S | {"description": "Keep the marker of the first page to count later arrivals."}
LIMIT = I | {"minimum": 1, "default": 50, "description": "At most 200 rows per page."}


def obj(*, optional: Schema | None = None, **fields: Schema) -> Schema:
    """Distinguish a field which may be absent from one whose value may be null."""
    return {
        "type": "object",
        "properties": fields | (optional or {}),
        "required": list(fields),
        "additionalProperties": False,
    }


def ref(name: str) -> Schema:
    return {"$ref": f"#/components/schemas/{name}"}


def arr(items: Schema) -> Schema:
    return {"type": "array", "items": items}


def either(*schemas: Schema) -> Schema:
    return {"anyOf": list(schemas)}


def nullable(schema: Schema) -> Schema:
    return either(schema, {"type": "null"})


def enum(*names: str) -> Schema:
    return S | {"enum": list(names)}


def required(schema: Schema) -> Schema:
    """A required query parameter. Object members use JSON Schema's own required list."""
    return schema | {"x-required": True}


PICKED = arr(obj(key=KEY | {"minLength": 64}, recording=REC)) | {"minItems": 1, "maxItems": 10000}
SEARCH = {
    "q": S | {"maxLength": 2000, "description": "Search text, combined with filter."},
    "zone": S | {"default": "Europe/London", "description": "Time zone for days in q."},
    "mode": enum("exact", "fuzzy") | {"default": "exact"},
    "filter": ref("Filter"),
}


def response(
    schema: Schema,
    media: str = "application/json",
    headers: Schema | None = None,
    description: str = "The result",
) -> Schema:
    return {
        "description": description,
        "content": {media: {"schema": schema}},
        **({"headers": headers} if headers else {}),
    }


def op(
    reply: Schema,
    *,
    query: Schema | None = None,
    body: Schema | None = None,
    status: int = 200,
    description: str = "",
    responses: Schema | None = None,
    headers: Schema | None = None,
    media: str = "application/json",
) -> Schema:
    """Describe what the handler reads and returns. The router supplies the path and summary."""
    parameters = []
    for name, spec in (query or {}).items():
        schema = spec.copy()
        parameter: Schema = {
            "name": name,
            "in": "query",
            "required": schema.pop("x-required", False),
        }
        if name == "filter" and schema.get("$ref") == ref("Filter")["$ref"]:
            parameter["content"] = {"application/json": {"schema": schema}}
        else:
            parameter["schema"] = schema
        parameters.append(parameter)
    result: Schema = {
        "parameters": parameters,
        "responses": {str(status): response(reply, media, headers), **(responses or {})},
    }
    if body is not None:
        result["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": body}},
        }
    if description:
        result["description"] = description
    return result


def file_ranges(operation: Schema) -> Schema:
    """Starlette serves both the description and export files, including multiple ranges."""
    whole = operation["responses"]["200"]
    whole.setdefault("headers", {}).update(
        {"Accept-Ranges": {"schema": enum("bytes")}, "ETag": {"schema": S}}
    )
    operation["parameters"].extend(
        {"in": "header", "name": name, "schema": S} for name in ("Range", "If-Range")
    )
    operation["responses"].update(
        {
            "206": {
                "description": "Requested byte ranges of the file.",
                "content": {
                    name: {"schema": BINARY} for name in (*whole["content"], "multipart/byteranges")
                },
            },
            "400": response(S, "text/plain", description="Malformed range."),
            "416": response(S, "text/plain", description="Range outside the file."),
        }
    )
    return operation

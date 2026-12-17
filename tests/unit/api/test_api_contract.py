"""The API contract: the committed OpenAPI document, its completeness, and the single error shape."""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from evalry.access import ScopedStore
from evalry.api import contract
from tests.helpers.api import Env

KEY = "AKIA" + "IOSFODNN7EXAMPLE"
DATASET = "/v1/projects/app/datasets/ds/versions/v1"
SUITE = "/v1/projects/app/suites/v1"
GOOD_ITEM = {
    "id": "a", "content": {"kind": "code_task", "prompt": "p"}, "split": "dev",
    "provenance": {"source": "s", "author": "a", "licence": "MIT", "created": "2026-12-01", "synthetic": True},
}  # fmt: skip


def suite_body(task_id: str) -> dict[str, Any]:
    return {"tasks": [{"id": task_id, "language": "python", "prompt": "p", "tests": "assert True"}]}


def operations(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [(m, p, o) for p, v in spec["paths"].items() for m, o in v.items()]


def test_the_committed_openapi_document_matches_the_code() -> None:
    committed = contract.SPEC_PATH.read_text()
    assert contract.render(contract.openapi_spec()) == committed, (
        "The API changed but schemas/openapi.json was not updated. If the change is intended, regenerate it with "
        "`uv run python -m evalry.api.contract > schemas/openapi.json` and review the diff: it is the public contract."
    )


def test_every_route_is_documented_and_no_entry_is_stale() -> None:
    # A route with no entry in contract.OPERATIONS makes the spec fail to build, naming the route; this is the other direction.
    spec_ids = {o["operationId"] for *_, o in operations(contract.openapi_spec())}
    assert spec_ids == {contract.operation_id(name) for name in contract.OPERATIONS}


def test_the_spec_describes_every_operation_in_one_consistent_way() -> None:
    spec = contract.openapi_spec()
    ops = operations(spec)
    tags = {t["name"] for t in contract.TAGS}
    assert len(ops) == len(contract.OPERATIONS) and {t["name"] for t in spec["tags"]} == tags
    assert len({o["operationId"] for *_, o in ops}) == len(ops)  # unique, readable ids for generated clients
    assert all(o["operationId"].isalnum() for *_, o in ops)
    assert all(o["tags"][0] in tags and o["summary"] for *_, o in ops)
    assert len({o["summary"] for *_, o in ops}) == len(ops)
    assert set(spec["components"]["securitySchemes"]) == {"bearerAuth"}
    schemas = spec["components"]["schemas"]
    assert {"Error", "Problem"} <= set(schemas) and not {"HTTPValidationError", "ValidationError"} & set(
        schemas
    )
    for method, path, op in ops:
        if path == "/healthz":
            assert "security" not in op and not {"401", "403", "404", "409", "422"} & set(op["responses"])
            continue
        assert op["security"] == [{"bearerAuth": []}], (method, path)
        assert {"401", "403"} <= set(op["responses"]), (method, path)
        assert ("404" in op["responses"]) == ("{project_id}" in path), (method, path)
        assert ("409" in op["responses"]) == (method != "get"), (method, path)
        for code in ("401", "403", "404", "409", "422"):
            if code in op["responses"]:
                ref = op["responses"][code]["content"]["application/json"]["schema"]["$ref"]
                assert ref == "#/components/schemas/Error", (method, path, code)


def test_schema_names_are_unique_and_old_list_types_are_gone() -> None:
    schemas = contract.openapi_spec()["components"]["schemas"]
    assert (
        "DatasetCoverage" in schemas and "Coverage" in schemas
    )  # the health report's and the dataset's, distinct
    assert "IdPage" in schemas and not {"VersionList", "SuiteVersions", "RunIds", "DatasetIds"} & set(schemas)
    assert not [k for k in schemas if "__" in k]  # FastAPI's module-qualified names mean a name collision


PAGED = {
    "listRuns", "listSuites", "listDatasets", "listDatasetVersions", "listDatasetItems", "getDatasetHistory",
    "listCalibrations", "listDisputes", "listIncidents", "listBaselines", "listWorkerKeys",
}  # fmt: skip
BOUNDED_ARRAYS = {
    "exportLabels"
}  # a labeling batch is capped at 1000 items, so this list cannot grow without limit


def test_every_list_is_paged_and_no_other_operation_returns_an_unbounded_array() -> None:
    spec = contract.openapi_spec()
    schemas = spec["components"]["schemas"]
    seen: set[str] = set()
    arrays: set[str] = set()
    for _, _, op in operations(spec):
        ok = next(k for k in op["responses"] if k.startswith("2"))
        body = op["responses"][ok].get("content", {}).get("application/json", {}).get("schema", {})
        if body.get("type") == "array":
            arrays.add(op["operationId"])
        params = {p["name"]: p for p in op.get("parameters", [])}
        if "cursor" in params:
            seen.add(op["operationId"])
            assert "limit" in params and "400" in op["responses"], op["operationId"]
            assert params["limit"]["schema"]["minimum"] == 1 and params["limit"]["schema"]["maximum"] == 200
            page = schemas[body["$ref"].split("/")[-1]]
            assert (
                set(page["properties"]) == {"items", "next_cursor"}
                and page["properties"]["items"]["type"] == "array"
            )
    assert seen == PAGED and arrays == BOUNDED_ARRAYS


def test_dataset_item_content_is_a_documented_union_of_typed_shapes() -> None:
    schemas = contract.openapi_spec()["components"]["schemas"]
    content = schemas["DatasetItem"]["properties"]["content"]
    assert content["discriminator"]["propertyName"] == "kind"
    assert set(content["discriminator"]["mapping"]) == {"code_task", "text_label", "custom"}
    for kind, name in (
        ("code_task", "CodeTaskContent"),
        ("text_label", "TextLabelContent"),
        ("custom", "CustomContent"),
    ):
        shape = schemas[name]
        assert shape["additionalProperties"] is False and "kind" in shape["required"], (
            kind
        )  # a typo is an error
        assert shape["properties"]["kind"]["const"] == kind
    assert {"prompt", "tests", "reference", "stub", "language"} <= set(
        schemas["CodeTaskContent"]["properties"]
    )
    assert (
        "summary" not in schemas["DatasetSummary"]["properties"]
        and "items" not in schemas["DatasetSummary"]["properties"]
    )


def test_idempotent_puts_document_their_200() -> None:
    paths = contract.openapi_spec()["paths"]
    for path in (
        "/v1/projects/{project_id}/suites/{version}",
        "/v1/projects/{project_id}/datasets/{dataset_id}/versions/{version}",
    ):
        assert {"200", "201"} <= set(paths[path]["put"]["responses"])


def test_the_spec_is_served_without_authentication_and_is_the_same_document(env: Env) -> None:
    r = env.client.get("/openapi.json")
    assert r.status_code == 200 and r.json() == contract.openapi_spec()


# -- one error shape ------------------------------------------------------------------------------------------------------


def assert_error_shape(r: Any) -> dict[str, Any]:
    body = r.json()
    assert set(body) <= {"error", "problems"} and isinstance(body["error"], str) and body["error"], r.text
    return body  # type: ignore[no-any-return]


def test_every_kind_of_error_has_the_same_shape(env: Env) -> None:
    env.setup_project()
    c = env.client
    author, viewer = env.h("acme-author"), env.h("acme-viewer")
    assert c.put(SUITE, json=suite_body("a"), headers=author).status_code == 201
    cases = {
        401: c.get("/v1/projects/app/runs"),
        403: c.put(DATASET, json={"items": [GOOD_ITEM]}, headers=viewer),
        404: c.get("/v1/no/such/endpoint", headers=viewer),
        405: c.delete("/healthz"),
        409: c.put(SUITE, json=suite_body("b"), headers=author),
        422: c.put(DATASET, json={"items": []}, headers=author),
    }
    for status, r in cases.items():
        assert r.status_code == status, (status, r.status_code, r.text)
        assert_error_shape(r)
        assert r.headers.get("X-Request-ID"), status
    assert cases[422].json()["problems"]


def test_a_validation_error_names_the_field_but_never_the_submitted_value(env: Env) -> None:
    env.setup_project()
    author = env.h("acme-author")
    no_provenance = {"id": "a", "content": {"kind": "code_task", "prompt": f"key {KEY}"}, "split": "dev"}
    r = env.client.put(DATASET, json={"items": [no_provenance]}, headers=author)
    body = assert_error_shape(r)
    assert r.status_code == 422 and KEY not in r.text
    assert {"field": "body.items.0.provenance", "message": "Field required"} in body["problems"]
    extra = {**GOOD_ITEM, "content": {"kind": "code_task", "prompt": f"key {KEY}"}, "unexpected": KEY}
    r2 = env.client.put(DATASET, json={"items": [extra]}, headers=author)
    assert r2.status_code == 422 and KEY not in r2.text


def test_an_unexpected_failure_is_a_generic_json_500_that_leaks_nothing(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env.setup_project()

    def boom(self: ScopedStore, project_id: str) -> list[str]:
        raise RuntimeError(f"internal detail {KEY}")

    monkeypatch.setattr(ScopedStore, "list_datasets", boom)
    r = TestClient(env.app, raise_server_exceptions=False).get(
        "/v1/projects/app/datasets", headers=env.h("acme-viewer")
    )
    body = assert_error_shape(r)
    assert r.status_code == 500 and KEY not in r.text and "internal detail" not in r.text
    assert "try again" in body["error"].lower()

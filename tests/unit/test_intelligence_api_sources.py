"""GraphQL, OpenAPI violations and imported collections."""

import json
import sys
from pathlib import Path

import jsonschema
import pytest
from omniqa.core.errors import Invalid
from omniqa.modules.scenarios.api_auth import api_auth
from omniqa.modules.scenarios.collections import read
from omniqa.modules.scenarios.generators import Facts, generate
from omniqa.modules.scenarios.openapi import openapi_scenarios
from omniqa.modules.scenarios.violations import cases, core, query_cases
from omniqa_contracts.discovery import DiscoveryBundle

sys.path.insert(0, str(Path(__file__).parent))
from intelligence_fixtures import OPENAPI, discovery  # noqa: E402

BODY = {"type": "object", "required": ["title", "size", "tags", "owner"], "additionalProperties": False, "properties": {
    "title": {"type": "string", "minLength": 2, "maxLength": 20}, "size": {"type": "integer", "minimum": 1, "exclusiveMaximum": 10},
    "kind": {"enum": ["a", "b"], "type": "string"}, "code": {"type": "string", "pattern": "^[A-Z]{3}$"},
    "note": {"type": ["string", "null"]}, "tags": {"type": "array", "minItems": 1, "maxItems": 3, "items": {"type": "string"}},
    "owner": {"type": "object", "required": ["email"], "properties": {"email": {"type": "string", "format": "email"}}}}}
GOOD = {"title": "Box", "size": 2, "kind": "a", "code": "ABC", "note": "x", "tags": ["t"], "owner": {"email": "a@example.com"}}


def test_every_violation_breaks_the_schema_and_every_limit_keeps_it():
    check = jsonschema.Draft202012Validator(BODY, format_checker=jsonschema.FormatChecker(["email"]))
    assert check.is_valid(GOOD)
    found = cases(BODY, GOOD, limit=500)
    for c in found:
        assert check.is_valid(c.body) == (c.accepted or c.only_no_crash), c.key
    keys = {c.key for c in found}
    assert {"missing_title", "missing_owner.email", "type_size", "min_size", "max_size", "short_title", "long_title", "enum_kind", "pattern_code",
            "few_tags", "many_tags", "email_owner.email", "accepts_min_size", "accepts_long_title", "null_title", "huge_note"} <= keys
    assert "null_note" not in keys and "accepts_max_size" not in keys
    assert GOOD == json.loads(json.dumps(GOOD)) and len(cases(BODY, GOOD, limit=5)) == 5


def test_a_limit_is_compared_with_its_neighbour():
    schema = {"type": "object", "properties": {"amount": {"type": "integer", "minimum": 1, "maximum": 50},
                                               "shelf_id": {"type": "integer", "minimum": 1, "maximum": 50}, "name": {"type": "string"}}}
    found = {c.key: c for c in cases(schema, {"amount": 5, "shelf_id": 1, "name": "x"}, limit=100)}
    assert (found["accepts_max_amount"].body["amount"], found["accepts_max_amount"].inside["amount"]) == (50, 49)
    assert (found["accepts_min_amount"].body["amount"], found["accepts_min_amount"].inside["amount"]) == (1, 2)
    # Another record has to exist, so a refusal says nothing about the limit. Above the limit it is still tried.
    assert "accepts_max_shelf_id" not in found and "max_shelf_id" in found


def test_uncertain_schemas_break_nothing():
    either = {"properties": {"x": {"anyOf": [{"type": "string"}, {"type": "integer"}]}}}
    assert cases(either, {"x": "1"}) == [] and cases({}, {"x": 1}) == [] and cases(BODY, ["no object"]) == []
    assert core({"allOf": [{"required": ["a"], "properties": {"a": {}}}, {"properties": {"b": {}}}]})[0]["required"] == ["a"]


def test_text_is_never_a_wrong_type_in_a_query():
    assert [c for c, *_ in query_cases("q", {"type": "string"}, False)] == []
    assert {c for c, *_ in query_cases("page", {"type": "integer", "minimum": 1}, True)} == {"missing", "type", "min"}


def test_swagger_2_is_understood():
    doc = {"swagger": "2.0", "basePath": "/v2", "definitions": {"Box": BODY}, "paths": {"/boxes": {"post": {
        "parameters": [{"in": "body", "name": "body", "schema": {"$ref": "#/definitions/Box"}}],
        "responses": {"201": {"schema": {"$ref": "#/definitions/Box"}}}}}}}
    specs = generate(discovery(openapi=doc))
    made = [s for s in specs if s.key.startswith("api.POST /v2/boxes") or s.key.startswith("api.POST /boxes")]
    assert any(s.key.endswith("missing_title") for s in made) and any(s.key.endswith(".contract") for s in made)
    assert all(s.steps[0].do.url == "/v2/boxes" for s in made)


def test_undocumented_methods_never_include_delete():
    wrong = [s for s in generate(discovery(openapi=OPENAPI)) if s.key.endswith(".wrong_method")]
    assert wrong and all(s.steps[0].do.method != "DELETE" for s in wrong)
    assert {a.oracle for s in wrong for a in s.steps[0].assertions if a.kind == "http_status"} == {"heuristic"}


def named(kind, name):
    return {"kind": kind, "name": name, "ofType": None}


def must(t):
    return {"kind": "NON_NULL", "name": None, "ofType": t}


def arg(name, t):
    return {"name": name, "defaultValue": None, "type": t}


GRAPHQL = {"queryType": {"name": "Query"}, "mutationType": {"name": "Mutation"}, "types": [
    {"kind": "SCALAR", "name": "String"}, {"kind": "SCALAR", "name": "Int"}, {"kind": "SCALAR", "name": "ID"},
    {"kind": "OBJECT", "name": "Box", "fields": [{"name": "id", "args": [], "type": must(named("SCALAR", "ID"))},
                                                 {"name": "title", "args": [], "type": named("SCALAR", "String")}]},
    {"kind": "INPUT_OBJECT", "name": "BoxInput", "inputFields": [arg("title", must(named("SCALAR", "String")))]},
    {"kind": "OBJECT", "name": "Query", "fields": [
        {"name": "myBoxes", "args": [arg("first", named("SCALAR", "Int"))], "type": {"kind": "LIST", "name": None, "ofType": named("OBJECT", "Box")}},
        {"name": "box", "args": [arg("id", must(named("SCALAR", "ID")))], "type": named("OBJECT", "Box")}]},
    {"kind": "OBJECT", "name": "Mutation", "fields": [
        {"name": "createBox", "args": [arg("input", must(named("INPUT_OBJECT", "BoxInput")))], "type": named("OBJECT", "Box")},
        {"name": "deleteBox", "args": [arg("id", must(named("SCALAR", "ID")))], "type": named("OBJECT", "Box")}]}]}


def test_graphql_scenarios():
    specs = {s.key.removeprefix("graphql."): s for s in generate(discovery(graphql=GRAPHQL, graphql_url="/graphql")) if s.key.startswith("graphql.")}
    text = {k: s.steps[0].do.json_body["query"] for k, s in specs.items()}
    assert text["myBoxes.valid"] == "query { myBoxes { id title } }"
    assert text["createBox.valid"].startswith("mutation { createBox(input: { title: \"Omniqa ")
    assert text["box.missing_id"] == "query { box { id title } }" and text["myBoxes.type_first"] == 'query { myBoxes(first: "text") { id title } }'
    assert "box.valid" not in specs and "deleteBox.valid" not in specs  # no known id
    assert specs["deleteBox.missing_id"].destructive and specs["createBox.valid"].mutates_state
    guest = specs["myBoxes.anonymous"]
    assert guest.user_role is None and {a.oracle for a in guest.steps[0].assertions if a.kind == "json_path"} == {"heuristic"}


def test_without_a_schema_there_are_no_graphql_scenarios():
    assert not [s for s in generate(discovery(graphql_url="/graphql")) if s.key.startswith("graphql.")]


def postman(*items, **kw):
    return {"info": {"schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"}, "item": list(items), **kw}


def run(document, role="member", form="auto", **variables):
    return read(document, form=form, hosts={"shop.example.com": True, "api.example.com": False}, role=role, variables=variables)


def test_postman_collection():
    made = run(postman({"name": "Boxes", "item": [
        {"name": "New", "event": [{"listen": "test", "script": {"exec": ["pm.response.to.have.status(201);"]}}],
         "request": {"method": "POST", "url": {"raw": "{{baseUrl}}/boxes/:id?x=1&api_key=abc", "variable": [{"key": "id", "value": "7"}],
                                                "query": [{"key": "x", "value": "1"}, {"key": "api_key", "value": "abc"}]},
                     "header": [{"key": "Authorization", "value": "Bearer hush-hush"}], "body": {"mode": "raw", "raw": '{"title": "Box"}'}}}]},
        {"name": "Other", "request": "https://api.example.com/things"}, auth={"type": "noauth"}), baseUrl="https://shop.example.com/api")
    assert not made.skipped
    one, two = (s.steps[0] for s in made.specs)
    assert (one.do.method, one.do.url, one.do.query, one.do.json_body, one.do.auth_role) == ("POST", "/api/boxes/7", {"x": "1"}, {"title": "Box"}, "member")
    assert [(a.oracle, a.one_of) for a in one.assertions if a.kind == "http_status"] == [("specified", [201])]
    assert two.do.url == "https://api.example.com/things" and two.do.auth_role is None and len(two.assertions) == 1
    assert "hush" not in "".join(s.model_dump_json() for s in made.specs)
    assert made.endpoints == {"POST /api/boxes/{}", "GET /things"}


@pytest.mark.parametrize(("item", "why"), [
    ({"url": "https://evil.example/x"}, "not an allowed host"),
    ({"url": "{{baseUrl}}/x"}, "variable baseUrl has no value"),
    ({"url": "https://shop.example.com/login", "method": "POST"}, "Sign-in requests"),
    ({"url": "https://shop.example.com/x", "method": "POST", "body": {"mode": "raw", "raw": '{"user": {"password": "p"}}'}}, "password"),
    ({"url": "https://shop.example.com/x", "method": "POST", "body": {"mode": "formdata", "formdata": []}}, "multipart"),
    ({"url": "https://a:b@shop.example.com/x"}, "username"),
    ({"url": "https://shop.example.com/x", "method": "POST", "body": {"mode": "raw", "raw": '{"id": "{{lastId}}"}'}}, "lastId has no value"),
])
def test_what_cannot_be_imported_is_listed_with_a_reason(item, why):
    made = run(postman({"name": "It", "request": {"method": "GET", **item}}))
    assert not made.specs and why in made.skipped[0][1]


def test_a_signed_in_request_needs_a_role():
    made = run(postman({"name": "It", "request": {"url": "https://shop.example.com/x"}}, auth={"type": "bearer"}), role=None)
    assert "Choose a role" in made.skipped[0][1]


def entry(url, status=200, mime="application/json", method="GET", **kw):
    return {"request": {"method": method, "url": url, "headers": [{"name": "Cookie", "value": "sid=topsecret"}], **kw},
            "response": {"status": status, "content": {"mimeType": mime}}}


def test_har_recording():
    made = run({"log": {"entries": [
        entry("https://shop.example.com/api/boxes?page=1"), entry("https://shop.example.com/api/boxes?page=1"),
        entry("https://shop.example.com/", mime="text/html"), entry("https://shop.example.com/a.js"),
        entry("https://shop.example.com/api/aborted", status=0), entry("https://shop.example.com/api/down", status=503),
        entry("https://shop.example.com/api/boxes/1", method="DELETE", status=204), "rubbish"]}})
    assert len(made.specs) == 3 and len(made.skipped) == 5
    first, down, gone = made.specs
    assert first.steps[0].do.query == {"page": "1"} and {a.oracle for a in first.steps[0].assertions if a.kind == "http_status"} == {"heuristic"}
    assert [a.kind for a in down.steps[0].assertions] == ["no_server_error"]
    assert gone.destructive and "topsecret" not in "".join(s.model_dump_json() for s in made.specs)


def test_other_files_are_refused():
    for document, form in (({}, "auto"), ({"log": {}}, "har"), ({"item": 3}, "postman")):
        with pytest.raises(Invalid):
            run(document, form=form)


def test_a_document_that_does_not_mention_security_is_not_public():
    ok = {"responses": {"200": {"content": {"application/json": {"schema": {"type": "object"}}}}}}
    token = {"requestBody": {"content": {"application/json": {"schema": {"type": "object", "required": ["email", "password"], "properties": {
        "email": {"type": "string"}, "password": {"type": "string"}}}}}}, "responses": {"200": {"content": {"application/json": {
            "schema": {"type": "object", "properties": {"access_token": {"type": "string"}}}}}}}}

    def scenarios(doc, roles=("staff",)):
        bundle = DiscoveryBundle(base_url="https://a.test", login_ok=dict.fromkeys(roles, True), openapi={"openapi": "3.1.0", **doc})
        return bundle, {s.key: s for s in openapi_scenarios(Facts(bundle))}

    paths = {"/items": {"get": ok}, "/token": {"post": token}}
    bundle, silent = scenarios({"paths": paths})
    assert silent["api.GET /items.contract"].steps[0].do.auth_role == "staff"
    assert "api.GET /items.anonymous" not in silent  # nobody said that it must refuse strangers
    found = api_auth(bundle)
    assert (found.token_url, found.username_field, found.token_path) == ("/token", "email", "access_token")
    # One operation that states its security makes the silence of the others mean public.
    _, stated = scenarios({"paths": {**paths, "/me": {"get": {**ok, "security": [{"bearer": []}]}}}})
    assert stated["api.GET /items.contract"].steps[0].do.auth_role is None
    assert stated["api.GET /me.contract"].steps[0].do.auth_role == "staff"
    _, nobody = scenarios({"paths": paths}, roles=())
    assert nobody["api.GET /items.contract"].steps[0].do.auth_role is None

"""issue_search.coerce(): raw model JSON → only filters the Issues table can show."""
import asyncio
import json

from prospector_app.backend import issue_search


def test_passes_known_fields():
    spec = issue_search.coerce({
        "state": "closed", "disposition": "none", "fix_status": "needs-you",
        "maintainer": True, "author_return": True, "labels": " bug ",
        "pain": {"op": ">", "value": 0.5}, "repro_grade": ["B", "A"]})
    assert spec == {"state": "closed", "disposition": "none", "fix_status": "needs-you",
                    "maintainer": True, "author_return": True, "labels": "bug",
                    "pain": {"op": ">", "value": 0.5}, "repro_grade": ["A", "B"]}


def test_drops_what_the_table_cannot_show():
    spec = issue_search.coerce({
        "nonsense": 1, "state": "merged", "disposition": "merge", "fix_status": "queued",
        "maintainer": False, "dups": {"op": ">=", "value": 2}, "linked_prs": {"op": ">", "value": "two"},
        "repro_grade": ["Z"], "q": "  ", "author": 5})
    assert spec == {}


def test_single_grade_becomes_a_list():
    assert issue_search.coerce({"repro_grade": "C"}) == {"repro_grade": ["C"]}


def test_non_dict_input_is_empty_spec():
    assert issue_search.coerce("not json") == {}
    assert issue_search.coerce(None) == {}


def test_search_agent_uses_tool_free_classifier(monkeypatch):
    captured = {}

    class Process:
        async def communicate(self):
            return json.dumps({"result": '```json\n{"labels": "bug"}\n```'}).encode(), b""

    async def spawn(cmd, **kwargs):
        captured["cmd"] = cmd
        return Process()

    monkeypatch.setattr(issue_search.claude_backend.subproc, "spawn", spawn)
    monkeypatch.setattr(issue_search.claude_backend, "classifier_flags", lambda: ["CLASSIFIER-ONLY"])
    assert asyncio.run(issue_search.search_to_spec("bugs")) == {"labels": "bug"}
    assert "CLASSIFIER-ONLY" in captured["cmd"]


def test_search_route(monkeypatch):
    from fastapi.testclient import TestClient
    from prospector_app.backend import app as appmod

    async def fake(query):
        return {"disposition": "request-repro"}
    monkeypatch.setattr(appmod.issue_search, "search_to_spec", fake)
    r = TestClient(appmod.app).post("/api/issues/search", json={"query": "needs repro"})
    assert r.status_code == 200 and r.json()["spec"] == {"disposition": "request-repro"}

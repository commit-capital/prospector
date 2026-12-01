"""deep_search: coercion is pure + safe; stream judges, caches, and reports
progress. The agent subprocess (_judge_batch) is stubbed so tests are offline."""
import asyncio
import json
import time

from prospector_app.backend import deep_search
from pipeline import model
from pipeline.testsupport import greptile_entry


def _collect(query, prs, subject=deep_search.PRS):
    async def go():
        return [e async for e in deep_search.stream(subject, query, prs)]
    return asyncio.run(go())


def test_coerce_keeps_only_valid_candidate_prs():
    text = ('[{"number": 1, "match": true, "reason": "hits the limiter"},'
            ' {"number": 999, "match": true, "reason": "hallucinated"},'
            ' {"number": 2, "match": false, "reason": "unrelated"}]')
    out = deep_search.coerce_judgments(text, {1, 2})
    assert out[1] == {"match": True, "reason": "hits the limiter"}
    assert out[2]["match"] is False
    assert 999 not in out                      # not in the batch → dropped


def test_coerce_handles_garbage_and_bad_shapes():
    assert deep_search.coerce_judgments("not json at all", {1}) == {}
    assert deep_search.coerce_judgments('[{"number": "x"}, 5, {"nope": 1}]', {1}) == {}
    # bool is not a valid pr even though isinstance(True, int)
    assert deep_search.coerce_judgments('[{"number": true, "match": true}]', {1}) == {}


def test_coerce_truncates_reason():
    text = json.dumps([{"number": 1, "match": True, "reason": "z" * 500}])
    assert len(deep_search.coerce_judgments(text, {1})[1]["reason"]) == deep_search._REASON_BUDGET


def test_judge_agent_uses_tool_free_classifier(monkeypatch):
    captured = {}

    class Process:
        async def communicate(self):
            result = '[{"number": 1, "match": true, "reason": "matches"}]'
            return json.dumps({"result": result}).encode(), b""

    async def spawn(cmd, **kwargs):
        captured["cmd"] = cmd
        return Process()

    monkeypatch.setattr(deep_search.claude_backend.subproc, "spawn", spawn)
    monkeypatch.setattr(deep_search.claude_backend, "classifier_flags",
                        lambda: ["CLASSIFIER-ONLY"])

    async def judge():
        return await deep_search._judge_batch(
            "pull requests", "matches", [{"number": 1}], asyncio.Semaphore(1))

    assert asyncio.run(judge())[1]["match"] is True
    assert "CLASSIFIER-ONLY" in captured["cmd"]
    assert "--append-system-prompt" not in captured["cmd"]


def test_compact_record_shape(monkeypatch):
    monkeypatch.setattr(deep_search.testpaths, "cached_diff_text", lambda rec, c: None)
    rec = {"pr": 7, "meta": {"title": "Fix X", "body": "B" * 1000, "head_sha": "h"},
           "signals": {"ci": "passing",
                       "diffstat": {"additions": 10, "deletions": 2, "changed_files": 1}},
           "reviews": {"greptile": greptile_entry(4, "h"), "against_head_sha": "h"},
           "summary": {"one_liner": "fixes x", "mechanism": "does y"},
           "analysis": {"disposition": "merge"}}
    r = deep_search.compact_record(model.Pr(None, rec), "B" * 1000)
    assert r["number"] == 7 and r["title"] == "Fix X" and r["reviews"] == {"greptile": "Greptile 4/5"}
    assert len(r["description"]) == deep_search._BODY_BUDGET
    assert r["files"] == [] and r["disposition"] == "request-changes"  # greptile 4 < bar → derived


def test_compact_record_without_body_has_empty_description(monkeypatch):
    # The cached record carries no body; with none hydrated, description is empty.
    monkeypatch.setattr(deep_search.testpaths, "cached_diff_text", lambda rec, c: None)
    rec = {"pr": 7, "meta": {"title": "Fix X", "body": "B" * 1000}}
    r = deep_search.compact_record(model.Pr(None, rec))
    assert r["description"] == ""


def _fake_store():
    return {n: model.Pr(None, {"pr": n, "meta": {"head_sha": sha, "title": f"t{n}"}})
            for n, sha in [(1, "a"), (2, "b"), (3, "c")]}


def test_stream_judges_caches_and_reports_progress(monkeypatch, tmp_path):
    monkeypatch.setattr(deep_search, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(deep_search.data, "prs", _fake_store)
    monkeypatch.setattr(deep_search.data, "pr_bodies", lambda ns: {})
    monkeypatch.setattr(deep_search.testpaths, "cached_diff_text", lambda rec, c: None)
    calls = {"n": 0}

    async def fake_judge(noun, query, records, sem):
        calls["n"] += 1
        return {r["number"]: {"match": r["number"] % 2 == 1, "reason": f"r{r['number']}"}
                for r in records}
    monkeypatch.setattr(deep_search, "_judge_batch", fake_judge)

    events = _collect("works around the limiter", [1, 2, 3])
    result = next(e for e in events if e["type"] == "result")
    assert {m["number"] for m in result["matches"]} == {1, 3}        # odd PRs match
    assert result["total"] == 3 and result["judged"] == 3 and result["from_cache"] == 0
    assert calls["n"] == 1                                       # one batch
    assert [e for e in events if e["type"] == "progress"][-1] == {"type": "progress", "done": 3, "total": 3}

    # second run over the same set: all verdicts cached, agent not called again
    calls["n"] = 0
    result2 = next(e for e in _collect("works around the limiter", [1, 2, 3]) if e["type"] == "result")
    assert {m["number"] for m in result2["matches"]} == {1, 3}
    assert result2["from_cache"] == 3 and calls["n"] == 0


def test_stream_empty_query_short_circuits(monkeypatch):
    monkeypatch.setattr(deep_search.data, "prs", _fake_store)
    events = _collect("", [1, 2])
    assert events[-1]["type"] == "result" and events[-1]["matches"] == []


def test_stream_caps_candidate_set(monkeypatch, tmp_path):
    monkeypatch.setattr(deep_search, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(deep_search, "MAX_CANDIDATES", 2)
    monkeypatch.setattr(deep_search.data, "prs", _fake_store)
    monkeypatch.setattr(deep_search.data, "pr_bodies", lambda ns: {})
    monkeypatch.setattr(deep_search.testpaths, "cached_diff_text", lambda rec, c: None)

    async def fake_judge(noun, query, records, sem):
        return {r["number"]: {"match": True, "reason": "ok"} for r in records}
    monkeypatch.setattr(deep_search, "_judge_batch", fake_judge)

    result = next(e for e in _collect("anything", [1, 2, 3]) if e["type"] == "result")
    assert result["capped"] is True and result["total"] == 2   # only first 2 judged


def test_deep_search_route_streams_result(monkeypatch):
    from fastapi.testclient import TestClient
    from prospector_app.backend import app as appmod

    async def fake_stream(subject, query, prs):
        assert subject is deep_search.PRS
        yield {"type": "progress", "done": 0, "total": 1}
        yield {"type": "result", "matches": [{"number": prs[0], "reason": "ok"}],
               "total": 1, "capped": False}
    monkeypatch.setattr(appmod.deep_search, "stream", fake_stream)
    c = TestClient(appmod.app)
    r = c.post("/api/prs/deep-search", json={"query": "x", "prs": [42]})
    assert r.status_code == 200
    assert "event: result" in r.text and '"number": 42' in r.text


def test_stream_store_reads_leave_the_event_loop_free(monkeypatch, tmp_path):
    def slow(value):
        def read(*_):
            time.sleep(0.2)
            return value
        return read
    monkeypatch.setattr(deep_search, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(deep_search.data, "prs", slow(_fake_store()))
    monkeypatch.setattr(deep_search.data, "pr_bodies", slow({}))
    monkeypatch.setattr(deep_search.testpaths, "cached_diff_text", lambda rec, c: None)

    async def fake_judge(noun, query, records, sem):
        return {}
    monkeypatch.setattr(deep_search, "_judge_batch", fake_judge)

    async def go() -> int:
        ticks = 0

        async def tick() -> None:
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1
        ticker = asyncio.create_task(tick())
        [e async for e in deep_search.stream(deep_search.PRS, "anything", [1, 2, 3])]
        ticker.cancel()
        return ticks

    assert asyncio.run(go()) >= 10


def _fake_issues(content_time="t1", title="i", labels=()):
    from issue_triage.issue_model import Issue
    return {n: Issue(None, {"issue": n, "meta": {"title": f"{title}{n}", "body": "B" * 1000, "labels": list(labels),
                                                 "updated_at": "u", "content_updated_at": content_time}})
            for n in (1, 2)}


def test_issue_stream_judges_by_fact_sheet_in_its_own_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(deep_search, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(deep_search.issue_data, "issues", _fake_issues)
    seen = []

    async def fake_judge(noun, query, records, sem):
        seen.append(noun)
        return {r["number"]: {"match": r["number"] == 2, "reason": "ok"} for r in records}
    monkeypatch.setattr(deep_search, "_judge_batch", fake_judge)

    result = _collect("flaky login", [1, 2, 99], deep_search.ISSUES)[-1]
    assert [m["number"] for m in result["matches"]] == [2] and result["total"] == 2
    assert seen == ["issues"] and (tmp_path / "issue").is_dir()
    assert not list(tmp_path.glob("*.json"))                     # PR cache untouched

    # An unchanged issue is reused; a label change the judge would see re-judges
    # it even though the issue's content time did not move.
    assert _collect("flaky login", [1, 2], deep_search.ISSUES)[-1]["from_cache"] == 2
    monkeypatch.setattr(deep_search.issue_data, "issues", lambda: _fake_issues(labels=["bug"]))
    assert _collect("flaky login", [1, 2], deep_search.ISSUES)[-1]["judged"] == 2


def test_issue_deep_search_route_uses_the_issue_subject(monkeypatch):
    from fastapi.testclient import TestClient
    from prospector_app.backend import app as appmod

    async def fake_stream(subject, query, numbers):
        assert subject is deep_search.ISSUES and numbers == [7]
        yield {"type": "result", "matches": [{"number": 7, "reason": "ok"}],
               "total": 1, "capped": False}
    monkeypatch.setattr(appmod.deep_search, "stream", fake_stream)
    r = TestClient(appmod.app).post("/api/issues/deep-search", json={"query": "x", "issues": [7]})
    assert r.status_code == 200 and '"number": 7' in r.text


def test_rejudging_drops_a_subjects_older_verdicts(monkeypatch, tmp_path):
    monkeypatch.setattr(deep_search, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(deep_search.issue_data, "issues", _fake_issues)

    async def fake_judge(noun, query, records, sem):
        return {r["number"]: {"match": True, "reason": "ok"} for r in records}
    monkeypatch.setattr(deep_search, "_judge_batch", fake_judge)

    _collect("q", [1, 2], deep_search.ISSUES)
    monkeypatch.setattr(deep_search.issue_data, "issues", lambda: _fake_issues("t2", title="changed"))
    _collect("q", [1, 2], deep_search.ISSUES)
    assert len(deep_search._load_cache("issue", "q")) == 2

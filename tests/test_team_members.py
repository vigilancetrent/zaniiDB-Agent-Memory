import pytest
from fastapi.testclient import TestClient

from zanii_memory.gateway import create_app

ALICE = "alice-key-0123456789"
BOB = "bob-key-0123456789ab"


def h(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
def team_cfg(cfg):
    return cfg.model_copy(update={"gateway_members": f"alice:{ALICE},bob:{BOB}", "team_write_review": False})


def contents(resp):
    return [r["content"] for r in resp.json()["results"]]


def test_personal_memories_are_isolated_and_team_memories_are_shared(team_cfg):
    with TestClient(create_app(team_cfg)) as client:
        assert client.post("/seed", headers=h(ALICE), json={"memories": [
            {"content": "Alice prefers dark roast coffee", "type": "persona"},
            {"content": "Team deploys happen on Tuesdays", "type": "instruction", "scope": "team"},
        ]}).json() == {"inserted": 2}

        assert contents(client.post("/search/memories", headers=h(BOB), json={"query": "coffee"})) == []
        assert contents(client.post("/search/memories", headers=h(ALICE), json={"query": "coffee"})) == [
            "Alice prefers dark roast coffee"
        ]
        assert "Team deploys happen on Tuesdays" in contents(
            client.post("/search/memories", headers=h(BOB), json={"query": "deploys tuesdays"})
        )
        recall = client.post("/recall", headers=h(BOB), json={"query": "anything", "session_key": "b1"}).json()
        assert "Team deploys happen on Tuesdays" in recall["context"]
        assert "coffee" not in recall["context"] + recall["prepend_context"]

        client.post("/capture", headers=h(ALICE), json={"session_key": "a1", "messages": [
            {"role": "user", "content": "my secret project is bluebird"}]})
        assert client.post("/search/conversations", headers=h(BOB), json={"query": "bluebird"}).json()["results"] == []
        assert client.post("/export", headers=h(BOB)).json() != client.post("/export", headers=h(ALICE)).json()


def test_member_mode_rejects_unknown_and_legacy_keys(team_cfg):
    cfg = team_cfg.model_copy(update={"gateway_api_key": "legacy-key-0123456789"})
    with TestClient(create_app(cfg)) as client:
        assert client.post("/search/memories", json={"query": "x"}).status_code == 401
        assert client.post("/search/memories", headers=h("legacy-key-0123456789"), json={"query": "x"}).status_code == 401
        health = client.get("/health").json()
        assert health["status"] == "ok" and "l1_memories" not in health


@pytest.mark.parametrize("value", ["team:" + ALICE, "Alice:" + ALICE, "alice:short", f"a:{ALICE},b:{ALICE}", "nokey"])
def test_rejects_bad_member_config(cfg, value):
    with pytest.raises(ValueError):
        assert cfg.model_copy(update={"gateway_members": value}).member_keys is None


def test_members_require_sqlite(team_cfg):
    with pytest.raises(ValueError):
        create_app(team_cfg.model_copy(update={"database_url": "postgresql://x/y"}))


def test_import_accepts_rows_without_id(cfg):
    with TestClient(create_app(cfg)) as client:
        exported = client.post("/export").json()
        exported["l1_records"] = [{"content": "Imported fact without an id", "type": "persona"}]
        resp = client.post("/import", json=exported)
        assert resp.status_code == 200, resp.text

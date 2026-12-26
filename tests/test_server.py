import pytest
from fastapi.testclient import TestClient

from docarchive.ingest.scanner import scan_root
from docarchive.server.app import create_app
from docarchive.server.opener import obsidian_uri

from conftest import make_pptx


class FakeOpener:
    def __init__(self):
        self.calls = []

    def open_file(self, p):
        if not p.exists():
            raise FileNotFoundError(p)
        self.calls.append(("file", str(p)))

    def reveal_in_folder(self, p):
        self.calls.append(("folder", str(p)))

    def open_uri(self, u):
        self.calls.append(("uri", u))


@pytest.fixture
def client(env):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "영업").mkdir()
    make_pptx(root.path / "영업" / "제안서.pptx")
    (root.path / "규정.txt").write_text("출장비 정산 규정", encoding="utf-8")
    scan_root(cfg, conn, root)
    op = FakeOpener()
    app = create_app(cfg, opener_mod=op, token="T")
    c = TestClient(app)
    c.headers.update({"X-Token": "T"})
    return cfg, c, op


def test_token_and_host_guard(client):
    _, c, _ = client
    assert c.get("/api/status", headers={"X-Token": "wrong"}).status_code == 403
    assert c.get("/api/status", headers={"host": "evil.example:8765"}).status_code == 403
    assert c.get("/api/status").status_code == 200
    html = c.get("/").text
    assert 'content="T"' in html


def test_search_and_open(client):
    cfg, c, op = client
    r = c.get("/api/search", params={"q": "납기"}).json()
    hit = r["results"][0]
    assert hit["name"] == "제안서.pptx" and hit["loc"] == {"slide": 1}
    assert c.post("/api/open", json={"doc_id": hit["doc_id"], "target": "source"}).json()["ok"]
    assert op.calls[-1][0] == "file" and op.calls[-1][1].endswith("제안서.pptx")
    c.post("/api/open", json={"doc_id": hit["doc_id"], "target": "note", "anchor": hit["anchor"] or hit["heading"]})
    assert op.calls[-1][0] == "uri" and op.calls[-1][1].startswith("obsidian://open?vault=")
    # anchors not belonging to the doc are dropped (no injection into the URI)
    c.post("/api/open", json={"doc_id": hit["doc_id"], "target": "note", "anchor": "../../evil"})
    assert "evil" not in op.calls[-1][1]
    assert c.post("/api/open", json={"doc_id": "nope", "target": "source"}).status_code == 404


def test_open_missing_source_returns_410(client):
    cfg, c, op = client
    r = c.get("/api/search", params={"q": "출장비"}).json()["results"][0]
    (cfg.roots[0].path / "규정.txt").unlink()
    assert c.post("/api/open", json={"doc_id": r["doc_id"], "target": "source"}).status_code == 410


def test_glossary_roundtrip_and_status(client):
    _, c, _ = client
    assert c.put("/api/glossary", json={"groups": [["출장비", "여비"]]}).status_code == 200
    assert c.get("/api/glossary").json()["groups"] == [["출장비", "여비"]]
    assert any(x["name"] == "규정.txt" for x in c.get("/api/search", params={"q": "여비"}).json()["results"])
    s = c.get("/api/status").json()
    assert s["documents"]["ok"] == 2
    assert c.put("/api/glossary", json={"groups": "x"}).status_code == 400


def test_obsidian_uri_encoding():
    u = obsidian_uri("문서 보관함", "문서함/영업/제안서 (pptx).md", "슬라이드 01 · 3분기")
    assert u.startswith("obsidian://open?vault=%EB%AC%B8%EC%84%9C%20")
    assert "%23" in u and ".md" not in u

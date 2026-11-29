import json
import time
import urllib.error
import urllib.request

import pytest

from csiakron.cli import main
from csiakron.ingest import SimSource
from csiakron.live import Pipeline
from csiakron.server import DashboardServer
from csiakron.sim import demo_scenario


@pytest.fixture
def running(site, tmp_path):
    pipe = Pipeline(site, record_root=tmp_path / "sessions")
    pipe.add_source(SimSource(pipe.emit, site, demo_scenario(duration_s=60), speed=8.0, loop=False))
    pipe.start()
    srv = DashboardServer(pipe, port=0, protocols_dir="protocols")
    srv.start()
    yield pipe, srv
    pipe.stop()
    srv.stop()


def _req(srv, path, body=None, ctype="application/json", host=None):
    data = None if body is None else (json.dumps(body).encode() if ctype == "application/json" else body)
    req = urllib.request.Request(f"http://127.0.0.1:{srv.port}{path}", data=data, method="POST" if data else "GET")
    if data:
        req.add_header("Content-Type", ctype)
    if host:
        req.add_header("Host", host)
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, r.read()


def test_dashboard_endpoints(running):
    pipe, srv = running
    time.sleep(2.5)
    code, body = _req(srv, "/")
    assert code == 200 and b"csi-akron" in body
    code, body = _req(srv, "/api/state")
    st = json.loads(body)
    assert len(st["links"]) == 9 and st["site"]["nodes"][0]["id"] == 1
    code, body = _req(srv, "/api/label", {"label": "person", "state": "start", "note": "unit"})
    assert json.loads(body)["ok"]
    code, body = _req(srv, "/api/record", {"action": "start", "name": "srv test", "tags": {"a": "b"}})
    rec_dir = json.loads(body)["dir"]
    time.sleep(0.5)
    code, body = _req(srv, "/api/record", {"action": "stop"})
    assert json.loads(body)["dir"] == rec_dir
    code, body = _req(srv, "/api/protocols")
    assert any(p["file"] == "baseline.toml" for p in json.loads(body))
    # SSE delivers snapshots
    with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/api/stream", timeout=5) as r:
        line = b""
        while not line.startswith(b"data:"):
            line = r.readline()
        snap = json.loads(line[5:])
        assert "fused" in snap and "links" in snap


def test_post_guards(running):
    _, srv = running
    with pytest.raises(urllib.error.HTTPError) as e:
        _req(srv, "/api/calibrate", b"x=1", ctype="application/x-www-form-urlencoded")
    assert e.value.code == 415
    with pytest.raises(urllib.error.HTTPError) as e:
        _req(srv, "/api/state", host="evil.example.com")
    assert e.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as e:
        _req(srv, "/api/protocol", {"action": "load", "path": "../../etc/passwd"})
    assert e.value.code == 400


def test_cli_simulate_inspect_analyze_train(tmp_path, capsys):
    out = tmp_path / "sim"
    assert main(["simulate", "--scenario", "random", "--count", "2", "--duration", "150", "--seed", "4",
                 "--out", str(out)]) == 0
    sessions = sorted(p for p in out.iterdir())
    assert len(sessions) == 2
    assert main(["inspect", str(sessions[0])]) == 0
    assert "HT len=256 [lltf,htltf]" in capsys.readouterr().out
    assert main(["analyze", str(out), "--write"]) == 0
    assert (sessions[0] / "metrics.json").exists()
    assert main(["evaluate", str(out), "--compare", "all;peer"]) == 0
    model = tmp_path / "m.json"
    rc = main(["train", str(out), "--out", str(model), "--cv"])
    assert rc in (0, 1)  # 1 only if the random sessions produced a single class

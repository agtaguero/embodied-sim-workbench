import httpx
from fastapi.testclient import TestClient

from apps.web.gateway import gateway


def test_status_logs_are_opt_out(tmp_path):
    origin = "http://127.0.0.1:8111"
    url = "/api/runs/demo/status"
    original = (
        b'{"gpu": true, "attempts": [{"attempt":"a","log":[{"event":"ready"}]}, {"log":null}]}'
    )

    def handle(request):
        assert request.method == "GET"
        if request.url.path == "/trial":
            return httpx.Response(200, json={"project": "lab"})
        assert not request.url.query
        if request.url.path == "/v1/projects/lab/runs/blocked/status":
            return httpx.Response(403, content=b'{"detail": "denied"}')
        assert request.url.path == "/v1/projects/lab/runs/demo/status"
        return httpx.Response(200, content=original)

    with (
        httpx.Client(transport=httpx.MockTransport(handle), base_url="https://test") as upstream,
        TestClient(
            gateway(upstream, origin, tmp_path, tmp_path, "testclient"), base_url=origin
        ) as web,
    ):
        assert web.get(url).content == web.get(url + "?include_logs=true").content == original
        compact = web.get(url + "?include_logs=false")
        assert compact.status_code == 200
        assert compact.json() == {
            "gpu": True,
            "attempts": [{"attempt": "a", "log": None}, {"log": None}],
        }
        assert web.get(url + "?include_logs=invalid").status_code == 422
        denied = web.get("/api/runs/blocked/status?include_logs=false")
        assert denied.status_code == 403 and denied.content == b'{"detail": "denied"}'

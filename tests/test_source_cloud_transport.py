import httpx
import pytest

from omnisignal.workbench.automatic_sources import PublicReader, SourceFailure

URL = "https://www.behance.net/gallery/123/Example"
IMAGE = "https://mir-s3-cdn-cf.behance.net/project_modules/1400/fixture.jpg"
DOCUMENT = ('<html><head><meta property="og:url" content="' + URL + '"></head>'
            '<body><script id="beconfig-store_state">{"project":{"project":{"id":123,'
            '"modules":[{"src":"' + IMAGE + '"}]}}}</script></body></html>')


@pytest.mark.parametrize("robots,detail,reason", [
    (200, 200, None), (403, 200, "robots_unavailable"), (200, 403, "access_denied"),
    (200, 302, "source_http_error"), (200, 429, "source_rate_limited"),
])
def test_cloud_source_request_budget_identity_and_refusal(monkeypatch, robots, detail, reason):
    seen = []
    def serve(request):
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(robots, text="User-agent: *\nAllow: /")
        return httpx.Response(detail, text=DOCUMENT, headers={"Location": "https://www.behance.net/"})

    monkeypatch.setenv("OMNISIGNAL_SOURCE_TRANSPORT", "public-http")
    monkeypatch.setenv("OMNISIGNAL_BEHANCE_PROXY_URL", "unavailable-office-route")
    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        reader = PublicReader("behance", client=client)
        checks = []
        monkeypatch.setattr(reader, "_before", checks.append)
        if reason:
            with pytest.raises(SourceFailure, match=reason):
                reader.project({"source_url": URL})
        else:
            project = reader.project({"source_url": URL})
            assert project["native_id"] == "123" and project["images"][0]["url"] == IMAGE
        assert checks == seen
        assert seen == ["https://www.behance.net/robots.txt"] + ([URL] if robots == 200 else [])

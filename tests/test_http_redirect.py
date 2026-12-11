import httpx

from sandia.http_redirect import make_redirect_app


def _client(https_port=7001):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=make_redirect_app(https_port)), base_url="http://testserver")


async def test_redirects_to_https_keeping_host_path_and_query():
    async with _client() as c:
        r = await c.get("/leases?state=active", headers={"Host": "dhcp.lan:7000"})

    assert r.status_code == 308
    assert r.headers["location"] == "https://dhcp.lan:7001/leases?state=active"


async def test_default_https_port_is_omitted_and_ipv6_is_kept():
    async with _client(443) as c:
        assert (await c.get("/", headers={"Host": "192.168.1.233:7000"})).headers["location"] == "https://192.168.1.233/"
        assert (await c.get("/", headers={"Host": "[fe80::1]:7000"})).headers["location"] == "https://[fe80::1]/"


async def test_rejects_a_host_header_that_could_inject_into_the_location():
    async with _client() as c:
        r = await c.get("/", headers={"Host": "evil.com/@x"})

    assert r.status_code == 400
    assert "location" not in r.headers

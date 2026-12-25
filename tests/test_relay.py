import time

import httpx2
from starlette.testclient import TestClient

from yonderton.crypto import Identity, RoomKey, new_room_secret
from yonderton.postcards import seal_postcard
from yonderton.protocol import DOMAIN_ENVELOPE, Envelope, FetchRequest, b64e, canonical_json, fetch_signing_bytes
from yonderton.relay.core import RelayCore
from yonderton.relay.server import RelayLimits, create_relay_app
from yonderton.relay.store import Store


def postcard(sender: Identity, recipient: Identity, text="hello", now=None, ttl=3600, **kw):
    env, _ = seal_postcard(
        sender,
        to=recipient.home_coordinate,
        seal=lambda p: sender.seal_to(recipient.public_key, p),
        name=kw.get("name", "Sender"),
        text=text,
        url=kw.get("url"),
        app=None,
        ttl_seconds=ttl,
        now=int(time.time()) if now is None else now,
    )
    return env


def fetch_body(owner, coord=None, since=0, ts=None, limit=50, pk=None):
    ts = int(time.time()) if ts is None else ts
    coord = coord or owner.home_coordinate
    pk = pk or owner.key_id
    sig = owner.sign(fetch_signing_bytes(coord=coord, pk=pk, since=since, ts=ts))
    return {"v": 1, "ts": ts, "limit": limit, "items": [{"coord": coord, "pk": pk, "since": since, "sig": b64e(sig)}]}


def client(tmp_path, **kwargs):
    return TestClient(create_relay_app(db_path=tmp_path / "relay.db", **kwargs))


def test_drop_and_fetch_with_sequence_cursor_and_paging(tmp_path):
    c = client(tmp_path)
    alice, bob = Identity.generate(), Identity.generate()
    seqs = []
    for i in range(5):
        r = c.post("/v1/drop", content=postcard(alice, bob, f"note {i}").model_dump_json())
        assert r.status_code == 201, r.text
        seqs.append(r.json()["seq"])
    assert seqs == sorted(seqs)

    page = c.post("/v1/fetch", json=fetch_body(bob, limit=2)).json()
    result = page["results"][0]
    assert [p["seq"] for p in result["postcards"]] == seqs[:2]
    assert result["more"] is True and result["next"] == seqs[1]
    rest = c.post("/v1/fetch", json=fetch_body(bob, since=result["next"], limit=50)).json()["results"][0]
    assert [p["seq"] for p in rest["postcards"]] == seqs[2:] and rest["more"] is False
    empty = c.post("/v1/fetch", json=fetch_body(bob, since=seqs[-1])).json()["results"][0]
    assert empty["postcards"] == [] and empty["next"] == seqs[-1]


def test_relay_stores_no_readable_content(tmp_path):
    c = client(tmp_path)
    alice, bob = Identity.generate(), Identity.generate()
    c.post(
        "/v1/drop",
        content=postcard(
            alice, bob, "the launch code is 1234", name="Alice", url="https://secret.example"
        ).model_dump_json(),
    )
    # Fresh writes may still sit in the WAL file, so scan every database file.
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("relay.db*"))
    assert b"home_" in raw  # sanity: the envelope really is stored
    for leaked in (b"launch code", b"Alice", b"secret.example"):
        assert leaked not in raw


def test_only_the_owner_can_fetch(tmp_path):
    c = client(tmp_path)
    alice, bob, mallory = Identity.generate(), Identity.generate(), Identity.generate()
    c.post("/v1/drop", content=postcard(alice, bob).model_dump_json())
    # Mallory knows Bob's public key (it is on his card) but cannot sign as Bob.
    forged = fetch_body(mallory, coord=bob.home_coordinate, pk=bob.key_id)
    r = c.post("/v1/fetch", json=forged)
    assert r.status_code == 401 and r.json()["error"] == "invalid_signature"
    r = c.post("/v1/fetch", json=fetch_body(mallory, coord=bob.home_coordinate))
    assert r.status_code == 401 and r.json()["error"] == "not_owner"
    r = c.post("/v1/fetch", json=fetch_body(bob, ts=int(time.time()) - 3600))
    assert r.status_code == 401 and r.json()["error"] == "stale_request"
    # A room mailbox is read with the room's key.
    room = RoomKey(new_room_secret())
    assert c.post("/v1/fetch", json=fetch_body(room, coord=room.coordinate)).status_code == 200


def test_drop_rejections(tmp_path):
    c = client(tmp_path, max_per_mailbox=2)
    alice, bob = Identity.generate(), Identity.generate()
    now = int(time.time())

    skewed = postcard(alice, bob, now=now + 3600)
    assert c.post("/v1/drop", content=skewed.model_dump_json()).json()["error"] == "clock_skew"
    expired = postcard(alice, bob, now=now - 290, ttl=60)
    assert c.post("/v1/drop", content=expired.model_dump_json()).json()["error"] == "expired"

    good = postcard(alice, bob)
    body = good.model_dump() | {"ct": good.ct[:-4] + ("AAAA" if not good.ct.endswith("AAAA") else "BBBB")}
    r = c.post("/v1/drop", json=body)
    assert r.status_code in (401, 422)

    assert c.post("/v1/drop", content=good.model_dump_json()).status_code == 201
    r = c.post("/v1/drop", content=good.model_dump_json())
    assert r.status_code == 409 and r.json()["error"] == "duplicate"
    assert c.post("/v1/drop", content=postcard(alice, bob).model_dump_json()).status_code == 201
    r = c.post("/v1/drop", content=postcard(alice, bob).model_dump_json())
    assert r.status_code == 507 and r.json()["error"] == "mailbox_full"

    r = c.post("/v1/drop", json={"hello": "world"})
    assert r.status_code == 422 and r.json()["error"] == "invalid_envelope"
    r = c.post("/v1/drop", content=b"{not json")
    assert r.status_code == 422


def test_signature_must_cover_every_field(tmp_path):
    c = client(tmp_path)
    alice, bob, carol = Identity.generate(), Identity.generate(), Identity.generate()
    env = postcard(alice, bob)
    moved = Envelope(**(env.model_dump() | {"to": carol.home_coordinate}))
    r = c.post("/v1/drop", content=moved.model_dump_json())
    assert r.status_code == 401 and r.json()["error"] == "invalid_signature"


def test_request_size_limits(tmp_path):
    c = client(tmp_path)
    r = c.post("/v1/drop", content=b"x" * 40_000, headers={"content-type": "application/json"})
    assert r.status_code == 413

    def chunks():
        for _ in range(40):
            yield b"x" * 1024

    r = c.post("/v1/drop", content=chunks(), headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_rate_limits(tmp_path):
    limits = RelayLimits(drops_per_ip_per_minute=100, drops_per_sender_per_minute=3, fetches_per_ip_per_minute=2)
    c = client(tmp_path, limits=limits)
    alice, bob = Identity.generate(), Identity.generate()
    codes = [c.post("/v1/drop", content=postcard(alice, bob).model_dump_json()).status_code for _ in range(5)]
    assert codes == [201, 201, 201, 429, 429]
    # Forged postcards claiming Alice's key do not use up her quota (signature checked first).
    other = postcard(bob, alice)
    assert c.post("/v1/drop", content=other.model_dump_json()).status_code == 201
    fetches = [c.post("/v1/fetch", json=fetch_body(bob)).status_code for _ in range(3)]
    assert fetches == [200, 200, 429]


def test_health_info_and_index(tmp_path):
    c = client(tmp_path)
    health = c.get("/health").json()
    assert health["status"] == "ok" and health["protocol"] == 1 and health["active_postcards"] == 0
    assert len(health["relay"]) == 16
    assert c.get("/v1/info").json()["limits"]["max_text_chars"] == 2000
    page = c.get("/")
    assert page.status_code == 200 and "Yonderton relay" in page.text
    assert c.get("/u/anything").status_code == 404
    assert c.get("/v1/info").json()["features"] == ["mailboxes"]


def test_expired_postcards_are_hidden_and_purged(tmp_path):
    clock = [time.time()]
    core = RelayCore(Store(tmp_path / "r.db"), clock=lambda: clock[0])
    alice, bob = Identity.generate(), Identity.generate()
    core.drop(postcard(alice, bob, ttl=60, now=int(clock[0])))
    assert core.health()["active_postcards"] == 1
    clock[0] += 120
    req = FetchRequest.model_validate(fetch_body(bob, ts=int(clock[0])))
    assert core.fetch(req).results[0].postcards == []
    assert core.store.purge_expired(int(clock[0])) in {0, 1}  # reading may have cleared it already
    assert core.store.purge_expired(int(clock[0])) == 0


def test_instance_id_is_stable_per_database(tmp_path):
    first = Store(tmp_path / "x.db").instance_id
    assert Store(tmp_path / "x.db").instance_id == first
    assert Store(tmp_path / "y.db").instance_id != first


def test_base_url_with_path_prefix_is_respected():
    with httpx2.Client(base_url="https://example.com/yonderton") as http:
        assert str(http.build_request("POST", "/v1/drop").url) == "https://example.com/yonderton/v1/drop"


def test_envelope_signature_domain_is_used():
    alice, bob = Identity.generate(), Identity.generate()
    env = postcard(alice, bob)
    assert env.signing_bytes() == DOMAIN_ENVELOPE + canonical_json(env.model_dump(exclude={"sig"}))


def test_extensions_mount_apps_with_lifespan_logging_and_features(tmp_path, caplog):
    import contextlib
    import logging

    from starlette.responses import PlainTextResponse

    from yonderton.relay import Mount

    events = []

    async def secret_app(scope, receive, send):
        await PlainTextResponse(f"ext saw {scope['path']}")(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan():
        events.append("start")
        yield
        events.append("stop")

    def extension(core):
        assert core.instance_id
        return Mount(prefix="/x", app=secret_app, lifespan=lifespan, redact_logs=True, features=("demo",))

    caplog.set_level(logging.INFO, logger="yonderton.access")
    app = create_relay_app(db_path=tmp_path / "r.db", extensions=[extension], log_requests=True)
    with TestClient(app) as c:
        assert events == ["start"]
        assert c.get("/x/top-secret-token/app").text == "ext saw /x/top-secret-token/app"
        assert c.get("/xyz").status_code == 404  # prefix match is per path segment
        assert c.get("/v1/info").json()["features"] == ["demo", "mailboxes"]
    assert events == ["start", "stop"]
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "/x/<redacted>" in logged and "top-secret-token" not in logged


def test_visitor_address_comes_from_the_header_the_host_uses(tmp_path):
    """Railway puts it in X-Real-IP. X-Forwarded-For can end with an address inside their network there."""
    limits = RelayLimits(fetches_per_ip_per_minute=2)
    owner = Identity.generate()

    def codes(c, header, addresses):
        return [c.post("/v1/fetch", json=fetch_body(owner), headers={header: a}).status_code for a in addresses]

    people = ["203.0.113.1", "203.0.113.2", "203.0.113.3"]
    c = client(tmp_path, limits=limits, trust_proxy=True, ip_header="X-Real-IP")
    assert codes(c, "x-real-ip", people) == [200, 200, 200]
    assert codes(c, "x-real-ip", [people[0]] * 2) == [200, 429]
    # without a trusted proxy, nobody gets a new address by claiming one
    c = client(tmp_path, limits=limits, ip_header="X-Real-IP")
    assert codes(c, "x-real-ip", people) == [200, 200, 429]


def test_daily_limit_per_address(tmp_path):
    c = client(tmp_path, limits=RelayLimits(drops_per_ip_per_day=2))
    a, b = Identity.generate(), Identity.generate()
    codes = [c.post("/v1/drop", json=postcard(a, b).model_dump()).status_code for _ in range(3)]
    assert codes == [201, 201, 429]


def test_a_full_disk_stops_new_mail_but_not_reading(tmp_path, monkeypatch):
    c = client(tmp_path)
    a, b = Identity.generate(), Identity.generate()
    assert c.post("/v1/drop", json=postcard(a, b).model_dump()).status_code == 201
    usage = type("Usage", (), {"free": 1000})
    monkeypatch.setattr("yonderton.relay.store.shutil.disk_usage", lambda path: usage)
    refused = c.post("/v1/drop", json=postcard(a, b).model_dump())
    assert refused.status_code == 507 and refused.json()["error"] == "relay_full"
    assert len(c.post("/v1/fetch", json=fetch_body(b)).json()["results"][0]["postcards"]) == 1
    # space of deleted postcards inside the file counts too
    monkeypatch.setattr("yonderton.relay.store.MIN_FREE_BYTES", 900)
    assert c.post("/v1/drop", json=postcard(a, b).model_dump()).status_code == 201


def test_reading_also_clears_expired_mail(tmp_path):
    clock = [1_800_000_000.0]
    core = RelayCore(Store(tmp_path / "r.db"), clock=lambda: clock[0])
    a, b = Identity.generate(), Identity.generate()
    core.drop(postcard(a, b, now=int(clock[0]), ttl=60))
    clock[0] += 7200
    core.fetch(FetchRequest.model_validate(fetch_body(b, ts=int(clock[0]))))
    assert core.store._conn.execute("SELECT COUNT(*) FROM postcards").fetchone() == (0,)

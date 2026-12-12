import os, sys, threading
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "edge"))
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import onvif
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Location, utcnow

PROBE_REPLY = b"""<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
 xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"><s:Body><d:ProbeMatches><d:ProbeMatch>
 <d:Types>dn:NetworkVideoTransmitter</d:Types>
 <d:Scopes>onvif://www.onvif.org/name/Front%20Cam onvif://www.onvif.org/hardware/DS-2CD2143 onvif://www.onvif.org/location/hall</d:Scopes>
 <d:XAddrs>http://192.168.1.64/onvif/device_service http://[fe80::1]/onvif/device_service</d:XAddrs>
 </d:ProbeMatch></d:ProbeMatches></s:Body></s:Envelope>"""


def test_parse_ws_discovery_reply():
    d = onvif.parse_probe_matches(PROBE_REPLY)
    assert d == [{"ip": "192.168.1.64", "xaddr": "http://192.168.1.64/onvif/device_service", "name": "Front Cam", "hardware": "DS-2CD2143"}]
    assert onvif.parse_probe_matches(b"not xml") == []


class FakeCamera(BaseHTTPRequestHandler):
    """Minimal ONVIF device: checks the WS-Security digest, answers 3 calls."""
    user, pw = "admin", "s3cret!"

    def log_message(self, *a): pass

    def do_POST(self):
        import base64, hashlib, re
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        m = re.search(r"<Username>(.*?)</Username>.*?>([\w+/=]+)</Password>.*?<Nonce[^>]*>(.*?)</Nonce>.*?<Created[^>]*>(.*?)</Created>", body, re.S)
        ok = False
        if m and m.group(1) == self.user:
            want = base64.b64encode(hashlib.sha1(base64.b64decode(m.group(3)) + m.group(4).encode() + self.pw.encode()).digest()).decode()
            ok = want == m.group(2)
        port = self.server.server_port
        if not ok:
            out = b'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><s:Fault><s:Reason><s:Text>Sender not authorized</s:Text></s:Reason></s:Fault></s:Body></s:Envelope>'
        elif "GetCapabilities" in body:
            out = f'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><tds:GetCapabilitiesResponse xmlns:tds="x"><tds:Capabilities><tt:Media xmlns:tt="y"><tt:XAddr>http://127.0.0.1:{port}/onvif/media</tt:XAddr></tt:Media></tds:Capabilities></tds:GetCapabilitiesResponse></s:Body></s:Envelope>'.encode()
        elif "GetProfiles" in body:
            out = b'''<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><trt:GetProfilesResponse xmlns:trt="m" xmlns:tt="t">
              <trt:Profiles token="sub"><tt:Name>SubStream</tt:Name><tt:VideoEncoderConfiguration><tt:Resolution><tt:Width>640</tt:Width><tt:Height>360</tt:Height></tt:Resolution></tt:VideoEncoderConfiguration></trt:Profiles>
              <trt:Profiles token="main"><tt:Name>MainStream</tt:Name><tt:VideoEncoderConfiguration><tt:Resolution><tt:Width>1920</tt:Width><tt:Height>1080</tt:Height></tt:Resolution></tt:VideoEncoderConfiguration></trt:Profiles>
              </trt:GetProfilesResponse></s:Body></s:Envelope>'''
        else:
            tok = re.search(r"<ProfileToken>(.*?)</ProfileToken>", body).group(1)
            out = f'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><trt:GetStreamUriResponse xmlns:trt="m" xmlns:tt="t"><trt:MediaUri><tt:Uri>rtsp://0.0.0.0:554/{tok}_stream</tt:Uri></trt:MediaUri></trt:GetStreamUriResponse></s:Body></s:Envelope>'.encode()
        self.send_response(200); self.send_header("Content-Type", "application/soap+xml"); self.end_headers(); self.wfile.write(out)


@pytest.fixture()
def camera():
    srv = HTTPServer(("127.0.0.1", 0), FakeCamera)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/onvif/device_service"
    srv.shutdown()


def test_get_stream_uris_best_first_with_credentials_and_fixed_host(camera):
    s = onvif.get_stream_uris(camera, "admin", "s3cret!")
    assert [x["profile"] for x in s] == ["main", "sub"]                       # highest resolution first
    assert (s[0]["width"], s[0]["height"]) == (1920, 1080)
    assert s[0]["uri"] == "rtsp://admin:s3cret%21@127.0.0.1:554/main_stream"  # host 0.0.0.0 replaced, password encoded


def test_wrong_password_is_reported_clearly(camera):
    with pytest.raises(PermissionError, match="user name or password"):
        onvif.get_stream_uris(camera, "admin", "nope")


def test_rtsp_describe_and_common_path_probe():
    import socket
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(5); port = srv.getsockname()[1]

    def serve():
        while True:
            try: conn, _ = srv.accept()
            except OSError: return
            req = conn.recv(1024).decode()
            conn.sendall(b"RTSP/1.0 200 OK\r\n\r\n" if "/stream1" in req and "Authorization: Basic" in req else b"RTSP/1.0 404 Not Found\r\n\r\n")
            conn.close()
    threading.Thread(target=serve, daemon=True).start()
    found = onvif.probe_common_paths("127.0.0.1", "u", "p", port=port)
    srv.close()
    assert [f["uri"] for f in found] == [f"rtsp://u:p@127.0.0.1:{port}/stream1"]


# ---- cloud mailbox between browser and edge box
@pytest.fixture()
def c():
    Base.metadata.drop_all(engine)
    with TestClient(app) as client:
        yield client


def test_discovery_job_flow_hides_password_from_browser(c):
    r = c.post("/api/auth/register", json={"restaurant": "R", "email": "o@x.com", "password": "password1"}).json()
    h = {"Authorization": "Bearer " + r["token"]}
    loc = c.get("/api/locations", headers=h).json()[0]
    ek = {"X-Edge-Key": loc["edge_key"]}
    assert c.post(f"/api/locations/{loc['id']}/discovery/scan", headers=h).status_code == 409   # edge box offline
    c.get("/edge/config", headers=ek)                                                           # box comes online
    jid = c.post(f"/api/locations/{loc['id']}/discovery/scan", headers=h).json()["id"]
    jobs = c.get("/edge/config", headers=ek).json()["discovery_jobs"]
    assert jobs[0]["id"] == jid and jobs[0]["kind"] == "scan"
    c.post(f"/edge/discovery/{jid}", headers=ek, json={"status": "done", "result": {"devices": [{"ip": "192.168.1.64", "xaddr": "http://192.168.1.64/x", "name": "Front", "hardware": ""}]}})
    assert c.get(f"/api/discovery/{jid}", headers=h).json()["result"]["devices"][0]["ip"] == "192.168.1.64"
    assert c.get("/edge/config", headers=ek).json()["discovery_jobs"] == []                    # no longer pending

    rid = c.post(f"/api/locations/{loc['id']}/discovery/resolve", headers=h, json={"ip": "192.168.1.64", "xaddr": "http://192.168.1.64/x", "username": "admin", "password": "pw"}).json()["id"]
    assert c.get("/edge/config", headers=ek).json()["discovery_jobs"][0]["params"]["password"] == "pw"   # the box needs it
    c.post(f"/edge/discovery/{rid}", headers=ek, json={"status": "done", "result": {"guessed": False, "streams": [
        {"profile": "main", "name": "MainStream", "width": 1920, "height": 1080, "uri": "rtsp://admin:pw@192.168.1.64:554/main"}]}})
    st = c.get(f"/api/discovery/{rid}", headers=h).json()
    assert "pw" not in str(st) and st["result"]["streams"][0]["uri"] == "rtsp://admin:***@192.168.1.64:554/main"
    cam = c.post(f"/api/discovery/{rid}/use", headers=h, json={"index": 0, "name": "Front door"}).json()
    from app.models import Camera
    with SessionLocal() as db:
        assert db.get(Camera, cam["id"]).url == "rtsp://admin:pw@192.168.1.64:554/main"     # real address kept server-side
    assert c.post(f"/api/discovery/{rid}/use", headers=h, json={"index": 5}).status_code == 422
    with SessionLocal() as db:
        from app.models import DiscoveryJob
        assert db.get(DiscoveryJob, rid).params["password"] == "***"                          # not stored after use
    assert "pw" not in str(c.get("/api/audit", headers=h).json())


def test_other_restaurants_cannot_read_my_discovery_jobs(c):
    h1 = {"Authorization": "Bearer " + c.post("/api/auth/register", json={"restaurant": "A", "email": "a@x.com", "password": "password1"}).json()["token"]}
    h2 = {"Authorization": "Bearer " + c.post("/api/auth/register", json={"restaurant": "B", "email": "b@x.com", "password": "password1"}).json()["token"]}
    loc = c.get("/api/locations", headers=h1).json()[0]
    c.get("/edge/config", headers={"X-Edge-Key": loc["edge_key"]})
    jid = c.post(f"/api/locations/{loc['id']}/discovery/scan", headers=h1).json()["id"]
    assert c.get(f"/api/discovery/{jid}", headers=h2).status_code == 404

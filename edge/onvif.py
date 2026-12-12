"""Camera discovery without extra dependencies.

  1. ws_discover()      - WS-Discovery multicast probe: finds ONVIF cameras on the local network
  2. get_stream_uris()  - ONVIF SOAP: asks a camera (with its user/password) for its RTSP addresses
  3. probe_common_paths() - fallback for cameras without ONVIF: tries well-known RTSP paths
"""
import base64
import hashlib
import os
import re
import socket
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import quote, urlparse

import httpx

PROBE = """<?xml version="1.0" encoding="UTF-8"?>
<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing"
 xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
<e:Header><w:MessageID>uuid:{mid}</w:MessageID><w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>
<w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>
<e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body></e:Envelope>"""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find_all(root, name):
    return [e for e in root.iter() if _local(e.tag) == name]


def _find(root, name):
    r = _find_all(root, name)
    return r[0] if r else None


def parse_probe_matches(xml_bytes: bytes) -> list[dict]:
    """Turn one WS-Discovery reply into [{ip, xaddr, name, hardware}]."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []
    out = []
    for m in _find_all(root, "ProbeMatch"):
        xaddrs = (_find(m, "XAddrs").text or "").split() if _find(m, "XAddrs") is not None else []
        scopes = (_find(m, "Scopes").text or "").split() if _find(m, "Scopes") is not None else []
        if not xaddrs:
            continue
        info = {}
        for sc in scopes:
            mm = re.search(r"onvif://www\.onvif\.org/(name|hardware|location)/(.+)$", sc)
            if mm:
                info[mm.group(1)] = re.sub(r"%20", " ", mm.group(2))
        xaddr = next((x for x in xaddrs if x.startswith("http://")), xaddrs[0])
        out.append({"ip": urlparse(xaddr).hostname, "xaddr": xaddr, "name": info.get("name", ""),
                    "hardware": info.get("hardware", "")})
    return out


def ws_discover(timeout: float = 3.0) -> list[dict]:
    found: dict[str, dict] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.settimeout(0.5)
    try:
        for _ in range(2):  # UDP is lossy: send twice
            sock.sendto(PROBE.format(mid=uuid.uuid4()).encode(), ("239.255.255.250", 3702))
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, _ = sock.recvfrom(65535)
            except socket.timeout:
                continue
            for d in parse_probe_matches(data):
                found.setdefault(d["ip"], d)
    except OSError:
        pass  # no network / multicast blocked
    finally:
        sock.close()
    return sorted(found.values(), key=lambda d: tuple(int(x) for x in d["ip"].split(".")) if re.match(r"^[\d.]+$", d["ip"] or "") else (999,))


# ------------------------------------------------------------------ ONVIF SOAP
def _security_header(username: str, password: str) -> str:
    nonce = os.urandom(16)
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    return (f'<s:Header><Security s:mustUnderstand="1" xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
            f'<UsernameToken><Username>{_esc(username)}</Username>'
            f'<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{digest}</Password>'
            f'<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">{base64.b64encode(nonce).decode()}</Nonce>'
            f'<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">{created}</Created>'
            f'</UsernameToken></Security></s:Header>')


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _soap(url: str, body: str, user: str, pw: str, timeout: float = 6.0) -> ET.Element:
    env = (f'<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
           f'{_security_header(user, pw)}<s:Body>{body}</s:Body></s:Envelope>')
    r = httpx.post(url, content=env.encode(), headers={"Content-Type": "application/soap+xml; charset=utf-8"}, timeout=timeout)
    if r.status_code in (401, 403):
        raise PermissionError("The camera refused the user name or password.")
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError:
        raise RuntimeError(f"Unexpected answer from the camera (HTTP {r.status_code}).")
    fault = _find(root, "Fault")
    if fault is not None:
        text = " ".join((e.text or "").strip() for e in fault.iter() if e.text and e.text.strip())
        if re.search(r"NotAuthorized|Sender not authorized|auth", text, re.I):
            raise PermissionError("The camera refused the user name or password (or its clock is far off).")
        raise RuntimeError(text[:200] or "Camera reported an error")
    return root


def with_credentials(uri: str, user: str, pw: str, device_ip: str) -> str:
    p = urlparse(uri)
    host = p.hostname or device_ip
    if host in ("0.0.0.0", "127.0.0.1", "localhost"):
        host = device_ip
    cred = f"{quote(user, safe='')}:{quote(pw, safe='')}@" if user else ""
    port = f":{p.port}" if p.port else ""
    path = p.path + (f"?{p.query}" if p.query else "")
    return f"{p.scheme}://{cred}{host}{port}{path}"


def get_stream_uris(xaddr: str, user: str, pw: str) -> list[dict]:
    """[{profile, name, width, height, uri}] - best (highest resolution) first. Raises PermissionError on bad login."""
    device_ip = urlparse(xaddr).hostname
    caps = _soap(xaddr, '<GetCapabilities xmlns="http://www.onvif.org/ver10/device/wsdl"><Category>All</Category></GetCapabilities>', user, pw)
    media = _find(caps, "Media")
    media_url = (_find(media, "XAddr").text if media is not None and _find(media, "XAddr") is not None else xaddr).strip()
    profiles = _soap(media_url, '<GetProfiles xmlns="http://www.onvif.org/ver10/media/wsdl"/>', user, pw)
    out = []
    for p in _find_all(profiles, "Profiles"):
        tok = p.get("token")
        if not tok:
            continue
        w = _find(p, "Width"); h = _find(p, "Height")
        try:
            r = _soap(media_url,
                      '<GetStreamUri xmlns="http://www.onvif.org/ver10/media/wsdl"><StreamSetup>'
                      '<Stream xmlns="http://www.onvif.org/ver10/schema">RTP-Unicast</Stream>'
                      '<Transport xmlns="http://www.onvif.org/ver10/schema"><Protocol>RTSP</Protocol></Transport></StreamSetup>'
                      f'<ProfileToken>{_esc(tok)}</ProfileToken></GetStreamUri>', user, pw)
        except RuntimeError:
            continue
        uri = _find(r, "Uri")
        if uri is None or not (uri.text or "").strip():
            continue
        name_el = _find(p, "Name")
        out.append({"profile": tok, "name": (name_el.text if name_el is not None else tok) or tok,
                    "width": int(w.text) if w is not None and (w.text or "").isdigit() else None,
                    "height": int(h.text) if h is not None and (h.text or "").isdigit() else None,
                    "uri": with_credentials(uri.text.strip(), user, pw, device_ip)})
    out.sort(key=lambda d: -(d["width"] or 0) * (d["height"] or 0))
    return out


# ------------------------------------------------------------------ fallback for non-ONVIF cameras
COMMON_PATHS = [
    ("Hikvision / many OEM", "/Streaming/Channels/101"), ("Dahua / Amcrest", "/cam/realmonitor?channel=1&subtype=0"),
    ("Reolink", "/h264Preview_01_main"), ("Generic /stream1", "/stream1"), ("Generic /live/ch0", "/live/ch0"),
    ("TP-Link Tapo", "/stream1"), ("Axis", "/axis-media/media.amp"), ("Generic /11", "/11"),
    ("Foscam", "/videoMain"), ("Generic /h264", "/h264"),
]


def rtsp_describe(host: str, port: int, path: str, user: str, pw: str, timeout: float = 2.5) -> bool:
    """True if the camera answers an RTSP DESCRIBE for this path with 200 (tries Basic auth, then no auth)."""
    url = f"rtsp://{host}:{port}{path}"
    for auth in ([f"Authorization: Basic {base64.b64encode(f'{user}:{pw}'.encode()).decode()}\r\n"] if user else []) + [""]:
        req = f"DESCRIBE {url} RTSP/1.0\r\nCSeq: 1\r\nAccept: application/sdp\r\n{auth}\r\n"
        try:
            with socket.create_connection((host, port), timeout=timeout) as s:
                s.settimeout(timeout)
                s.sendall(req.encode())
                if s.recv(256).startswith(b"RTSP/1.0 200"):
                    return True
        except OSError:
            return False
    return False


def probe_common_paths(host: str, user: str, pw: str, port: int = 554) -> list[dict]:
    found, seen = [], set()
    for label, path in COMMON_PATHS:
        if path in seen:
            continue
        seen.add(path)
        if rtsp_describe(host, port, path, user, pw):
            found.append({"profile": label, "name": f"{label} (guessed path)", "width": None, "height": None,
                          "uri": with_credentials(f"rtsp://{host}:{port}{path}", user, pw, host)})
    return found

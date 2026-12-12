#!/usr/bin/env python3
"""Generate Web Push (VAPID) keys so waiters' phones get real push notifications.
Prints env vars to export before starting the server."""
import base64
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

k = ec.generate_private_key(ec.SECP256R1())
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
pub = k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
priv = k.private_numbers().private_value.to_bytes(32, "big")
print(f"export TW_VAPID_PUBLIC={b64(pub)}\nexport TW_VAPID_PRIVATE={b64(priv)}\nexport TW_VAPID_SUBJECT=mailto:you@example.com")

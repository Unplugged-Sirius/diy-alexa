"""Self-signed TLS certificate for the dashboard, so phones on the home Wi-Fi can use their mic
("hold to talk from this phone") - browsers only allow the mic on https:// or localhost."""
from __future__ import annotations

import datetime as dt
import ipaddress
import logging
import socket
from pathlib import Path

log = logging.getLogger("certs")


def _lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent; just picks the outgoing interface
            return s.getsockname()[0]
    except OSError:
        return None


def ensure_self_signed(folder: Path) -> tuple[str, str]:
    folder = Path(folder)
    cert, key = folder / "cert.pem", folder / "key.pem"
    if cert.exists() and key.exists():
        return str(cert), str(key)
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    folder.mkdir(parents=True, exist_ok=True)
    host = socket.gethostname()
    names = [x509.DNSName(host), x509.DNSName(f"{host}.local"), x509.DNSName("localhost"),
             x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    ip = _lan_ip()
    if ip:
        names.append(x509.IPAddress(ipaddress.ip_address(ip)))
    k = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{host} speaker")])
    now = dt.datetime.now(dt.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(k.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
         .not_valid_after(now + dt.timedelta(days=3650))
         .add_extension(x509.SubjectAlternativeName(names), critical=False)
         .sign(k, hashes.SHA256()))
    key.write_bytes(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()))
    cert.write_bytes(c.public_bytes(serialization.Encoding.PEM))
    try:
        key.chmod(0o600)
    except OSError:
        pass
    log.info("Made a self-signed certificate for the dashboard (%s)", ", ".join(str(n.value) for n in names))
    return str(cert), str(key)

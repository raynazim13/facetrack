# scripts/make_dev_cert.py
# Create a self-signed TLS certificate for running FaceTrack over HTTPS on this laptop.
#
#   .venv\Scripts\python scripts\make_dev_cert.py              writes certs\dev-cert.pem and certs\dev-key.pem
#   .venv\Scripts\python scripts\make_dev_cert.py --out DIR    writes them to another folder
#   .venv\Scripts\python scripts\make_dev_cert.py --force      replaces an existing certificate
#
# Valid for localhost and 127.0.0.1 for one year, plus the container names of the hybrid
# deployment (office-api, cloud-api, office-db, cloud-db) so service-to-service TLS can
# check the host name. An older certificate without those names is replaced automatically. It uses the `cryptography` package that
# FaceTrack already depends on, so no external tools (such as OpenSSL) are needed.
# Browsers show a one-time warning because the certificate is not issued by a trusted
# authority. It is for local development and demos only. The certs folder is git-ignored:
# never commit the private key.
import argparse
import ipaddress
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIR = ROOT / "certs"
CERT_NAME, KEY_NAME = "dev-cert.pem", "dev-key.pem"
# Hybrid split: Docker service names that connect to each other over TLS.
CONTAINER_NAMES = ["office-api", "cloud-api", "office-db", "cloud-db"]


def _has_container_names(cert_path: Path) -> bool:
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        return set(CONTAINER_NAMES) <= set(names.get_values_for_type(x509.DNSName))
    except Exception:
        return False


def make_cert(out_dir: Path = DEFAULT_DIR, force: bool = False, days: int = 365) -> tuple[Path, Path]:
    """Write a self-signed certificate and its private key; return (cert_path, key_path)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cert_path, key_path = out_dir / CERT_NAME, out_dir / KEY_NAME
    if cert_path.exists() and key_path.exists() and not force and _has_container_names(cert_path):
        return cert_path, key_path

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "FaceTrack local development")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([
            x509.DNSName("localhost"),
            *[x509.DNSName(n) for n in CONTAINER_NAMES],
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            x509.IPAddress(ipaddress.ip_address("::1")),
        ]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=False, content_commitment=False,
                                     data_encipherment=False, key_agreement=True, key_cert_sign=False,
                                     crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                           serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


def main() -> None:
    ap = argparse.ArgumentParser(description="Create a self-signed TLS certificate for localhost.")
    ap.add_argument("--out", type=Path, default=DEFAULT_DIR, help="folder for the certificate and key")
    ap.add_argument("--force", action="store_true", help="replace an existing certificate")
    args = ap.parse_args()
    existed = (args.out / CERT_NAME).exists() and _has_container_names(args.out / CERT_NAME)
    cert, key = make_cert(args.out, force=args.force)
    if existed and not args.force:
        print(f"Certificate already exists: {cert} (use --force to replace it)")
    else:
        print(f"Created {cert}\nCreated {key}\nValid for localhost, 127.0.0.1 and the hybrid container names for one year. Do not commit the key.")


if __name__ == "__main__":
    main()

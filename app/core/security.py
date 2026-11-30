# app/core/security.py
# FaceTrack: encryption of face embeddings at rest (NFR3, DR7) and password hashing.
import bcrypt
import numpy as np
from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings

EMBEDDING_DIM = 512

_fernet: Fernet | None = None
_fernet_key: str | None = None


def _get_fernet() -> Fernet:
    """Return a Fernet instance for the current key (re-created if the key changes)."""
    global _fernet, _fernet_key
    if not settings.fernet_key:
        raise RuntimeError("FERNET_KEY is not set. Check the .env file.")
    if _fernet is None or _fernet_key != settings.fernet_key:
        _fernet = Fernet(settings.fernet_key.encode())
        _fernet_key = settings.fernet_key
    return _fernet


def encrypt_embedding(vector: np.ndarray) -> bytes:
    """Encrypt a 512-float embedding to an opaque token for the database."""
    vec = np.asarray(vector, dtype=np.float32).reshape(-1)
    if vec.shape[0] != EMBEDDING_DIM:
        raise ValueError(f"Embedding must have {EMBEDDING_DIM} values, got {vec.shape[0]}")
    return _get_fernet().encrypt(vec.tobytes())


def decrypt_embedding(token: bytes) -> np.ndarray:
    """Decrypt a stored token back to a 512-float embedding.
    Raises ValueError if the token is corrupt or was made with a different key."""
    try:
        raw = _get_fernet().decrypt(bytes(token))
    except InvalidToken as e:
        raise ValueError("Face template could not be decrypted (wrong key or corrupt data)") from e
    vec = np.frombuffer(raw, dtype=np.float32).copy()
    if vec.shape[0] != EMBEDDING_DIM:
        raise ValueError("Decrypted face template has the wrong size")
    return vec


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=settings.bcrypt_rounds)).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("ascii"))
    except ValueError:
        return False

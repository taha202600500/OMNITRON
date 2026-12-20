import os
import sys
import base64
import secrets
from pathlib import Path

CRYPTO_DIR = Path(
    "/data/data/ru.iiec.pydroid3/files/crypto_test_install"
)

if CRYPTO_DIR.is_dir() and str(CRYPTO_DIR) not in sys.path:
    sys.path.insert(0, str(CRYPTO_DIR))

from Crypto.Cipher import AES

_android_key_dir = Path(
    "/data/data/ru.iiec.pydroid3/files/azarakhsh_secrets"
)

if os.environ.get("AZARAKHSH_KEY_DIR"):
    KEY_DIR = Path(os.environ["AZARAKHSH_KEY_DIR"]).expanduser()
elif _android_key_dir.exists():
    KEY_DIR = _android_key_dir
else:
    KEY_DIR = (
        Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
        / "omnitron"
        / "secrets"
    )
KEY_FILE = KEY_DIR / "master.key"


def load_key():
    KEY_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(KEY_DIR, 0o700)

    try:
        fd = os.open(
            str(KEY_FILE),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600
        )
    except FileExistsError:
        key = KEY_FILE.read_bytes()
        if len(key) != 32:
            raise RuntimeError("Encryption key is invalid.")
        return key

    key = secrets.token_bytes(32)

    with os.fdopen(fd, "wb") as file:
        file.write(key)
        file.flush()
        os.fsync(file.fileno())

    return key


def encrypt_token(token):
    if not isinstance(token, str) or not token:
        raise ValueError("Token must be a non-empty string.")

    key = load_key()
    cipher = AES.new(key, AES.MODE_GCM)
    ciphertext, tag = cipher.encrypt_and_digest(
        token.encode("utf-8")
    )

    payload = cipher.nonce + tag + ciphertext
    encoded = base64.urlsafe_b64encode(payload).decode("ascii")

    return "v1:" + encoded


def decrypt_token(encrypted_token):
    if not isinstance(encrypted_token, str):
        raise ValueError("Invalid encrypted token.")

    if not encrypted_token.startswith("v1:"):
        raise ValueError("Unsupported encryption version.")

    try:
        payload = base64.urlsafe_b64decode(
            encrypted_token[3:].encode("ascii")
        )

        nonce = payload[:16]
        tag = payload[16:32]
        ciphertext = payload[32:]

        if len(nonce) != 16 or len(tag) != 16:
            raise ValueError("Invalid encrypted data.")

        cipher = AES.new(load_key(), AES.MODE_GCM, nonce=nonce)
        plaintext = cipher.decrypt_and_verify(ciphertext, tag)

        return plaintext.decode("utf-8")

    except Exception as exc:
        raise ValueError("Token decryption failed.") from exc

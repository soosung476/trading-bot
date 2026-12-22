"""moomoo 시세 WebSocket과 조회 API의 AppKey 인증.

키는 저장소 밖의 파일에서 읽는다. 오류 메시지에는 파일 경로만 담고 내용은 담지 않는다.
"""

import base64
import hashlib
import secrets
from pathlib import Path
from typing import Any

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

APP_KEY_NAME = "MOOMOO_APP_KEY"


class CredentialError(Exception):
    """키 파일을 쓸 수 없다."""


class Credentials:
    def __init__(self, app_key: str, private_key: Ed25519PrivateKey) -> None:
        self.app_key = app_key
        self._private_key = private_key

    def sign(self, timestamp_ms: int) -> dict[str, Any]:
        """인증과 갱신 요청에 넣을 값. nonce는 다시 쓸 수 없어 부를 때마다 새로 만든다."""
        nonce = secrets.token_hex(16)
        payload = f"{timestamp_ms}\n{nonce}\nWEBSOCKET\nws/auth"
        return {
            "credential_id": self.app_key,
            "authorization": self._signature(payload),
            "timestamp_ms": timestamp_ms,
            "nonce": nonce,
        }

    def sign_request(
        self, timestamp_ms: int, method: str, path: str, query: str, body: bytes
    ) -> dict[str, str]:
        """조회 API 요청의 인증 헤더. query와 body는 보낼 그대로여야 서명이 맞는다."""
        body_sha256 = hashlib.sha256(body).hexdigest() if body else ""
        payload = f"{timestamp_ms}\n{method}\n{path}\n{query}\n{body_sha256}"
        return {
            "X-Api-Key": self.app_key,
            "Authorization": self._signature(payload),
            "X-Timestamp": str(timestamp_ms),
            "X-Nonce": secrets.token_hex(16),
        }

    def _signature(self, payload: str) -> str:
        return base64.b64encode(self._private_key.sign(payload.encode())).decode()


def load_credentials(app_key_path: Path, private_key_path: Path) -> Credentials:
    return Credentials(_read_app_key(app_key_path), _read_private_key(private_key_path))


def _read_app_key(path: Path) -> str:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as error:
        raise CredentialError(f"AppKey 파일을 읽지 못함: {path} ({type(error).__name__})") from None
    for line in lines:
        name, _, value = line.partition("=")
        if name.strip().removeprefix("export ").strip() == APP_KEY_NAME:
            if app_key := value.strip().strip("\"'"):
                return app_key
    raise CredentialError(f"AppKey 파일에 {APP_KEY_NAME} 값이 없음: {path}")


def _read_private_key(path: Path) -> Ed25519PrivateKey:
    try:
        key = load_pem_private_key(path.read_bytes(), password=None)
    except (OSError, TypeError, ValueError, UnsupportedAlgorithm) as error:
        raise CredentialError(f"개인 키 파일을 읽지 못함: {path} ({type(error).__name__})") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise CredentialError(f"Ed25519 개인 키가 아님: {path}")
    return key

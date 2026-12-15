"""ES256 签名钥匙：生成、轮换、JWKS 公布、访问令牌签名。

钥匙存放在 HUB_OAUTH_KEY_DIR 目录，每把一个 PEM 文件（0600），
文件名 ``{毫秒时间戳}-{kid}.pem``，按文件名排序即按生成顺序。
最新的一把用于签名；JWKS 公布全部公钥，方便轮换期双钥匙并存。

命令行：``python -m hub_oauth_keys rotate|list``。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    load_pem_private_key,
)

import config

# 文件名里毫秒时间戳的固定宽度，保证按文件名排序即按时间排序
_TIMESTAMP_WIDTH = 15


def _coordinate(value: int) -> str:
    """P-256 坐标的 base64url；固定 32 字节（RFC 7518 6.2.1.2），前导零不能省。"""
    return base64.urlsafe_b64encode(value.to_bytes(32, "big")).rstrip(b"=").decode()


def _public_jwk(private_key: ec.EllipticCurvePrivateKey) -> dict:
    """私钥对应的公钥 JWK（仅公钥字段）。"""
    nums = private_key.public_key().public_numbers()
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": _coordinate(nums.x),
        "y": _coordinate(nums.y),
    }


def _kid_for(private_key: ec.EllipticCurvePrivateKey) -> str:
    """按 RFC 7638 计算 P-256 公钥的指纹作为 kid。"""
    jwk = _public_jwk(private_key)
    canonical = json.dumps(jwk, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(canonical.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


@dataclass(frozen=True)
class SigningKey:
    """一把签名钥匙：kid、私钥对象与生成时间。"""

    kid: str
    private_key: ec.EllipticCurvePrivateKey
    created_at: float


class KeyRing:
    """管理一个目录里的 ES256 钥匙集合。"""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self._lock = threading.Lock()

    def _load_all(self) -> list[SigningKey]:
        """扫描目录，按生成顺序返回全部钥匙（不含生成动作）。"""
        keys: list[SigningKey] = []
        if not self.directory.is_dir():
            return keys
        for path in sorted(self.directory.glob("*.pem")):
            created = path.name.split("-", 1)[0]
            try:
                created_at = float(created) / 1000.0
            except ValueError:
                continue
            private_key = load_pem_private_key(path.read_bytes(), password=None)
            if not isinstance(private_key, ec.EllipticCurvePrivateKey):
                continue
            keys.append(SigningKey(_kid_for(private_key), private_key, created_at))
        return keys

    def _generate(self) -> SigningKey:
        """生成新钥匙并以 0600 权限写入目录。"""
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        private_key = ec.generate_private_key(ec.SECP256R1())
        # 时间戳必须大于已有的每一把，否则同一毫秒内（或时钟回拨后）生成的新钥匙不会排在最后
        latest = max((int(p.name.split("-", 1)[0]) for p in self.directory.glob("*.pem")
                      if p.name.split("-", 1)[0].isdigit()), default=0)
        stamp = max(int(time.time() * 1000), latest + 1)
        key = SigningKey(_kid_for(private_key), private_key, stamp / 1000)
        name = f"{stamp:0{_TIMESTAMP_WIDTH}d}-{key.kid}.pem"
        path = self.directory / name
        pem = private_key.private_bytes(
            Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
        )
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, pem)
        finally:
            os.close(fd)
        self.directory.chmod(0o700)
        path.chmod(0o600)
        return key

    def list_keys(self) -> list[SigningKey]:
        """列出全部钥匙，旧的在前。"""
        with self._lock:
            return self._load_all()

    def signing_key(self) -> SigningKey:
        """返回当前用于签名的钥匙；目录为空时自动生成第一把。

        每次现读目录：命令行轮换后，运行中的服务不重启就改用新钥匙。
        """
        with self._lock:
            keys = self._load_all()
            return keys[-1] if keys else self._generate()

    def jwks(self) -> dict:
        """全部公钥的 JWKS 文档（RFC 7517），只含公钥字段。"""
        with self._lock:
            keys = self._load_all()
        return {"keys": [
            {**_public_jwk(key.private_key), "kid": key.kid, "alg": "ES256", "use": "sig"}
            for key in keys
        ]}

    def sign_access_token(self, claims: dict) -> str:
        """用最新钥匙以 ES256 签发访问令牌（RFC 9068 头部）。"""
        key = self.signing_key()
        return jwt.encode(
            claims, key.private_key, algorithm="ES256",
            headers={"typ": "at+jwt", "kid": key.kid},
        )

    def rotate(self) -> str:
        """生成新钥匙并切换为签名钥匙，返回新 kid。"""
        with self._lock:
            return self._generate().kid


_rings: dict[Path, KeyRing] = {}


def _default_ring() -> KeyRing:
    """config.HUB_OAUTH_KEY_DIR 对应的钥匙环。"""
    directory = Path(config.HUB_OAUTH_KEY_DIR)
    return _rings.setdefault(directory, KeyRing(directory))


def signing_key() -> SigningKey:
    return _default_ring().signing_key()


def jwks() -> dict:
    return _default_ring().jwks()


def sign_access_token(claims: dict) -> str:
    return _default_ring().sign_access_token(claims)


def rotate() -> str:
    return _default_ring().rotate()


def main(argv: list[str]) -> int:
    """命令行入口：rotate 生成新钥匙，list 列出已有钥匙。"""
    if len(argv) != 2 or argv[1] not in ("rotate", "list"):
        print("用法：python -m hub_oauth_keys rotate|list", file=sys.stderr)
        return 2
    if argv[1] == "rotate":
        kid = _default_ring().rotate()
        print(f"已生成新签名钥匙：{kid}")
        return 0
    keys = _default_ring().list_keys()
    if not keys:
        print("（暂无钥匙，首次使用时自动生成）")
    for key in keys:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(key.created_at))
        print(f"{stamp}  {key.kid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

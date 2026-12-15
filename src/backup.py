"""단일 인스턴스용 암호화 백업. 복구는 정지 중 새 경로에만 허용."""

import base64
import gzip
import os
import shutil
import sqlite3
import struct
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .store import Blocked, Store, now


def secret():
    encoded = os.environ["BACKUP_ENCRYPTION_KEY"].strip().encode("ascii")
    key = base64.b64decode(
        encoded + b"=" * (-len(encoded) % 4), altchars=b"-_", validate=True
    )
    if len(key) != 32:
        raise ValueError("32-byte key required")
    return key


def backup(store):
    root = Path(store.path).parent / "backups"
    root.mkdir(mode=0o700, exist_ok=True)
    day = now()
    target = root / f"{day:%Y%m%d}.aes"
    nonce = os.urandom(12)
    cipher = Cipher(algorithms.AES(secret()), modes.GCM(nonce)).encryptor()
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        copy = Path(tmp) / "copy.db"
        with sqlite3.connect(store.path) as src, sqlite3.connect(copy) as dst:
            src.backup(dst, pages=64)
            generation = dst.execute(
                "SELECT coalesce(max(id),0) FROM erasures"
            ).fetchone()[0]
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise Blocked("DB 무결성 오류")
        src.close()
        dst.close()
        raw = Path(tmp) / "copy.gz"
        with copy.open("rb") as f, gzip.open(raw, "wb", compresslevel=2) as z:
            shutil.copyfileobj(f, z, 65536)
        header = struct.pack(">Q", generation) + nonce
        cipher.authenticate_additional_data(header)
        output = Path(tmp) / "copy.aes"
        with raw.open("rb") as f, output.open("wb") as out:
            out.write(header)
            while data := f.read(65536):
                out.write(cipher.update(data))
            out.write(cipher.finalize() + cipher.tag)
        if output.stat().st_size > 100 * 1024**2:
            raise Blocked("백업 용량 초과")
        os.replace(output, target)
    files = sorted(root.glob("????????.aes"), reverse=True)
    keep = set(files[:7])
    from datetime import datetime

    for fmt, count in (("%G-%V", 4), ("%Y-%m", 3)):
        seen = set()
        for f in files:
            key = datetime.strptime(f.stem, "%Y%m%d").strftime(fmt)
            if key not in seen and len(seen) < count:
                seen.add(key)
                keep.add(f)
    used = 0
    for f in files:
        if f not in keep or used + f.stat().st_size > 100 * 1024**2:
            f.unlink()
        else:
            used += f.stat().st_size
    return target


def restore(source, destination, current):
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError(destination)
    generation = current.query("SELECT coalesce(max(id),0) FROM erasures")[0][0]
    with (
        tempfile.TemporaryDirectory(dir=destination.parent) as tmp,
        Path(source).open("rb") as f,
    ):
        header = f.read(20)
        if struct.unpack(">Q", header[:8])[0] != generation:
            raise Blocked("기억 삭제 전 백업은 복구할 수 없어.")
        length = f.seek(-16, 2) - 20
        cipher = Cipher(
            algorithms.AES(secret()), modes.GCM(header[8:], f.read(16))
        ).decryptor()
        cipher.authenticate_additional_data(header)
        f.seek(20)
        raw = Path(tmp) / "raw"
        with raw.open("wb") as out:
            while length > 0:
                block = f.read(min(length, 65536))
                out.write(cipher.update(block))
                length -= len(block)
            out.write(cipher.finalize())
        copy = Path(tmp) / "db"
        with gzip.open(raw, "rb") as z, copy.open("wb") as out:
            shutil.copyfileobj(z, out, 65536)
        recovered = Store(copy)
        recovered.purge()
        if recovered.query("PRAGMA integrity_check") != [("ok",)]:
            raise Blocked("백업 검증 실패")
        recovered.query("UPDATE config SET paused=1")
        os.link(copy, destination)

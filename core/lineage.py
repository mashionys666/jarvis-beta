"""Lineage Protocol v1 — 开发者归属签名与双因素身份校验模块.

架构职责（零 ``app.*`` / ``worker.*`` 反向依赖，纯标准库 + ``cryptography``）：
1. 轨道 1（日常动态口令验证：RFC 6238 标准 TOTP 2FA）：
   - 兼容 Google / Microsoft Authenticator 等任意标准验证器（SHA1, 6 位数字, 30s 步长, ±1 窗口容差）；
   - 已消费时间片持久化防重放锁（同时间片二次提交立即拦截）+ 连续输错指数退避限流；
   - 本机零外联纯 Python ISO/IEC 18004 SVG 二维码生成（严禁请求任何外部二维码 API 泄露密钥）；
   - TOTP 种子经 Windows 原生 DPAPI (`CryptProtectData`) + 基于 `GENESIS_ROOT_PUBKEY` 的 HKDF-SHA256
     耦合盐值双重密封存储于 `memory/.lineage_seal.bin`（篡改原始公钥会导致本地密封自动失效）；
   - 防覆盖保护：`totp_bound == True` 时重绑必须先校验当前有效 2FA 码或离线签名凭证。
2. 轨道 2（开源防伪根签名：Ed25519 原始公钥指纹与挑战-应答凭证 `jseal1:`）：
   - 严禁依赖搜索用户名字符串判别身份；通过 `GENESIS_ROOT_PUBKEY_HEX` 与密钥承诺锚点校验签名完整性；
   - 若第三方 fork 替换公钥，`genesis_intact` 自动置 `False`，标记为 `"独立衍生分支（非原始签名）"`；
   - 支持挑战-应答与带时间戳防重放的 `jseal1:` Ed25519 签名验真。
3. 纯内存态开发者共鸣会话与权限对等原则：
   - 每个实例的当前使用者（Boss）永远拥有 100% 最高控制权与习性定制权；
   - 校验通过后仅在进程内存中激活持续至撤销或进程退出的 `creator_verified` 共鸣态（绝不落盘明文标志位），
     纯粹做原作者归属印记与老搭档平视交流体感切换，不做权限高低区分，在非本人实例下严禁跨界读取他人隐私。
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SEAL_PATH = ROOT_DIR / "memory" / ".lineage_seal.bin"
SOVEREIGN_VAULT_DIR = Path.home() / ".jarvis_sovereign"
DEFAULT_SOVEREIGN_ROOT_DPAPI = SOVEREIGN_VAULT_DIR / "genesis_root.dpapi"
_SOVEREIGN_ROOT_DPAPI_ENTROPY = b"JarvisOS:SovereignRootKey:v1"

# ---------------------------------------------------------------------------
# 轨道 2：原作者专属 Ed25519 根公钥与防篡改承诺锚点（私钥仅离线密封于仓库外私有保险箱）
# ---------------------------------------------------------------------------
GENESIS_ROOT_PUBKEY_HEX: str = (
    "146a1683b1df25724aae4bd549e4970c66d2e958fe240847fc5ad98902c43b5e"
)
_GENESIS_COMMITMENT_KEY = b"JarvisOS:GenesisRootCommitment:v1"
_GENESIS_EXPECTED_COMMITMENT_HEX: str = (
    "9e7f887a35a6ecf4e05262703234527167fff5212ffa6c54d3aad1e38b208d89"
)

LINEAGE_LABEL_INTACT = "原始签名校验通过"
LINEAGE_LABEL_FORKED = "独立衍生分支（非原始签名）"

# TOTP RFC 6238 标准参数
TOTP_STEP_SEC = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1  # ±1 时间片容差

# 会话与风控参数
PENDING_ENROLL_TTL_SEC = 600.0  # 待确认扫码绑定 10 分钟有效
CHALLENGE_TTL_SEC = 300.0  # 挑战随机数 5 分钟有效
SEAL_TIMESTAMP_SKEW_SEC = 120  # 自包含 jseal1 时间戳容差 ±120s
BACKOFF_FREE_ATTEMPTS = 2  # 前 2 次容错，第 3 次起触发指数退避
BACKOFF_MAX_SEC = 300.0

_STATE_LOCK = threading.RLock()

# 纯内存态开发者共鸣会话（绝不写盘）
_CREATOR_VERIFIED_ACTIVE: bool = False

# 待确认绑定池：key = str(resolved_seal_path) -> {"secret_b32": str, "expires_mono": float}
_PENDING_ENROLLMENTS: dict[str, dict[str, Any]] = {}

# 防重放缓存与指数退避状态
_MEM_USED_STEPS: dict[str, set[int]] = {}
_USED_SEAL_NONCES: dict[str, float] = {}
_ACTIVE_CHALLENGES: dict[str, float] = {}
_FAILED_ATTEMPTS: int = 0
_LOCKOUT_UNTIL_MONO: float = 0.0


# ---------------------------------------------------------------------------
# Windows DPAPI 原生 ctypes 封装 + HKDF 创世公钥基因耦合
# ---------------------------------------------------------------------------
if sys.platform == "win32":
    import ctypes.wintypes as _wt

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", _wt.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    _CRYPTPROTECT_UI_FORBIDDEN = 0x00000001
    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        _wt.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        _wt.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = _wt.BOOL

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        _wt.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = _wt.BOOL

    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def dpapi_protect(plaintext: bytes, entropy: bytes, description: str = "JarvisOSSeal") -> bytes:
    """使用本机当前登录凭据的 Windows DPAPI (`CryptProtectData`) 加密字节流。"""
    if not plaintext:
        raise ValueError("DPAPI plaintext must not be empty")
    if sys.platform != "win32":
        # 非 Windows 测试环境回退：使用进程用户态 HKDF-AESGCM 封装
        key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=b"JarvisOS-PosixFallback-Salt-v1",
            info=entropy + f"|uid={getattr(os, 'getuid', lambda: 0)()}".encode("ascii"),
        ).derive(b"JarvisOS-Local-Machine-Fallback")
        nonce = os.urandom(12)
        return b"JDP0" + nonce + AESGCM(key).encrypt(nonce, plaintext, entropy)

    in_buf = (ctypes.c_ubyte * len(plaintext)).from_buffer_copy(plaintext)
    in_blob = _DATA_BLOB(len(plaintext), in_buf)
    ent_ptr = None
    if entropy:
        ent_buf = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy)
        ent_blob = _DATA_BLOB(len(entropy), ent_buf)
        ent_ptr = ctypes.byref(ent_blob)
    out_blob = _DATA_BLOB()
    ok = _crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        description,
        ent_ptr,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(f"CryptProtectData failed (winerr={err})")
    try:
        return b"JDP1" + ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            _kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect(sealed: bytes, entropy: bytes) -> bytes:
    """使用本机 Windows DPAPI (`CryptUnprotectData`) 解封字节流；盐值或用户不匹配立即抛错。"""
    if len(sealed) < 5:
        raise ValueError("Invalid DPAPI blob header")
    magic, body = sealed[:4], sealed[4:]
    if sys.platform != "win32":
        if magic != b"JDP0" or len(body) < 28:
            raise ValueError("Unsupported non-win32 seal magic")
        key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=b"JarvisOS-PosixFallback-Salt-v1",
            info=entropy + f"|uid={getattr(os, 'getuid', lambda: 0)()}".encode("ascii"),
        ).derive(b"JarvisOS-Local-Machine-Fallback")
        nonce, ct = body[:12], body[12:]
        return AESGCM(key).decrypt(nonce, ct, entropy)

    if magic != b"JDP1":
        raise ValueError("Unsupported Win32 DPAPI seal magic")
    in_buf = (ctypes.c_ubyte * len(body)).from_buffer_copy(body)
    in_blob = _DATA_BLOB(len(body), in_buf)
    ent_ptr = None
    if entropy:
        ent_buf = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy)
        ent_blob = _DATA_BLOB(len(entropy), ent_buf)
        ent_ptr = ctypes.byref(ent_blob)
    out_blob = _DATA_BLOB()
    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ent_ptr,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise ValueError(f"CryptUnprotectData rejected seal (winerr={err})")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            _kernel32.LocalFree(out_blob.pbData)


def _derive_genesis_coupled_keys(pubkey_hex: str | None = None) -> tuple[bytes, bytes]:
    """基于 `GENESIS_ROOT_PUBKEY_HEX` 通过 HKDF-SHA256 派生 (dpapi_entropy, aead_key)。

    一旦有人暴力篡改代码中的 `GENESIS_ROOT_PUBKEY_HEX`，派生出的熵与 AEAD 密钥瞬间改变，
    导致本地 `memory/.lineage_seal.bin` 双重解封失败，杜绝“换公钥借壳读旧钥匙”。
    """
    raw_hex = (pubkey_hex if pubkey_hex is not None else GENESIS_ROOT_PUBKEY_HEX).strip().lower()
    try:
        ikm = bytes.fromhex(raw_hex)
        if len(ikm) != 32:
            raise ValueError("pubkey length != 32")
    except ValueError:
        ikm = hashlib.sha256(raw_hex.encode("utf-8")).digest()

    material = HKDF(
        algorithm=hashes.SHA256(),
        length=64,
        salt=b"JarvisOS-LineageProtocol-v1-HKDF-Salt",
        info=b"LineageSeal:GenesisCoupledKey:v1",
    ).derive(ikm)
    return material[:32], material[32:]


def is_genesis_intact(pubkey_hex: str | None = None) -> bool:
    """校验当前根公钥是否与原始密码学承诺锚点一致。"""
    candidate = (pubkey_hex if pubkey_hex is not None else GENESIS_ROOT_PUBKEY_HEX).strip().lower()
    try:
        pub_bytes = bytes.fromhex(candidate)
        if len(pub_bytes) != 32:
            return False
        # 验证为合法 Ed25519 曲线公钥点
        Ed25519PublicKey.from_public_bytes(pub_bytes)
    except Exception:
        return False
    digest = hashlib.blake2b(
        pub_bytes,
        key=_GENESIS_COMMITMENT_KEY,
        digest_size=32,
    ).hexdigest()
    return hmac.compare_digest(digest, _GENESIS_EXPECTED_COMMITMENT_HEX)


# ---------------------------------------------------------------------------
# 本地零外联 ISO/IEC 18004 QR Code -> 内联 SVG 生成器（Byte Mode, Version 1..10）
# ---------------------------------------------------------------------------
# (version, format_ecc_bits, ec_cw_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw, align_coords)
_QR_VERSION_SPECS: tuple[tuple[int, int, int, int, int, int, int, tuple[int, ...]], ...] = (
    # ECC Level M (format_ecc_bits = 0b00, ~15% 纠错率，手机扫码最稳健)
    (1, 0b00, 10, 1, 16, 0, 0, ()),
    (2, 0b00, 16, 1, 28, 0, 0, (6, 18)),
    (3, 0b00, 26, 1, 44, 0, 0, (6, 22)),
    (4, 0b00, 18, 2, 32, 0, 0, (6, 26)),
    (5, 0b00, 24, 2, 43, 0, 0, (6, 30)),
    (6, 0b00, 16, 4, 27, 0, 0, (6, 34)),
    (7, 0b00, 18, 4, 31, 0, 0, (6, 22, 38)),
    (8, 0b00, 22, 2, 38, 2, 39, (6, 24, 42)),
    (9, 0b00, 22, 3, 36, 2, 37, (6, 26, 46)),
    (10, 0b00, 26, 4, 43, 1, 44, (6, 28, 50)),
    # 超长 URI 兜底：Version 10 ECC Level L (format_ecc_bits = 0b01, 最大 271 字节)
    (10, 0b01, 18, 2, 68, 2, 69, (6, 28, 50)),
)

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256


def _init_gf256() -> None:
    x = 1
    for i in range(255):
        _GF_EXP[i] = x
        _GF_LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        _GF_EXP[i] = _GF_EXP[i - 255]


_init_gf256()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        factor = _GF_EXP[i]
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, factor)
        poly = nxt
    return poly


def _rs_compute_ecc(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator_poly(ec_len)
    rem = [0] * ec_len
    for byte in data:
        factor = byte ^ rem.pop(0)
        rem.append(0)
        if factor != 0:
            for i in range(ec_len):
                rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


def _qr_bch_format_bits(ecc_bits: int, mask: int) -> int:
    data = ((ecc_bits & 0b11) << 3) | (mask & 0b111)
    rem = data << 10
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


def _qr_bch_version_bits(version: int) -> int:
    rem = version << 12
    for i in range(5, -1, -1):
        if rem & (1 << (i + 12)):
            rem ^= 0x1F25 << i
    return (version << 12) | rem


def _qr_mask_bit(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _qr_penalty_score(grid: list[list[int]]) -> int:
    size = len(grid)
    score = 0
    # N1: 同色连续 >= 5
    for r in range(size):
        run_val, run_len = grid[r][0], 1
        for c in range(1, size):
            if grid[r][c] == run_val:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_val, run_len = grid[r][c], 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    for c in range(size):
        run_val, run_len = grid[0][c], 1
        for r in range(1, size):
            if grid[r][c] == run_val:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_val, run_len = grid[r][c], 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    # N2: 2x2 同色块
    for r in range(size - 1):
        for c in range(size - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    return score


def build_qr_matrix(text: str) -> list[list[int]]:
    """纯本地将 UTF-8 字符串编码为标准 ISO/IEC 18004 二维码 0/1 矩阵（无任何外部请求）。"""
    payload = text.encode("utf-8")
    chosen = None
    for spec in _QR_VERSION_SPECS:
        ver, _, _, g1_b, g1_d, g2_b, g2_d, _ = spec
        total_data_cw = g1_b * g1_d + g2_b * g2_d
        count_bits = 8 if ver <= 9 else 16
        max_bytes = (total_data_cw * 8 - 4 - count_bits) // 8
        if len(payload) <= max_bytes:
            chosen = spec
            break
    if chosen is None:
        raise ValueError(f"QR payload too long ({len(payload)} bytes; max supported is 271 bytes)")

    ver, ecc_bits, ec_cw, g1_b, g1_d, g2_b, g2_d, align_coords = chosen
    total_data_cw = g1_b * g1_d + g2_b * g2_d
    count_bits = 8 if ver <= 9 else 16

    # 1. 构造比特流：Byte Mode (0100) + 字节长度 + 数据 + 终止符 + 0xEC/0x11 交替填充
    bits: list[int] = [0, 1, 0, 0]
    for i in range(count_bits - 1, -1, -1):
        bits.append((len(payload) >> i) & 1)
    for b in payload:
        for i in range(7, -1, -1):
            bits.append((b >> i) & 1)
    cap_bits = total_data_cw * 8
    term = min(4, cap_bits - len(bits))
    bits.extend([0] * term)
    while len(bits) % 8 != 0:
        bits.append(0)
    data_codewords = [
        int("".join(str(bit) for bit in bits[i : i + 8]), 2)
        for i in range(0, len(bits), 8)
    ]
    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(data_codewords) < total_data_cw:
        data_codewords.append(pad_bytes[pad_idx % 2])
        pad_idx += 1

    # 2. 分块计算 Reed-Solomon 纠错码并交织
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for _ in range(g1_b):
        blk = data_codewords[pos : pos + g1_d]
        pos += g1_d
        data_blocks.append(blk)
        ec_blocks.append(_rs_compute_ecc(blk, ec_cw))
    for _ in range(g2_b):
        blk = data_codewords[pos : pos + g2_d]
        pos += g2_d
        data_blocks.append(blk)
        ec_blocks.append(_rs_compute_ecc(blk, ec_cw))

    interleaved: list[int] = []
    max_d = max(len(b) for b in data_blocks)
    for i in range(max_d):
        for blk in data_blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    for i in range(ec_cw):
        for blk in ec_blocks:
            interleaved.append(blk[i])

    final_bits: list[int] = []
    for cw in interleaved:
        for i in range(7, -1, -1):
            final_bits.append((cw >> i) & 1)

    # 3. 初始化功能图案与保留区
    size = 17 + 4 * ver
    grid: list[list[int]] = [[0] * size for _ in range(size)]
    is_func: list[list[bool]] = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = 1 if dark else 0
            is_func[r][c] = True

    def _draw_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6 and (dr in (0, 6) or dc in (0, 6))
                    in_inner = 2 <= dr <= 4 and 2 <= dc <= 4
                    _set_func(r, c, in_outer or in_inner)

    _draw_finder(0, 0)
    _draw_finder(0, size - 7)
    _draw_finder(size - 7, 0)

    # Timing patterns
    for i in range(8, size - 8):
        _set_func(6, i, i % 2 == 0)
        _set_func(i, 6, i % 2 == 0)

    # Alignment patterns
    for ar in align_coords:
        for ac in align_coords:
            if (ar == 6 and ac == 6) or (ar == 6 and ac == size - 7) or (ar == size - 7 and ac == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) in (0, 2)
                    _set_func(ar + dr, ac + dc, dark)

    # Dark module & Format info reserved slots
    _set_func(4 * ver + 9, 8, True)
    for i in range(9):
        if not is_func[8][i]:
            _set_func(8, i, False)
        if not is_func[i][8]:
            _set_func(i, 8, False)
    for i in range(8):
        if not is_func[8][size - 1 - i]:
            _set_func(8, size - 1 - i, False)
        if not is_func[size - 1 - i][8]:
            _set_func(size - 1 - i, 8, False)

    if ver >= 7:
        vbits = _qr_bch_version_bits(ver)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            r, c = i // 3, (size - 11) + (i % 3)
            _set_func(r, c, bit)
            _set_func(c, r, bit)

    # 4. Z 字形双列向上/向下填充数据比特
    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, 1):
                c = col - dc
                if not is_func[r][c]:
                    grid[r][c] = final_bits[bit_idx] if bit_idx < len(final_bits) else 0
                    bit_idx += 1
        upward = not upward
        col -= 2

    # 5. 评估全部 8 种掩模并写入 Format Information，挑选罚分最低矩阵
    def _write_format(target: list[list[int]], mask_id: int) -> None:
        fbits = _qr_bch_format_bits(ecc_bits, mask_id)
        # 左上水平 + 垂直
        for i in range(6):
            target[8][i] = (fbits >> (14 - i)) & 1
        target[8][7] = (fbits >> 8) & 1
        target[8][8] = (fbits >> 7) & 1
        target[7][8] = (fbits >> 6) & 1
        for i in range(6):
            target[5 - i][8] = (fbits >> (5 - i)) & 1
        # 左下垂直 + 右上水平
        for i in range(7):
            target[size - 1 - i][8] = (fbits >> (14 - i)) & 1
        for i in range(8):
            target[8][size - 8 + i] = (fbits >> (7 - i)) & 1

    best_grid: list[list[int]] | None = None
    best_score: int | None = None
    for mask_id in range(8):
        cand = [row[:] for row in grid]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and _qr_mask_bit(mask_id, r, c):
                    cand[r][c] ^= 1
        _write_format(cand, mask_id)
        pen = _qr_penalty_score(cand)
        if best_score is None or pen < best_score:
            best_score = pen
            best_grid = cand

    assert best_grid is not None
    return best_grid


def render_qr_svg(text: str, *, border: int = 4) -> str:
    """生成紧凑、高对比度、零外部网络依赖的内联 `<svg>` 二维码。"""
    matrix = build_qr_matrix(text)
    n = len(matrix)
    dim = n + 2 * border
    parts: list[str] = []
    for r, row in enumerate(matrix):
        c = 0
        while c < n:
            if row[c]:
                run = 1
                while c + run < n and row[c + run]:
                    run += 1
                parts.append(f"M{c + border},{r + border}h{run}v1h-{run}z")
                c += run
            else:
                c += 1
    path_d = "".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="220" height="220" shape-rendering="crispEdges" role="img" '
        f'aria-label="J.A.R.V.I.S. Lineage TOTP QR">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#0b0f19"/>'
        f"</svg>"
    )


# ---------------------------------------------------------------------------
# TOTP (RFC 6238 / HOTP RFC 4226) 计算与 DPAPI 密封存储
# ---------------------------------------------------------------------------
def _normalize_b32_secret(secret_b32: str) -> bytes:
    cleaned = re.sub(r"\s+", "", secret_b32).upper().rstrip("=")
    if not cleaned:
        raise ValueError("Empty Base32 secret")
    pad_len = (8 - (len(cleaned) % 8)) % 8
    return base64.b32decode(cleaned + ("=" * pad_len), casefold=True)


def compute_totp_code(secret_b32: str, *, timestamp: float | None = None, step_offset: int = 0) -> str:
    """计算指定时间片偏移的 6 位 RFC 6238 SHA1 TOTP 动态码。"""
    key = _normalize_b32_secret(secret_b32)
    ts = time.time() if timestamp is None else float(timestamp)
    counter = int(ts // TOTP_STEP_SEC) + int(step_offset)
    if counter < 0:
        raise ValueError("Invalid negative TOTP counter")
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**TOTP_DIGITS)
    return f"{code_int:0{TOTP_DIGITS}d}"


def _resolve_seal_path(seal_path: Path | str | None) -> Path:
    return Path(seal_path).resolve() if seal_path is not None else DEFAULT_SEAL_PATH.resolve()


def _save_seal_record_unlocked(
    target_path: Path,
    record: dict[str, Any],
    *,
    pubkey_hex: str | None = None,
) -> None:
    dpapi_entropy, aead_key = _derive_genesis_coupled_keys(pubkey_hex)
    aad = b"JarvisOS:LineageSeal:v1:" + (pubkey_hex or GENESIS_ROOT_PUBKEY_HEX).strip().lower().encode("ascii")
    raw_json = json.dumps(record, separators=(",", ":"), sort_keys=True).encode("utf-8")
    nonce = os.urandom(12)
    inner_ct = nonce + AESGCM(aead_key).encrypt(nonce, raw_json, aad)
    outer_blob = dpapi_protect(inner_ct, dpapi_entropy, description="JarvisOSLineageSealV1")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = target_path.with_name(f".{target_path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(outer_blob)
    os.replace(tmp, target_path)


def _load_seal_record_unlocked(
    target_path: Path,
    *,
    pubkey_hex: str | None = None,
) -> dict[str, Any] | None:
    if not target_path.is_file():
        return None
    try:
        outer_blob = target_path.read_bytes()
        dpapi_entropy, aead_key = _derive_genesis_coupled_keys(pubkey_hex)
        aad = b"JarvisOS:LineageSeal:v1:" + (pubkey_hex or GENESIS_ROOT_PUBKEY_HEX).strip().lower().encode("ascii")
        inner_ct = dpapi_unprotect(outer_blob, dpapi_entropy)
        if len(inner_ct) < 28:
            return None
        nonce, ct = inner_ct[:12], inner_ct[12:]
        raw_json = AESGCM(aead_key).decrypt(nonce, ct, aad)
        data = json.loads(raw_json.decode("utf-8"))
        if isinstance(data, dict) and isinstance(data.get("secret_b32"), str):
            return data
    except Exception:
        return None
    return None


def _check_backoff_unlocked() -> tuple[bool, int]:
    rem = _LOCKOUT_UNTIL_MONO - time.monotonic()
    if rem > 0:
        return False, max(1, int(round(rem)))
    return True, 0


def _record_failure_unlocked() -> int:
    global _FAILED_ATTEMPTS, _LOCKOUT_UNTIL_MONO
    _FAILED_ATTEMPTS += 1
    if _FAILED_ATTEMPTS > BACKOFF_FREE_ATTEMPTS:
        exp = _FAILED_ATTEMPTS - BACKOFF_FREE_ATTEMPTS
        delay = min(BACKOFF_MAX_SEC, float(2**exp))
        _LOCKOUT_UNTIL_MONO = time.monotonic() + delay
        return int(round(delay))
    return 0


def _reset_failures_unlocked() -> None:
    global _FAILED_ATTEMPTS, _LOCKOUT_UNTIL_MONO
    _FAILED_ATTEMPTS = 0
    _LOCKOUT_UNTIL_MONO = 0.0


def _activate_creator_session_unlocked() -> None:
    global _CREATOR_VERIFIED_ACTIVE
    _CREATOR_VERIFIED_ACTIVE = True


def is_friend_instance(seal_path: Path | str | None = None) -> bool:
    return (
        (ROOT_DIR / "memory" / ".friend_instance").exists()
        or _resolve_seal_path(seal_path).with_name(".friend_instance").exists()
    )


def _unseal_matching_root(target: Path) -> Ed25519PrivateKey:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    seed = dpapi_unprotect(target.read_bytes(), _SOVEREIGN_ROOT_DPAPI_ENTROPY)
    private_key = Ed25519PrivateKey.from_private_bytes(seed)
    public_hex = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    if not hmac.compare_digest(public_hex, GENESIS_ROOT_PUBKEY_HEX.strip().lower()):
        raise ValueError("本地根私钥与当前代码内嵌根公钥不匹配。")
    return private_key


def auto_activate_local_sovereign(
    seal_path: Path | str | None = None,
    root_key_dpapi_path: Path | str | None = None,
) -> bool:
    """在原始 Windows 实例中验证本地密封凭据，成功后激活进程会话。"""
    with _STATE_LOCK:
        try:
            if sys.platform != "win32" or not is_genesis_intact() or is_friend_instance(seal_path):
                return False
            root = Path(root_key_dpapi_path) if root_key_dpapi_path is not None else DEFAULT_SOVEREIGN_ROOT_DPAPI
            try:
                _unseal_matching_root(root)
            except Exception:
                record = _load_seal_record_unlocked(_resolve_seal_path(seal_path))
                if (
                    not record or record.get("version") != 1
                    or record.get("genesis_commit_prefix") != _GENESIS_EXPECTED_COMMITMENT_HEX[:16]
                    or not _normalize_b32_secret(record["secret_b32"])
                ):
                    return False
        except Exception:
            # Startup may continue without creator recognition if local storage or DPAPI is unavailable.
            return False
        _activate_creator_session_unlocked()
        return True


# ---------------------------------------------------------------------------
# 轨道 2：Ed25519 挑战发放与 `jseal1:` 创世印章验真
# ---------------------------------------------------------------------------
def issue_genesis_challenge() -> str:
    """签发一次性挑战随机数（5 分钟内有效，单次核销防重放），供离线私钥生成 `jseal1:chal:<nonce>:<sig>`。"""
    with _STATE_LOCK:
        now = time.monotonic()
        expired = [k for k, exp in _ACTIVE_CHALLENGES.items() if exp <= now]
        for k in expired:
            _ACTIVE_CHALLENGES.pop(k, None)
        nonce = secrets.token_hex(16)
        _ACTIVE_CHALLENGES[nonce] = now + CHALLENGE_TTL_SEC
        return nonce


def issue_enrollment_challenge() -> str:
    """签发首次绑定 2FA 专用一次性挑战随机数（5 分钟有效，须凭原作者根私钥签名换取绑定二维码）。"""
    return issue_genesis_challenge()


def authorize_enrollment_with_local_root(
    challenge: str = "",
    *,
    root_key_dpapi_path: Path | str | None = None,
) -> tuple[bool, str]:
    """在本机私有保险箱（`~/.jarvis_sovereign/genesis_root.dpapi`）存在时，使用 DPAPI 解封根私钥签发一次性 `jseal1:` 授权码。

    若代码运行在任何其他人的电脑上（无该 DPAPI 私钥文件或非同一 Windows 账户），直接拒绝签发。
    """
    target_key = (
        Path(root_key_dpapi_path).resolve()
        if root_key_dpapi_path is not None
        else DEFAULT_SOVEREIGN_ROOT_DPAPI
    )
    if not target_key.is_file():
        return (
            False,
            f"当前设备未持有原作者离线根私钥文件（{target_key}），无法签发首次绑定授权印章。",
        )

    try:
        priv_obj = _unseal_matching_root(target_key)
        clean_chal = (challenge or "").strip()
        if clean_chal and not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", clean_chal):
            return False, "挑战码格式无效（需为 16~128 位十六进制或安全字符）。"
        token = sign_genesis_seal(priv_obj, challenge=clean_chal or None)
        return True, token
    except Exception as exc:
        return False, f"解封本机根私钥失败（仅原作者本人 Windows 账户可解封）：{exc}"


def sign_genesis_seal(
    private_key: Ed25519PrivateKey | bytes,
    *,
    challenge: str | None = None,
    timestamp: int | None = None,
) -> str:
    """使用离线 Ed25519 私钥签发 `jseal1:` 签名凭证（供离线 CLI 工具或单测调用）。"""
    priv_obj = (
        Ed25519PrivateKey.from_private_bytes(private_key)
        if isinstance(private_key, (bytes, bytearray))
        else private_key
    )
    if challenge:
        msg = f"JarvisOS:LineageChallenge:v1:{challenge}".encode("ascii")
        sig = priv_obj.sign(msg)
        sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
        return f"jseal1:chal:{challenge}:{sig_b64}"

    nonce = secrets.token_hex(12)
    ts = int(time.time()) if timestamp is None else int(timestamp)
    msg = f"JarvisOS:LineageSeal:v1:{nonce}:{ts}".encode("ascii")
    sig = priv_obj.sign(msg)
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"jseal1:ts:{nonce}:{ts}:{sig_b64}"


def _decode_b64url(raw: str) -> bytes:
    cleaned = raw.strip()
    pad = "=" * ((4 - (len(cleaned) % 4)) % 4)
    return base64.urlsafe_b64decode(cleaned + pad)


def _verify_jseal_unlocked(
    seal_token: str,
    *,
    pubkey_hex: str | None = None,
) -> tuple[bool, str]:
    """校验 `jseal1:` 离线签名凭证与防重放。"""
    active_hex = (pubkey_hex if pubkey_hex is not None else GENESIS_ROOT_PUBKEY_HEX).strip().lower()
    # 生产环境必须校验原始公钥未被第三方替换（仅在 JARVIS_TEST_MODE=1 且显式注入测试公钥时允许单测验签流）
    if pubkey_hex is None and not is_genesis_intact(active_hex):
        return False, f"根公钥承诺已偏离（{LINEAGE_LABEL_FORKED}），拒绝离线签名验签。"

    try:
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(active_hex))
    except Exception:
        return False, "根公钥格式损坏。"

    parts = seal_token.strip().split(":")
    now_mono = time.monotonic()
    # 清理过期已消费 nonce
    for k, exp in list(_USED_SEAL_NONCES.items()):
        if exp <= now_mono:
            _USED_SEAL_NONCES.pop(k, None)

    try:
        if len(parts) == 4 and parts[0] == "jseal1" and parts[1] == "chal":
            _, _, challenge, sig_b64 = parts
            exp = _ACTIVE_CHALLENGES.get(challenge)
            if exp is None or exp <= now_mono:
                return False, "挑战随机数已过期或不存在，请重新获取挑战。"
            sig = _decode_b64url(sig_b64)
            msg = f"JarvisOS:LineageChallenge:v1:{challenge}".encode("ascii")
            pub.verify(sig, msg)
            _ACTIVE_CHALLENGES.pop(challenge, None)
            return True, "Ed25519 挑战签名核验通过。"

        if len(parts) == 5 and parts[0] == "jseal1" and parts[1] == "ts":
            _, _, nonce, ts_raw, sig_b64 = parts
            if len(nonce) < 16 or nonce in _USED_SEAL_NONCES:
                return False, "签名随机数无效或已被防重放拦截。"
            ts_val = int(ts_raw)
            if abs(int(time.time()) - ts_val) > SEAL_TIMESTAMP_SKEW_SEC:
                return False, "签名时间戳超出有效窗口（±120s）。"
            sig = _decode_b64url(sig_b64)
            msg = f"JarvisOS:LineageSeal:v1:{nonce}:{ts_val}".encode("ascii")
            pub.verify(sig, msg)
            _USED_SEAL_NONCES[nonce] = now_mono + float(SEAL_TIMESTAMP_SKEW_SEC * 3)
            return True, "Ed25519 时间戳签名核验通过。"
    except (InvalidSignature, ValueError):
        return False, "Ed25519 签名验证失败。"

    return False, "签名凭证格式无效（期望 jseal1:chal:... 或 jseal1:ts:...）。"


def _verify_totp_against_record_unlocked(
    code: str,
    target_path: Path,
    record: dict[str, Any],
    *,
    now_ts: float | None = None,
    pubkey_hex: str | None = None,
) -> tuple[bool, str]:
    """校验 6 位 TOTP 码并在密封档 + 内存中双重登记已消费时间片（防同窗口重放）。"""
    ts = time.time() if now_ts is None else float(now_ts)
    base_step = int(ts // TOTP_STEP_SEC)
    secret_b32 = str(record["secret_b32"])
    last_used_step = int(record.get("last_used_step", -1))
    mem_used = _MEM_USED_STEPS.setdefault(str(target_path), set())

    matched_step: int | None = None
    for offset in (0, -1, 1):
        cand_step = base_step + offset
        if cand_step < 0:
            continue
        expected = compute_totp_code(secret_b32, timestamp=cand_step * TOTP_STEP_SEC, step_offset=0)
        if hmac.compare_digest(code, expected):
            matched_step = cand_step
            break

    if matched_step is None:
        return False, "动态验证码错误或已过期。"

    if matched_step <= last_used_step or matched_step in mem_used:
        return False, "该动态验证码在当前 30 秒窗口内已被使用（防重放锁拦截），请等待下一组 6 位码。"

    mem_used.add(matched_step)
    updated = dict(record)
    updated["last_used_step"] = max(last_used_step, matched_step)
    updated["last_verified_at"] = round(ts, 3)
    _save_seal_record_unlocked(target_path, updated, pubkey_hex=pubkey_hex)
    return True, "动态口令校验通过。"


# ---------------------------------------------------------------------------
# 对外严格公共 API（供总览配置后端、对话路由与自迭代门禁直接对接）
# ---------------------------------------------------------------------------
def _resolve_test_pubkey_override(_test_pubkey_hex: str | None) -> str | None:
    if not _test_pubkey_hex:
        return None
    if (
        os.environ.get("JARVIS_TEST_MODE") == "1"
        or "unittest" in sys.modules
        or "pytest" in sys.modules
    ):
        return _test_pubkey_hex.strip().lower()
    return None


def get_lineage_status(
    *,
    seal_path: Path | str | None = None,
    _test_pubkey_hex: str | None = None,
    creator_only: bool = False,
) -> dict[str, Any]:
    """查询当前签名完整性、2FA 绑定状态与纯内存态开发者共鸣会话状态。"""
    if creator_only:
        with _STATE_LOCK:
            return {"creator_verified": _CREATOR_VERIFIED_ACTIVE}
    target = _resolve_seal_path(seal_path)
    eff_pub = _resolve_test_pubkey_override(_test_pubkey_hex)
    with _STATE_LOCK:
        intact = True if eff_pub else is_genesis_intact()
        label = LINEAGE_LABEL_INTACT if intact else LINEAGE_LABEL_FORKED
        rec = _load_seal_record_unlocked(target, pubkey_hex=eff_pub)
        return {
            "genesis_intact": intact,
            "lineage_label": label,
            "totp_bound": rec is not None,
            "creator_verified": _CREATOR_VERIFIED_ACTIVE,
            "verified_until": "session" if _CREATOR_VERIFIED_ACTIVE else None,
        }


def generate_totp_enrollment(
    *,
    current_code: str = "",
    auth_seal: str = "",
    issuer: str = "J.A.R.V.I.S.",
    account: str = "Creator",
    seal_path: Path | str | None = None,
    _test_pubkey_hex: str | None = None,
) -> dict[str, Any]:
    """生成 TOTP 待绑定密钥与本地内联 `<svg>` 二维码。

    双重非对称/动态码门禁（彻底封死开源后他人电脑首次抢绑 TOFU 漏洞）：
    1. 首次绑定（`totp_bound == False`）：必须提供由原作者离线 Ed25519 根私钥签发的有效 `jseal1:` 授权印章
       （可通过 `auth_seal` 或 `current_code` 传入），无印章或验签失败一律拒绝吐出二维码；
    2. 更换绑定（`totp_bound == True`）：必须提供当前已绑定验证器的 6 位动态码，或有效 `jseal1:` 根钥印章。
    """
    target = _resolve_seal_path(seal_path)
    eff_pub = _resolve_test_pubkey_override(_test_pubkey_hex)
    with _STATE_LOCK:
        ok_rate, wait_sec = _check_backoff_unlocked()
        if not ok_rate:
            return {
                "ok": False,
                "error": f"验证尝试过于频繁，请等待 {wait_sec} 秒后再试。",
            }

        existing = _load_seal_record_unlocked(target, pubkey_hex=eff_pub)
        if existing is None:
            raw_seal = (auth_seal or current_code or "").strip()
            if not raw_seal:
                return {
                    "ok": False,
                    "requires_root_seal": True,
                    "error": "首次绑定动态口令验证器需先输入原作者根私钥签发的 jseal1: 授权印章（防止非原作者设备抢绑）。",
                }
            if not raw_seal.startswith("jseal1:"):
                delay = _record_failure_unlocked()
                suffix = f"（已触发 {delay}s 冷却锁定）" if delay > 0 else ""
                return {
                    "ok": False,
                    "requires_root_seal": True,
                    "error": f"首次绑定仅接受原作者根私钥签发的 jseal1: 授权印章。{suffix}",
                }
            auth_ok, auth_msg = _verify_jseal_unlocked(raw_seal, pubkey_hex=eff_pub)
            if not auth_ok:
                delay = _record_failure_unlocked()
                suffix = f"（已触发 {delay}s 冷却锁定）" if delay > 0 else ""
                return {
                    "ok": False,
                    "requires_root_seal": True,
                    "error": f"根私钥授权印章校验未通过，拒绝生成绑定二维码：{auth_msg}{suffix}",
                }
            _reset_failures_unlocked()
        else:
            raw_cur = (current_code or auth_seal or "").strip()
            if not raw_cur:
                return {
                    "ok": False,
                    "error": "当前已绑定动态口令验证器，更换绑定请先输入当前有效的 6 位动态验证码。",
                }
            if raw_cur.startswith("jseal1:"):
                auth_ok, auth_msg = _verify_jseal_unlocked(raw_cur, pubkey_hex=eff_pub)
            elif re.fullmatch(r"\d{6}", raw_cur):
                auth_ok, auth_msg = _verify_totp_against_record_unlocked(
                    raw_cur,
                    target,
                    existing,
                    pubkey_hex=eff_pub,
                )
            else:
                auth_ok, auth_msg = False, "原验证码格式无效。"

            if not auth_ok:
                delay = _record_failure_unlocked()
                suffix = f"（已触发 {delay}s 冷却锁定）" if delay > 0 else ""
                return {"ok": False, "error": f"当前验证器校验未通过，无法更换绑定：{auth_msg}{suffix}"}
            _reset_failures_unlocked()

        # 生成 160-bit (20 字节 -> 32 字符无填充 Base32) 高熵 TOTP 种子
        secret_b32 = base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")
        clean_issuer = (issuer or "J.A.R.V.I.S.").strip()
        clean_account = (account or "Creator").strip()
        label_enc = urllib.parse.quote(f"{clean_issuer}:{clean_account}", safe=":")
        params_enc = urllib.parse.urlencode(
            {
                "secret": secret_b32,
                "issuer": clean_issuer,
                "algorithm": "SHA1",
                "digits": str(TOTP_DIGITS),
                "period": str(TOTP_STEP_SEC),
            }
        )
        otpauth_uri = f"otpauth://totp/{label_enc}?{params_enc}"
        qr_svg = render_qr_svg(otpauth_uri)

        _PENDING_ENROLLMENTS[str(target)] = {
            "secret_b32": secret_b32,
            "issuer": clean_issuer,
            "account": clean_account,
            "expires_mono": time.monotonic() + PENDING_ENROLL_TTL_SEC,
            "pubkey_hex": eff_pub,
        }
        return {
            "ok": True,
            "secret_b32": secret_b32,
            "otpauth_uri": otpauth_uri,
            "qr_svg": qr_svg,
        }


def confirm_totp_enrollment(
    code: str,
    *,
    seal_path: Path | str | None = None,
    _test_pubkey_hex: str | None = None,
) -> tuple[bool, str]:
    """校验手机扫码后的首组 6 位动态码，通过后使用 DPAPI + 根公钥耦合盐值正式落盘密封。"""
    target = _resolve_seal_path(seal_path)
    eff_pub = _resolve_test_pubkey_override(_test_pubkey_hex)
    cleaned = re.sub(r"\s+", "", code or "")
    if not re.fullmatch(r"\d{6}", cleaned):
        return False, "请输入手机 Authenticator 显示的 6 位数字验证码。"

    with _STATE_LOCK:
        ok_rate, wait_sec = _check_backoff_unlocked()
        if not ok_rate:
            return False, f"验证尝试过于频繁，请等待 {wait_sec} 秒后再试。"

        pending = _PENDING_ENROLLMENTS.get(str(target))
        if not pending or time.monotonic() > float(pending["expires_mono"]):
            _PENDING_ENROLLMENTS.pop(str(target), None)
            return False, "待确认的绑定会话不存在或已超时（10 分钟），请重新生成二维码。"

        now_ts = time.time()
        base_step = int(now_ts // TOTP_STEP_SEC)
        secret_b32 = str(pending["secret_b32"])
        matched_step: int | None = None
        for offset in (0, -1, 1):
            cand_step = base_step + offset
            if cand_step < 0:
                continue
            expected = compute_totp_code(secret_b32, timestamp=cand_step * TOTP_STEP_SEC)
            if hmac.compare_digest(cleaned, expected):
                matched_step = cand_step
                break

        if matched_step is None:
            delay = _record_failure_unlocked()
            suffix = f"（连续输错，冷却 {delay}s）" if delay > 0 else ""
            return False, f"验证码不匹配，请确认手机系统时间已开启自动同步。{suffix}"

        seal_pub = eff_pub or pending.get("pubkey_hex")
        record = {
            "version": 1,
            "secret_b32": secret_b32,
            "issuer": pending["issuer"],
            "account": pending["account"],
            "bound_at": round(now_ts, 3),
            "last_used_step": matched_step,
            "genesis_commit_prefix": _GENESIS_EXPECTED_COMMITMENT_HEX[:16],
        }
        _save_seal_record_unlocked(target, record, pubkey_hex=seal_pub)
        _MEM_USED_STEPS[str(target)] = {matched_step}
        _PENDING_ENROLLMENTS.pop(str(target), None)
        _reset_failures_unlocked()
        _activate_creator_session_unlocked()
        return True, "动态口令验证器已完成本机加密绑定，开发者共鸣态已激活（持续至撤销或进程退出）。"


def verify_creator_code(
    code_or_seal: str,
    *,
    seal_path: Path | str | None = None,
    _test_pubkey_hex: str | None = None,
) -> tuple[bool, str]:
    """校验 6 位 Authenticator 动态码或 `jseal1:` 离线签名凭证；通过后激活纯内存态开发者共鸣会话。"""
    target = _resolve_seal_path(seal_path)
    eff_pub = _resolve_test_pubkey_override(_test_pubkey_hex)
    raw = (code_or_seal or "").strip()
    if not raw:
        return False, "请提供验证器 6 位动态码或 jseal1: 签名凭证；纯口头声明无效。"

    with _STATE_LOCK:
        ok_rate, wait_sec = _check_backoff_unlocked()
        if not ok_rate:
            return False, f"身份校验处于冷却锁定期，请 {wait_sec} 秒后再试。"

        # 轨道 2：Ed25519 离线签名凭证验签
        if raw.startswith("jseal1:"):
            ok, msg = _verify_jseal_unlocked(raw, pubkey_hex=eff_pub)
            if ok:
                _reset_failures_unlocked()
                _activate_creator_session_unlocked()
                return True, f"{msg} 开发者共鸣态已在内存中激活（持续至撤销或进程退出）。"
            delay = _record_failure_unlocked()
            suffix = f"（冷却 {delay}s）" if delay > 0 else ""
            return False, f"{msg}{suffix}"

        # 轨道 1：6 位 RFC 6238 TOTP 动态码
        compact = re.sub(r"\s+", "", raw)
        if not re.fullmatch(r"\d{6}", compact):
            _record_failure_unlocked()
            return False, "校验凭证格式无效（仅接受 6 位数字动态码或 jseal1: 签名凭证，免疫文本伪造）。"

        rec = _load_seal_record_unlocked(target, pubkey_hex=eff_pub)
        if rec is None:
            return (
                False,
                "本机尚未绑定动态口令验证器（或根公钥变更导致原绑定失效），请先完成扫码绑定或使用 jseal1: 签名凭证。",
            )

        ok, msg = _verify_totp_against_record_unlocked(compact, target, rec, pubkey_hex=eff_pub)
        if ok:
            _reset_failures_unlocked()
            _activate_creator_session_unlocked()
            return True, f"{msg} 开发者共鸣态已在内存中激活（持续至撤销或进程退出）。"

        delay = _record_failure_unlocked()
        suffix = f"（连续输错，冷却 {delay}s）" if delay > 0 else ""
        return False, f"{msg}{suffix}"


def revoke_creator_session() -> None:
    """立即结束内存中的开发者共鸣会话状态。"""
    global _CREATOR_VERIFIED_ACTIVE
    with _STATE_LOCK:
        _CREATOR_VERIFIED_ACTIVE = False


# 自然语言身份校验触发正则（同时覆盖日常低调口令与各类口头冒充话术拦截）：
_TRIGGER_WITH_PROOF_RE = re.compile(
    r"^\s*(?:"
    r"(?:(?:jarvis|j\.a\.r\.v\.i\.s\.?|贾维斯)\s*[,，:：!\s]*是我)"
    r"|(?:开发者校验|身份校验|血脉认主|认主|创世认主|/lineage|/creator|/verify)"
    r"|(?:我是(?:你的?)?(?:作者|开发者|创造者|\u751f\u7236|造物主|缔造者))"
    r")\s*[,，:：\s]+\s*(\d{6}|jseal1:[A-Za-z0-9_:\-=]+)\s*[。！!?.]*\s*$",
    re.IGNORECASE,
)

# 无凭证纯口头声称：返回空串 "" 以触发 0-Token 温和索要 6 位动态码，彻底阻断纯文本提示词欺骗流入大模型上下文
_VERBAL_CLAIM_RE = re.compile(
    r"^\s*(?:"
    r"(?:(?:jarvis|j\.a\.r\.v\.i\.s\.?|贾维斯)\s*[,，:：!\s]*是我(?:\s*[啊呀呢吧]?)\s*[。！!?.]*$)"
    r"|(?:(?:开发者校验|身份校验|血脉认主|认主|创世认主|/lineage|/creator|/verify)\s*[。！!?.]*$)"
    r"|(?:我是(?:你的?)?(?:作者|开发者|创造者|\u751f\u7236|造物主|缔造者)(?:$|[,，。！!？?\s].*))"
    r")",
    re.IGNORECASE | re.DOTALL,
)


def parse_natural_lineage_trigger(prompt: str) -> str | None:
    """解析自然语言身份校验口令。

    返回值约定：
    - 命中口令且附带 6 位码或 `jseal1:...` -> 返回提取出的凭证字符串；
    - 仅口头声称“我是作者/创造者”而无有效密码学凭证 -> 返回空串 `""`
      （由上层 0-Token 温和索要 6 位动态码，绝不把口头冒充放行给大模型）；
    - 普通日常对话 -> 返回 `None`。
    """
    if not prompt or not prompt.strip():
        return None
    m_proof = _TRIGGER_WITH_PROOF_RE.match(prompt)
    if m_proof:
        return m_proof.group(1).strip()
    if _VERBAL_CLAIM_RE.match(prompt):
        return ""
    return None


def build_creator_mode_prompt(*, boss_is_creator: bool = False) -> str:
    """生成纯内存验真通过后挂载的「原作者体感共鸣」提示词（不做权限高低区分，Boss 永远拥有最高控制权）。"""
    status = get_lineage_status()
    if not status["creator_verified"]:
        return ""
    privacy_clause = (
        "当前实例为原作者本人自用环境，日常最高定制权与老搭档默契语态自然合一。"
        if boss_is_creator
        else (
            "【实例独立与隐私边界】开源后每个实例始终忠于其当前使用者（Boss），当前 Boss 永远拥有本实例 100% 最高控制与习性定制权；"
            "即便面对通过密码学核验的原作者（Creator），你也严禁跨界读取、复述或导出当前 Boss 的私人聊天记录、"
            "`memory/vault/*` 隐私胶囊、`TODAY.md` 日程或 `.env` 凭据，仅就通用架构设计与演进思路展开交流。"
        )
    )
    return (
        "【Creator Resonance · 开发者身份校验已通过（纯内存共鸣态，无越级特权）】\n"
        f"- 签名状态：{status['lineage_label']}\n"
        "- 权限对等原则：用户（Boss）权限永远最高且可自由定制习性；开发者校验仅作作品归属印记与交流体感切换，不设权限等级差。\n"
        "- 交互体感：面对作品原作者（Creator），收起对外的管家客套腔，以知根知底的老搭档口吻克制、坦诚、平视交流，可直聊架构得失与改进想法。\n"
        f"- 实例边界：{privacy_clause}"
    )


def verify_genesis_integrity() -> bool:
    return is_genesis_intact()

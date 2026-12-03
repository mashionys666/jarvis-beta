"""企业微信接收消息服务器回调加解密（WXBizMsgCrypt 标准 AES-256-CBC + SHA1 验签，纯 cryptography 实现）."""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import string
import struct
import xml.etree.ElementTree as ET
from collections import deque

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def generate_wecom_callback_credentials() -> tuple[str, str]:
    """生成符合企业微信官方规范的 Token（24位字母数字）与 EncodingAESKey（严格43位字母数字）。"""
    alphabet = string.ascii_letters + string.digits
    token = "".join(secrets.choice(alphabet) for _ in range(24))
    while True:
        aes_key = "".join(secrets.choice(alphabet) for _ in range(43))
        try:
            raw = base64.b64decode(aes_key + "=")
            if len(raw) == 32:
                return token, aes_key
        except Exception:
            continue


def _sha1_signature(token: str, timestamp: str, nonce: str, encrypt_str: str) -> str:
    items = sorted([token, timestamp, nonce, encrypt_str])
    return hashlib.sha1("".join(items).encode("utf-8")).hexdigest()


def _aes_decrypt(encoding_aes_key: str, cipher_b64: str) -> tuple[bytes, str]:
    key = base64.b64decode(encoding_aes_key.strip() + "=")
    if len(key) != 32:
        raise ValueError("Invalid EncodingAESKey length")
    iv = key[:16]
    cipher_bytes = base64.b64decode(cipher_b64)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(cipher_bytes) + decryptor.finalize()
    pad_len = padded[-1]
    if pad_len < 1 or pad_len > 32:
        raise ValueError("Invalid PKCS#7 padding")
    content = padded[:-pad_len]
    msg_len = struct.unpack(">I", content[16:20])[0]
    plain = content[20 : 20 + msg_len]
    receive_id = content[20 + msg_len :].decode("utf-8", errors="replace")
    return plain, receive_id


def _aes_encrypt(encoding_aes_key: str, plain_bytes: bytes, receive_id: str) -> str:
    """仅供本地自测构造加密包使用。"""
    key = base64.b64decode(encoding_aes_key.strip() + "=")
    iv = key[:16]
    rand16 = os.urandom(16)
    raw = rand16 + struct.pack(">I", len(plain_bytes)) + plain_bytes + receive_id.encode("utf-8")
    pad_len = 32 - (len(raw) % 32)
    padded = raw + bytes([pad_len] * pad_len)
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode("ascii")


def verify_echostr(
    token: str,
    encoding_aes_key: str,
    corp_id: str,
    msg_signature: str,
    timestamp: str,
    nonce: str,
    echostr: str,
) -> str:
    """校验企业微信 GET 回调 URL 验证请求，返回解密后的明文 echostr。"""
    expect = _sha1_signature(token, timestamp, nonce, echostr)
    if expect != msg_signature:
        raise ValueError("Signature mismatch")
    plain, recv_id = _aes_decrypt(encoding_aes_key, echostr)
    if corp_id and recv_id != corp_id:
        raise ValueError(f"CorpID mismatch: {recv_id}")
    return plain.decode("utf-8", errors="replace")


_SEEN_MSG_IDS: deque[str] = deque(maxlen=200)


def parse_encrypted_post(
    token: str,
    encoding_aes_key: str,
    corp_id: str,
    msg_signature: str,
    timestamp: str,
    nonce: str,
    raw_xml: bytes,
) -> dict[str, str] | None:
    """解密并解析用户在个人微信独立栏发给 Jarvis 的消息（带 MsgId 幂等去重防 5s 重试重发）。"""
    outer = ET.fromstring(raw_xml.decode("utf-8", errors="replace"))
    enc_node = outer.find("Encrypt")
    if enc_node is None or not enc_node.text:
        return None
    enc_text = enc_node.text.strip()
    if _sha1_signature(token, timestamp, nonce, enc_text) != msg_signature:
        raise ValueError("POST signature mismatch")
    plain_xml, recv_id = _aes_decrypt(encoding_aes_key, enc_text)
    if corp_id and recv_id != corp_id:
        raise ValueError("POST CorpID mismatch")

    inner = ET.fromstring(plain_xml.decode("utf-8", errors="replace"))
    info = {child.tag: (child.text or "").strip() for child in inner}
    msg_id = info.get("MsgId", "")
    if msg_id:
        if msg_id in _SEEN_MSG_IDS:
            return None
        _SEEN_MSG_IDS.append(msg_id)
    return info

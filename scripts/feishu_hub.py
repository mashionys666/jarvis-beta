#!/usr/bin/env python3
r"""
Jarvis OS — 飞书全套中枢（云文档创建/读取/追加编辑 + 云空间文件上传 + 原生发图/发任意文件/发消息）

纯 Python 标准库实现（零重型 SDK 依赖），凭据仅从本地 .env 读取：
  FEISHU_APP_ID=cli_xxxxxx
  FEISHU_APP_SECRET=xxxxxx
  FEISHU_RECEIVE_ID=oc_xxx 或 ou_xxx（可选：首次给机器人发一句话后运行 `setup-check` 可自动识别写入！）
  FEISHU_RECEIVE_ID_TYPE=chat_id      （默认自动按前缀识别：oc_->chat_id, ou_->open_id, 含@->email）
  FEISHU_FOLDER_TOKEN=fldcnxxxxxx     （可选：默认保存云文档/上传云盘的目标文件夹 token）

用法示例：
  py -3 scripts/feishu_hub.py setup-check
  py -3 scripts/feishu_hub.py send-text --text "Sir，报告已生成。"
  py -3 scripts/feishu_hub.py send-image --path "D:\...\retro.png" [--caption "高清复古照"]
  py -3 scripts/feishu_hub.py send-file --path "D:\...\plan.docx"
  py -3 scripts/feishu_hub.py doc-create --title "论文修改大纲" [--file content.md | --content "# 一级标题\n正文"] [--send-link]
  py -3 scripts/feishu_hub.py doc-read --doc "https://xxx.feishu.cn/docx/doxcnXXXX"
  py -3 scripts/feishu_hub.py doc-append --doc "doxcnXXXX" --content "## 新增章节\n- 要点一"
  py -3 scripts/feishu_hub.py drive-upload --path "D:\...\data.xlsx" [--folder fldcnXXXX]
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.identity import get_agent_display_name, get_owner_title
from core.settings import resolve_writable_env_file
from app.config import load_dotenv  # noqa: E402
from scripts.blackbox_trim import append_blackbox  # noqa: E402

FEISHU_API = "https://open.feishu.cn/open-apis"
TOKEN_CACHE_FILE = ROOT_DIR / "scripts" / ".feishu_token_cache.json"
DOC_ID_RE = re.compile(r"(?:docx/|wiki/|docs/)?([A-Za-z0-9]{20,32})")
INLINE_BOLD_RE = re.compile(r"(\*\*.+?\*\*)")

# 绕过本机可能残留的失效 HTTP 代理，直连国内飞书接口
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _api_json(
    method: str,
    path: str,
    token: str | None = None,
    payload: dict | None = None,
    query: dict[str, str] | None = None,
    timeout: int = 25,
) -> dict:
    url = f"{FEISHU_API}{path}"
    if query:
        url = f"{url}?{urllib.parse.urlencode(query)}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"飞书 HTTP {exc.code} ({path}): {raw[:240]}") from exc
    if res.get("code", 0) != 0:
        raise RuntimeError(f"飞书接口报错 code={res.get('code')} ({path}): {res.get('msg')}")
    return res


def _api_multipart(
    path: str,
    token: str,
    fields: dict[str, str],
    file_field: str,
    file_path: Path,
    timeout: int = 60,
) -> dict:
    if not file_path.is_file():
        raise FileNotFoundError(f"本地文件不存在：{file_path}")
    boundary = f"----JarvisFeishu{uuid.uuid4().hex}"
    body = bytearray()

    for k, v in fields.items():
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        body.extend(f"{v}\r\n".encode("utf-8"))

    mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    file_bytes = file_path.read_bytes()
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'.encode("utf-8")
    )
    body.extend(f"Content-Type: {mime}\r\n\r\n".encode("utf-8"))
    body.extend(file_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    req = urllib.request.Request(
        f"{FEISHU_API}{path}",
        data=bytes(body),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"飞书上传 HTTP {exc.code} ({path}): {raw[:240]}") from exc
    if res.get("code", 0) != 0:
        raise RuntimeError(f"飞书上传失败 code={res.get('code')} ({path}): {res.get('msg')}")
    return res


def get_tenant_token(force_refresh: bool = False) -> str:
    load_dotenv()
    app_id = os.environ.get("FEISHU_APP_ID", "").strip()
    app_secret = os.environ.get("FEISHU_APP_SECRET", "").strip()
    if not (app_id and app_secret):
        raise RuntimeError("未配置飞书凭据：请在 .env 中填写 FEISHU_APP_ID 与 FEISHU_APP_SECRET。")

    if not force_refresh and TOKEN_CACHE_FILE.exists():
        try:
            cached = json.loads(TOKEN_CACHE_FILE.read_text(encoding="utf-8"))
            if cached.get("app_id") == app_id and float(cached.get("expires_at", 0)) > time.time() + 120:
                return str(cached["token"])
        except Exception:
            pass

    res = _api_json(
        "POST",
        "/auth/v3/tenant_access_token/internal",
        payload={"app_id": app_id, "app_secret": app_secret},
    )
    tok = str(res["tenant_access_token"])
    exp = time.time() + int(res.get("expire", 7200))
    try:
        TOKEN_CACHE_FILE.write_text(
            json.dumps({"app_id": app_id, "token": tok, "expires_at": exp}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass
    return tok


def _save_env_key(key: str, val: str) -> None:
    os.environ[key] = val
    target = resolve_writable_env_file()
    if target is None:
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        txt = target.read_text(encoding="utf-8") if target.exists() else ""
        if f"{key}=" in txt:
            lines = [f"{key}={val}" if ln.startswith(f"{key}=") else ln for ln in txt.splitlines()]
            target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        else:
            target.write_text(txt.rstrip() + f"\n{key}={val}\n", encoding="utf-8")
    except OSError:
        pass


def resolve_receiver(token: str) -> tuple[str, str]:
    """解析默认飞书接收对象 (receive_id_type, receive_id)；支持手机号/邮箱反查单聊 open_id 或从群聊自动提取。"""
    load_dotenv()
    rid = os.environ.get("FEISHU_RECEIVE_ID", "").strip()
    rtype = os.environ.get("FEISHU_RECEIVE_ID_TYPE", "").strip()
    if rid:
        if not rtype:
            if rid.startswith("oc_"):
                rtype = "chat_id"
            elif rid.startswith("ou_"):
                rtype = "open_id"
            elif "@" in rid:
                rtype = "email"
            else:
                rtype = "open_id"
        return rtype, rid

    # 路径 A：若已开通 contact:user.id:readonly，直接通过 .env 中的 MAIL_USER 提取手机号/邮箱定位本人单聊 open_id
    mail_user = os.environ.get("MAIL_USER", "").strip()
    mobiles: list[str] = []
    emails: list[str] = []
    if mail_user:
        emails.append(mail_user)
        local_part = mail_user.split("@")[0]
        if re.fullmatch(r"1\d{10}", local_part):
            mobiles.append(local_part)
    if mobiles or emails:
        try:
            b_res = _api_json(
                "POST",
                "/contact/v3/users/batch_get_id",
                token=token,
                query={"user_id_type": "open_id"},
                payload={"mobiles": mobiles, "emails": emails},
            )
            u_list = (b_res.get("data") or {}).get("user_list") or []
            for item in u_list:
                uid = str(item.get("user_id") or "").strip()
                if uid:
                    _save_env_key("FEISHU_USER_OPEN_ID", uid)
                    _save_env_key("FEISHU_RECEIVE_ID", uid)
                    _save_env_key("FEISHU_RECEIVE_ID_TYPE", "open_id")
                    return "open_id", uid
        except Exception:
            pass

    # 路径 B：自动扫描机器人所在群会话，并顺手提取群内人类成员的 open_id（无需额外通讯录权限即可打通单聊+云文档赋权！）
    res = _api_json("GET", "/im/v1/chats", token=token, query={"page_size": "20"})
    items = (res.get("data") or {}).get("items") or []
    if items:
        chat_id = str(items[0]["chat_id"])
        try:
            m_res = _api_json(
                "GET",
                f"/im/v1/chats/{chat_id}/members",
                token=token,
                query={"member_id_type": "open_id"},
            )
            for mem in (m_res.get("data") or {}).get("items") or []:
                mid = str(mem.get("member_id") or "").strip()
                if mid.startswith("ou_"):
                    _save_env_key("FEISHU_USER_OPEN_ID", mid)
                    _save_env_key("FEISHU_RECEIVE_ID", mid)
                    _save_env_key("FEISHU_RECEIVE_ID_TYPE", "open_id")
                    return "open_id", mid
        except Exception:
            pass
        _save_env_key("FEISHU_RECEIVE_ID", chat_id)
        _save_env_key("FEISHU_RECEIVE_ID_TYPE", "chat_id")
        return "chat_id", chat_id

    raise RuntimeError(
        f"飞书单聊需最后一步定位你的 ID（二选一）：① 点开 https://open.feishu.cn/app/cli_ab8f92fdea7cdbf6/auth?q=contact:user.id:readonly 勾选开通并发布版本；② 或直接在飞书建一个只有你和 {get_agent_display_name()} 的小群。"
    )


# === 1. 飞书原生消息 / 高清图 / 任意文件发送 ===


def send_feishu_text(text: str) -> dict:
    tok = get_tenant_token()
    rtype, rid = resolve_receiver(tok)
    res = _api_json(
        "POST",
        "/im/v1/messages",
        token=tok,
        query={"receive_id_type": rtype},
        payload={
            "receive_id": rid,
            "msg_type": "text",
            "content": json.dumps({"text": text}, ensure_ascii=False),
        },
    )
    append_blackbox("飞书发送消息", f"- to: `{rtype}:{rid}`\n- text: {text[:100]}")
    return res


def send_feishu_image(image_path: Path, caption: str = "") -> dict:
    tok = get_tenant_token()
    rtype, rid = resolve_receiver(tok)
    up = _api_multipart(
        "/im/v1/images",
        token=tok,
        fields={"image_type": "message"},
        file_field="image",
        file_path=image_path,
    )
    image_key = str((up.get("data") or {})["image_key"])
    if caption.strip():
        send_feishu_text(caption.strip())
    res = _api_json(
        "POST",
        "/im/v1/messages",
        token=tok,
        query={"receive_id_type": rtype},
        payload={
            "receive_id": rid,
            "msg_type": "image",
            "content": json.dumps({"image_key": image_key}, ensure_ascii=False),
        },
    )
    append_blackbox("飞书发送原图", f"- path: `{image_path}`\n- image_key: `{image_key}`")
    return res


def _feishu_file_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext in (".doc", ".docx"):
        return "doc"
    if ext in (".xls", ".xlsx", ".csv"):
        return "xls"
    if ext in (".ppt", ".pptx"):
        return "ppt"
    if ext == ".mp4":
        return "mp4"
    if ext == ".opus":
        return "opus"
    return "stream"


def send_feishu_file(file_path: Path, caption: str = "") -> dict:
    tok = get_tenant_token()
    rtype, rid = resolve_receiver(tok)
    up = _api_multipart(
        "/im/v1/files",
        token=tok,
        fields={"file_type": _feishu_file_type(file_path), "file_name": file_path.name},
        file_field="file",
        file_path=file_path,
    )
    file_key = str((up.get("data") or {})["file_key"])
    if caption.strip():
        send_feishu_text(caption.strip())
    res = _api_json(
        "POST",
        "/im/v1/messages",
        token=tok,
        query={"receive_id_type": rtype},
        payload={
            "receive_id": rid,
            "msg_type": "file",
            "content": json.dumps({"file_key": file_key}, ensure_ascii=False),
        },
    )
    append_blackbox("飞书发送文件", f"- path: `{file_path}`\n- file_key: `{file_key}`")
    return res


# === 2. 飞书云文档（Docx v1）创建、赋权、读取、Markdown 排版追加与块更新 ===


def extract_doc_id(doc_ref: str) -> str:
    s = doc_ref.strip().rstrip("/")
    if "/" in s:
        s = s.split("/")[-1].split("?")[0]
    m = DOC_ID_RE.search(s)
    if not m:
        raise ValueError(f"无法解析飞书文档 ID：{doc_ref}")
    return m.group(1)


def _parse_inline_elements(text: str) -> list[dict]:
    """将含 **加粗** 的行解析为飞书 Docx text_run 元素列表。"""
    if not text:
        return [{"text_run": {"content": ""}}]
    elements: list[dict] = []
    for part in INLINE_BOLD_RE.split(text):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            elements.append({"text_run": {"content": part[2:-2], "text_element_style": {"bold": True}}})
        else:
            elements.append({"text_run": {"content": part}})
    return elements or [{"text_run": {"content": text}}]


def markdown_to_docx_blocks(md_text: str) -> list[dict]:
    """将轻量 Markdown（# / ## / ### / - / 1. / ```代码块``` / 普通段落）转换为飞书 Docx Block 数组。"""
    blocks: list[dict] = []
    in_code = False
    code_lines: list[str] = []

    for raw in md_text.splitlines():
        s = raw.rstrip()
        if s.strip().startswith("```"):
            if in_code:
                blocks.append(
                    {
                        "block_type": 14,
                        "code": {
                            "elements": [{"text_run": {"content": "\n".join(code_lines)}}],
                            "style": {"language": 1, "wrap": True},
                        },
                    }
                )
                code_lines.clear()
                in_code = False
            else:
                in_code = True
            continue

        if in_code:
            code_lines.append(s)
            continue

        stripped = s.strip()
        if not stripped:
            continue
        if stripped.startswith("# "):
            blocks.append({"block_type": 3, "heading1": {"elements": _parse_inline_elements(stripped[2:].strip())}})
        elif stripped.startswith("## "):
            blocks.append({"block_type": 4, "heading2": {"elements": _parse_inline_elements(stripped[3:].strip())}})
        elif stripped.startswith("### "):
            blocks.append({"block_type": 5, "heading3": {"elements": _parse_inline_elements(stripped[4:].strip())}})
        elif stripped.startswith(("- ", "* ", "• ")):
            blocks.append({"block_type": 12, "bullet": {"elements": _parse_inline_elements(stripped[2:].strip())}})
        elif re.match(r"^\d+\.\s+", stripped):
            item_txt = re.sub(r"^\d+\.\s+", "", stripped)
            blocks.append({"block_type": 13, "ordered": {"elements": _parse_inline_elements(item_txt)}})
        else:
            blocks.append({"block_type": 2, "text": {"elements": _parse_inline_elements(stripped)}})

    if code_lines:
        blocks.append(
            {
                "block_type": 14,
                "code": {
                    "elements": [{"text_run": {"content": "\n".join(code_lines)}}],
                    "style": {"language": 1, "wrap": True},
                },
            }
        )
    return blocks


def _grant_doc_access_if_possible(tok: str, doc_id: str) -> None:
    """自动开放组织内可编辑权限，并为已配置的 open_id/email 赋 full_access，防止机器人建文档后老板点开显示无权限。"""
    try:
        _api_json(
            "PATCH",
            f"/drive/v1/permissions/{doc_id}/public",
            token=tok,
            query={"type": "docx"},
            payload={"external_access_entity": "open", "security_entity": "anyone_can_view", "link_share_entity": "tenant_editable"},
        )
    except Exception:
        pass

    user_oid = os.environ.get("FEISHU_USER_OPEN_ID", "").strip()
    if not user_oid:
        rid = os.environ.get("FEISHU_RECEIVE_ID", "").strip()
        if rid.startswith("ou_"):
            user_oid = rid
    if user_oid:
        try:
            _api_json(
                "POST",
                f"/drive/v1/permissions/{doc_id}/members",
                token=tok,
                query={"type": "docx"},
                payload={"member_type": "openid", "member_id": user_oid, "perm": "full_access", "type": "user"},
            )
        except Exception:
            pass


def create_feishu_doc(title: str, content: str = "", folder_token: str | None = None, send_link: bool = False) -> tuple[str, str]:
    tok = get_tenant_token()
    load_dotenv()
    folder = (folder_token or os.environ.get("FEISHU_FOLDER_TOKEN", "")).strip()
    payload: dict[str, str] = {"title": title}
    if folder:
        payload["folder_token"] = folder

    res = _api_json("POST", "/docx/v1/documents", token=tok, payload=payload)
    doc_info = (res.get("data") or {}).get("document") or {}
    doc_id = str(doc_info["document_id"])
    _grant_doc_access_if_possible(tok, doc_id)

    if content.strip():
        append_feishu_doc(doc_id, content, token=tok)

    url = f"https://feishu.cn/docx/{doc_id}"
    append_blackbox("飞书新建云文档", f"- title: {title}\n- doc_id: `{doc_id}`\n- url: {url}")
    if send_link:
        try:
            send_feishu_text(f"Sir，已为您创建并排好飞书云文档《{title}》：\n{url}")
        except Exception:
            pass
    return doc_id, url


def append_feishu_doc(doc_ref: str, content: str, token: str | None = None) -> int:
    tok = token or get_tenant_token()
    doc_id = extract_doc_id(doc_ref)
    blocks = markdown_to_docx_blocks(content)
    if not blocks:
        return 0
    # 飞书单次最多插入 50 个子块，按 45 块安全分批
    for idx in range(0, len(blocks), 45):
        chunk = blocks[idx : idx + 45]
        _api_json(
            "POST",
            f"/docx/v1/documents/{doc_id}/blocks/{doc_id}/children",
            token=tok,
            payload={"children": chunk},
        )
    append_blackbox("飞书追加云文档内容", f"- doc_id: `{doc_id}`\n- blocks_added: {len(blocks)}")
    return len(blocks)


def read_feishu_doc(doc_ref: str) -> str:
    tok = get_tenant_token()
    doc_id = extract_doc_id(doc_ref)
    res = _api_json("GET", f"/docx/v1/documents/{doc_id}/raw_content", token=tok)
    return str((res.get("data") or {}).get("content") or "").strip()


# === 3. 飞书云空间（Drive v1）上传任意文件 ===


def upload_feishu_drive(file_path: Path, folder_token: str | None = None, send_notice: bool = False) -> str:
    tok = get_tenant_token()
    load_dotenv()
    folder = (folder_token or os.environ.get("FEISHU_FOLDER_TOKEN", "")).strip()
    if not folder:
        # 自动获取机器人云空间根目录 root_folder_token
        meta = _api_json("GET", "/drive/explorer/v2/root_folder/meta", token=tok)
        folder = str((meta.get("data") or {}).get("token") or "")
    if not folder:
        raise RuntimeError("未能获取飞书文件夹 token，请在 .env 配置 FEISHU_FOLDER_TOKEN。")

    res = _api_multipart(
        "/drive/v1/files/upload_all",
        token=tok,
        fields={
            "file_name": file_path.name,
            "parent_type": "explorer",
            "parent_node": folder,
            "size": str(file_path.stat().st_size),
        },
        file_field="file",
        file_path=file_path,
    )
    ftoken = str((res.get("data") or {}).get("file_token") or "")
    append_blackbox("飞书云空间上传", f"- file: `{file_path}`\n- file_token: `{ftoken}`")
    if send_notice:
        try:
            send_feishu_file(file_path, caption=f"Sir，《{file_path.name}》已同步归档至飞书云盘并发送给您：")
        except Exception:
            pass
    return ftoken


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 飞书全套中枢（云文档 / 云盘 / 原生发图发文件）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("setup-check", help="验证飞书 App 凭据并自动发现绑定你的聊天窗口")

    p_txt = sub.add_parser("send-text", help="发送文本消息到飞书")
    p_txt.add_argument("--text", required=True)

    p_img = sub.add_parser("send-image", help="发送本地高清原图到飞书聊天框")
    p_img.add_argument("--path", required=True)
    p_img.add_argument("--caption", default="")

    p_file = sub.add_parser("send-file", help="发送本地任意格式文件到飞书聊天框")
    p_file.add_argument("--path", required=True)
    p_file.add_argument("--caption", default="")

    p_dc = sub.add_parser("doc-create", help="新建飞书云文档并写入 Markdown 内容")
    p_dc.add_argument("--title", required=True)
    p_dc.add_argument("--content", default="")
    p_dc.add_argument("--file", default="", help="可选从本地文本/Markdown文件读取正文")
    p_dc.add_argument("--folder", default="")
    p_dc.add_argument("--send-link", action="store_true", help="创建后自动把链接发到飞书会话")

    p_dr = sub.add_parser("doc-read", help="读取飞书云文档纯文本内容")
    p_dr.add_argument("--doc", required=True, help="文档链接或 document_id")

    p_da = sub.add_parser("doc-append", help="向已有飞书云文档末尾追加 Markdown 内容")
    p_da.add_argument("--doc", required=True, help="文档链接或 document_id")
    p_da.add_argument("--content", default="")
    p_da.add_argument("--file", default="")

    p_up = sub.add_parser("drive-upload", help="上传本地任意文件到飞书云盘文件夹")
    p_up.add_argument("--path", required=True)
    p_up.add_argument("--folder", default="")
    p_up.add_argument("--send-file", action="store_true", help="同时把文件发到飞书会话窗")

    args = parser.parse_args()

    if args.cmd == "setup-check":
        tok = get_tenant_token(force_refresh=True)
        rtype, rid = resolve_receiver(tok)
        send_feishu_text(f"下午好，{get_owner_title()}。{get_agent_display_name()} 飞书全套中枢已握手就绪（云文档读写、云盘归档与原图/文件直传均已接通）。")
        print(f"FEISHU_OK receiver={rtype}:{rid}")
        return 0

    if args.cmd == "send-text":
        send_feishu_text(args.text)
        print("FEISHU_TEXT_SENT")
        return 0

    if args.cmd == "send-image":
        send_feishu_image(Path(args.path), caption=args.caption)
        print("FEISHU_IMAGE_SENT")
        return 0

    if args.cmd == "send-file":
        send_feishu_file(Path(args.path), caption=args.caption)
        print("FEISHU_FILE_SENT")
        return 0

    if args.cmd == "doc-create":
        body = Path(args.file).read_text(encoding="utf-8") if args.file else args.content
        doc_id, url = create_feishu_doc(args.title, content=body, folder_token=args.folder or None, send_link=args.send_link)
        print(f"FEISHU_DOC_CREATED doc_id={doc_id} url={url}")
        return 0

    if args.cmd == "doc-read":
        print(read_feishu_doc(args.doc))
        return 0

    if args.cmd == "doc-append":
        body = Path(args.file).read_text(encoding="utf-8") if args.file else args.content
        n = append_feishu_doc(args.doc, body)
        print(f"FEISHU_DOC_APPENDED blocks={n}")
        return 0

    if args.cmd == "drive-upload":
        ftok = upload_feishu_drive(Path(args.path), folder_token=args.folder or None, send_notice=args.send_file)
        print(f"FEISHU_DRIVE_UPLOADED file_token={ftok}")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

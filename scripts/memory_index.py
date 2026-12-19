#!/usr/bin/env python3
r"""
Jarvis OS — SQLite FTS5 本地零依赖检索引擎（支持中英文 2-gram 模糊召回）

设计目标：
- 纯 Python 3.13 标准库 sqlite3 + FTS5，零第三方依赖、零后台常驻内存、毫秒级检索。
- 解决标准 unicode61 分词器对连续中文不切词的问题：索引时同时写入原词与 CJK 2-gram，
  实现自然中文口语提问也能精准召回对应 memory/vault/*.md 胶囊或历史冷归档。
- 索引库 memory/.memory_fts.db 为纯派生缓存（已进 .gitignore），Markdown 始终是唯一真相源。
"""

from __future__ import annotations

import argparse
from contextlib import closing
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.paths import (  # noqa: E402
    get_dashboard_dir,
    get_data_dir,
    get_logs_dir,
    get_memory_dir,
    get_vault_dir,
)

_ORIG_ROOT_DIR = ROOT_DIR


def _dd() -> Path:
    return get_data_dir(auto_bootstrap=False)


_DD0 = _dd()
VAULT_DIR = get_vault_dir(_DD0)
DRAWERS_DIR = get_memory_dir(_DD0) / "drawers"
TODAY_FILE = get_dashboard_dir(_DD0) / "TODAY.md"
LOGS_DIR = get_logs_dir(_DD0)
DB_PATH = get_memory_dir(_DD0) / ".memory_fts.db"

_INIT_VAULT_DIR = VAULT_DIR
_INIT_DRAWERS_DIR = DRAWERS_DIR
_INIT_TODAY_FILE = TODAY_FILE
_INIT_LOGS_DIR = LOGS_DIR
_INIT_DB_PATH = DB_PATH


def _eff(cur, init, fn):
    """Patched module attr (cur != init) wins; otherwise resolve dynamically (JARVIS_DATA_DIR may change)."""
    return cur if cur != init else fn()


def _base() -> Path:
    return _eff(ROOT_DIR, _ORIG_ROOT_DIR, _dd)


def _vault_dir() -> Path:
    return _eff(VAULT_DIR, _INIT_VAULT_DIR, lambda: get_vault_dir(_dd()))


def _effective_drawers_dir() -> Path:
    return _eff(DRAWERS_DIR, _INIT_DRAWERS_DIR, lambda: get_memory_dir(_dd()) / "drawers")


def _today_file() -> Path:
    return _eff(TODAY_FILE, _INIT_TODAY_FILE, lambda: get_dashboard_dir(_dd()) / "TODAY.md")


def _logs_dir() -> Path:
    return _eff(LOGS_DIR, _INIT_LOGS_DIR, lambda: get_logs_dir(_dd()))


def _db_path() -> Path:
    return _eff(DB_PATH, _INIT_DB_PATH, lambda: get_memory_dir(_dd()) / ".memory_fts.db")


def _rel(p: Path) -> str:
    try:
        return p.relative_to(_base()).as_posix()
    except ValueError:
        return p.name


CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
ALNUM_WORD_RE = re.compile(r"[a-zA-Z0-9_#.-]{2,}")
_QUERY_STOPWORDS: frozenset[str] = frozenset({
    "帮我", "一下", "这个", "那个", "怎么", "什么", "我的", "可以", "看看", "总结",
    "这里", "那里", "哪里", "现在", "页面", "一步", "下一", "然后", "继续", "请问",
    "麻烦", "问题", "是不是", "样的", "怎样", "为什", "么样", "重启", "了解", "告诉",
    "我点", "点哪", "我现", "在这", "干什", "带我", "我了", "解下", "么注", "用一",
    "一句", "句话", "话说", "说明", "明什", "么是", "的论", "我看", "看这", "我总",
    "结一", "启一", "后呢", "步干", "在在", "个页", "个代", "码哪", "里错", "错了",
    "help", "this", "that", "what", "how", "where", "next", "step", "the", "and",
    "for", "with", "page", "click", "about", "from", "into", "your", "have", "will",
    "can", "are", "was", "were", "not", "but", "all", "you", "they", "their", "just",
    "like", "please", "thanks", "explain", "show", "tell", "use", "using", "github",
    "git", "python", "code", "file", "test", "http", "https", "json", "html",
})


def _is_rare_alnum(token: str) -> bool:
    return (
        len(token) >= 6
        and token.isascii()
        and token.isalnum()
        and not token.isdigit()
        and token not in _QUERY_STOPWORDS
    )
_SECRET_REDACT_RE = re.compile(
    r"(?i)(?:sk-[a-zA-Z0-9_-]{12,}|bearer\s+[a-zA-Z0-9._-]{10,}|"
    r"(?:token|secret|password|passwd|api_key)\s*[=:]\s*[\"']?[a-zA-Z0-9._-]{6,}[\"']?)"
)


def redact_secrets(text: str) -> str:
    """脱敏凭据片段，防止密钥或 token 写入 FTS 缓存或回显。"""
    return _SECRET_REDACT_RE.sub("[REDACTED]", text or "")


def tokenize_for_fts(text: str) -> str:
    """将中英文混合文本转为 FTS5 友好的空格分词串（英文原词 + 中文 2-gram）。"""
    tokens: list[str] = []
    for word in ALNUM_WORD_RE.findall(text.lower()):
        clean = word.strip(".-_")
        if len(clean) >= 2:
            tokens.append(clean)
    for run in CJK_RUN_RE.findall(text):
        # 保留 2-gram 与原短词，避免单字噪声
        for i in range(len(run) - 1):
            tokens.append(run[i : i + 2])
    return " ".join(tokens)


def _iter_source_files() -> list[tuple[str, Path]]:
    """返回 [(scope, path)]：vault 胶囊、drawers 动态抽屉归档、today 面板、logs 月度冷归档与近 14 天黑匣子。"""
    files: list[tuple[str, Path]] = []
    if _vault_dir().exists():
        for p in sorted(_vault_dir().glob("*.md")):
            if p.name.upper() != "INDEX.MD":
                files.append(("vault", p))
    ddir = _effective_drawers_dir()
    if ddir.exists():
        for p in sorted(ddir.glob("*/*.md")):
            files.append(("drawer", p))
    if _today_file().exists():
        files.append(("today", _today_file()))
    if _logs_dir().exists():
        for p in sorted(_logs_dir().glob("20*.md")):
            files.append(("archive", p))
        bb_dir = _logs_dir() / "blackbox"
        if bb_dir.exists():
            for p in sorted(bb_dir.glob("20*.md")):
                files.append(("blackbox", p))
    return files


def _open_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(), timeout=8.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS doc_meta (
            rel_path TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            fname TEXT NOT NULL,
            mtime REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
            rel_path UNINDEXED,
            scope UNINDEXED,
            fname UNINDEXED,
            tokens,
            raw_content UNINDEXED,
            tokenize='unicode61'
        )
        """
    )


def sync_index(force: bool = False) -> dict[str, int]:
    """按文件 mtime 增量同步 FTS5 索引（仅重建变动文件，通常 < 5ms）。"""
    _db_path().parent.mkdir(parents=True, exist_ok=True)
    sources = _iter_source_files()
    source_map = {_rel(p): (scope, p) for scope, p in sources}

    indexed = 0
    removed = 0

    with closing(_open_conn()) as conn:
        _ensure_schema(conn)
        existing = {
            row[0]: row[1]
            for row in conn.execute("SELECT rel_path, mtime FROM doc_meta").fetchall()
        }

        # 删除已不存在的源文件索引
        for old_rel in set(existing) - set(source_map):
            conn.execute("DELETE FROM doc_meta WHERE rel_path = ?", (old_rel,))
            conn.execute("DELETE FROM memory_fts WHERE rel_path = ?", (old_rel,))
            removed += 1

        # 新增或更新修改过的文件
        for rel_path, (scope, path) in source_map.items():
            mtime = path.stat().st_mtime
            if not force and rel_path in existing and abs(existing[rel_path] - mtime) < 1e-6:
                continue
            raw = redact_secrets(path.read_text(encoding="utf-8", errors="replace").strip())
            display_fname = f"{path.parent.name}/{path.name}" if scope == "drawer" else path.name
            extra_stem = f"{path.parent.name} {path.stem}" if scope == "drawer" else path.stem
            toks = tokenize_for_fts(f"{extra_stem} {raw}")
            conn.execute("DELETE FROM memory_fts WHERE rel_path = ?", (rel_path,))
            conn.execute(
                "INSERT INTO memory_fts (rel_path, scope, fname, tokens, raw_content) VALUES (?, ?, ?, ?, ?)",
                (rel_path, scope, display_fname, toks, raw),
            )
            conn.execute(
                "INSERT OR REPLACE INTO doc_meta (rel_path, scope, fname, mtime) VALUES (?, ?, ?, ?)",
                (rel_path, scope, display_fname, mtime),
            )
            indexed += 1
        if force or indexed or removed:
            conn.commit()

    return {"indexed": indexed, "removed": removed, "total": len(source_map)}


def search_memory(
    query: str,
    scopes: tuple[str, ...] = ("vault",),
    limit: int = 2,
    exclude_fnames: set[str] | None = None,
    *,
    sync: bool = True,
) -> list[tuple[str, str, float]]:
    """使用 FTS5 BM25 检索最相关的记忆文件，返回 [(fname, content, bm25_score)]。"""
    if sync or not _db_path().is_file():
        sync_index(force=False)
    raw_toks = list(dict.fromkeys(tokenize_for_fts(query).split()))
    toks = [t for t in raw_toks if t not in _QUERY_STOPWORDS][:18]
    if not toks:
        return []

    fts_expr = " OR ".join(f'"{t}"' for t in toks)
    skip = exclude_fnames or set()
    placeholders = ",".join("?" for _ in scopes)

    with closing(_open_conn()) as conn:
        rows = conn.execute(
            f"""
            SELECT fname, tokens, raw_content, bm25(memory_fts) AS score
            FROM memory_fts
            WHERE memory_fts MATCH ? AND scope IN ({placeholders})
            ORDER BY score ASC
            LIMIT ?
            """,
            (fts_expr, *scopes, limit + len(skip) + 6),
        ).fetchall()
        scope_doc_count = conn.execute(
            f"SELECT COUNT(*) FROM doc_meta WHERE scope IN ({placeholders})",
            (*scopes,),
        ).fetchone()[0]

    single_rare_query = len(raw_toks) == 1 and len(toks) == 1 and _is_rare_alnum(toks[0])
    vault_only = scopes == ("vault",)
    hits: list[tuple[str, str, float]] = []
    for fname, doc_tokens, raw, score in rows:
        if fname in skip:
            continue
        doc_tok_set = set((doc_tokens or "").split())
        matched = [t for t in toks if t in doc_tok_set]
        has_rare = single_rare_query or any(_is_rare_alnum(t) and len(t) >= 8 for t in matched)
        if not has_rare:
            if len(matched) < 2:
                continue
            if vault_only and scope_doc_count >= 5 and float(score) > -0.5:
                continue
        if float(score) > -0.15 and len(toks) >= 4 and not has_rare:
            continue
        lines = raw.splitlines()[:65]
        hits.append((fname, "\n".join(lines).strip(), float(score)))
        if len(hits) >= limit:
            break
    return hits


def _extract_best_snippet(raw: str, query_toks: list[str], max_lines: int = 12) -> str:
    """从命中的 Markdown 中提取得分最高的段落（优先按 `## [` 分段，否则按命中行窗口提取）。"""
    clean_raw = redact_secrets(raw)
    tok_set = [t for t in query_toks if len(t) >= 2]
    sections = re.split(r"(?=^## \[)", clean_raw, flags=re.MULTILINE)
    if len(sections) > 1:
        best_sec = ""
        best_score = -1
        for sec in sections:
            low = sec.lower()
            sc = sum(1 for t in tok_set if t in low)
            if sc > best_score:
                best_score = sc
                best_sec = sec
        if best_sec.strip():
            lines = [ln for ln in best_sec.strip().splitlines() if ln.strip()][:max_lines]
            return "\n".join(lines)

    lines = clean_raw.splitlines()
    best_idx = 0
    best_line_score = -1
    for i, ln in enumerate(lines):
        low = ln.lower()
        sc = sum(1 for t in tok_set if t in low)
        if sc > best_line_score:
            best_line_score = sc
            best_idx = i
    start = max(0, best_idx - 2)
    end = min(len(lines), start + max_lines)
    return "\n".join(lines[start:end]).strip()


def _recall_from_memory_tree(
    query: str,
    *,
    tree_engine: Any = None,
    reference_date: Any = None,
) -> dict | None:
    """联动 app.memory_tree.query_drawer 实现日期语义（前天/昨天/本月）确定性循迹召回。"""
    try:
        from app.memory_tree import (
            has_active_default_engine,
            query_drawer,
        )
    except Exception:
        return None

    tree_db = get_memory_dir(_base()) / "memory_tree.db"
    ddir = _effective_drawers_dir()

    try:
        if tree_engine is not None:
            res = query_drawer(query, limit=15, reference_date=reference_date, engine=tree_engine)
        elif tree_db.exists():
            res = query_drawer(
                query,
                limit=15,
                reference_date=reference_date,
                db_path=tree_db,
                drawers_dir=ddir,
            )
        elif _base() == _dd() and has_active_default_engine():
            res = query_drawer(query, limit=15, reference_date=reference_date)
        else:
            return None
    except Exception:
        return None

    if not res or int(res.get("count") or 0) <= 0:
        return None

    d_tag = res.get("drawer") or "all"
    r_lbl = f":{res['range_label']}" if res.get("range_label") else ""
    return {
        "fname": f"drawers/{d_tag}{r_lbl}",
        "scope": "drawer",
        "score": -50.0,
        "snippet": redact_secrets(str(res.get("formatted") or "")),
        "_covered_drawer": res.get("drawer"),
    }


def recall_snippets(
    query: str,
    scopes: tuple[str, ...] = ("vault", "drawer", "archive", "blackbox"),
    limit: int = 4,
    *,
    tree_engine: Any = None,
    reference_date: Any = None,
) -> list[dict]:
    """按需跨会话检索 vault/drawer/archive/blackbox，支持自然日期抽屉循迹与脱敏片段召回。"""
    sync_index(force=False)
    capped_limit = max(1, int(limit))
    results: list[dict] = []
    covered_drawer: str | None = None

    if "drawer" in scopes and (query or "").strip():
        tree_hit = _recall_from_memory_tree(
            query,
            tree_engine=tree_engine,
            reference_date=reference_date,
        )
        if tree_hit is not None:
            covered_drawer = tree_hit.pop("_covered_drawer", None)
            results.append(tree_hit)
            if len(results) >= capped_limit:
                return results

    toks = list(dict.fromkeys(tokenize_for_fts(query).split()))
    if not toks or not scopes:
        return results

    fts_expr = " OR ".join(f'"{t}"' for t in toks[:18])
    placeholders = ",".join("?" for _ in scopes)

    with closing(_open_conn()) as conn:
        rows = conn.execute(
            f"""
            SELECT fname, scope, raw_content, bm25(memory_fts) AS score
            FROM memory_fts
            WHERE memory_fts MATCH ? AND scope IN ({placeholders})
            ORDER BY score ASC
            LIMIT ?
            """,
            (fts_expr, *scopes, capped_limit + 4),
        ).fetchall()

    for fname, scope, raw, score in rows:
        # 若上方已由树引擎精确给出该抽屉结构化明细，跳过同抽屉原始 Markdown 重复召回
        if scope == "drawer" and results:
            if covered_drawer is None or str(fname).startswith(f"{covered_drawer}/"):
                continue
        if float(score) > -0.15 and len(toks) >= 4:
            continue
        snippet = _extract_best_snippet(raw, toks, max_lines=12)
        if not snippet:
            continue
        results.append(
            {
                "fname": fname,
                "scope": scope,
                "score": float(score),
                "snippet": snippet,
            }
        )
        if len(results) >= capped_limit:
            break
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis SQLite FTS5 本地记忆检索")
    parser.add_argument("--rebuild", action="store_true", help="强制全量重建 FTS5 索引")
    parser.add_argument("--query", "-q", default="", help="测试检索词")
    parser.add_argument("--recall", default="", help="跨会话按需回溯检索（覆盖 vault/drawer/archive/blackbox）")
    parser.add_argument("--limit", type=int, default=4, help="回溯返回条数上限")
    parser.add_argument("--all-scopes", action="store_true", help="同时检索 vault/drawer/today/archive")
    args = parser.parse_args()

    if args.recall:
        hits = recall_snippets(args.recall, limit=max(1, args.limit))
        if not hits:
            print("NO_RECALL_HIT")
            return 0
        for idx, h in enumerate(hits, 1):
            print(f"[{idx}] ({h['scope']}) {h['fname']} (bm25={h['score']:.3f})")
            print(h["snippet"])
            print("---")
        return 0

    stats = sync_index(force=args.rebuild)
    print(f"memory_index sync: {stats}")
    if args.query:
        scopes = ("vault", "drawer", "today", "archive") if args.all_scopes else ("vault",)
        for fname, _content, score in search_memory(args.query, scopes=scopes, limit=5):
            print(f"  HIT {fname} (bm25={score:.3f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Select how much structure and guidance a single reply needs."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from core.addressing import persona_pattern, strip_address_prefix
from core.file_store import file_lock, read_json, write_json
from core.i18n import get_lang
from core.paths import get_data_dir, require_plain_path

_STYLE_ALIASES = {
    "adaptive": "adaptive", "自适应": "adaptive",
    "concise": "concise", "极简": "concise", "简洁": "concise",
    "detailed": "detailed", "详尽": "detailed", "详细": "detailed",
}
_PREFERENCE = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?(?:回复风格|response[ _]style)(?:\*\*)?\s*[:：]\s*"
    r"(?:\*\*)?[「『\"'“]?(adaptive|concise|detailed|自适应|极简|简洁|详尽|详细)"
)
_TEACH = re.compile(
    r"原理|是什[么麼]|什么是|为什么|有什么类型|哪些类型|区别|对比|怎么工作|作用|"
    r"讲讲|详细|教我|学习|案例|电路|三极管|二极管|电容|电阻|长难句|句式|怎么理解|"
    r"发一些图片|画.{0,3}图|配张图|示意图|流程图|"
    r"\b(?:what is|why (?:is|does|do)|how (?:does|do)|explain|difference between|"
    r"diagram|circuit|teach me|compare|in detail|study)\b", re.IGNORECASE,
)
_GUIDE = re.compile(
    r"怎么配|如何配置|怎么绑定|如何绑定|怎么设置|如何设置|你有啥功能|你能干什么|"
    r"你有什么功能|为什么没收到|排查|(?:如何使用|怎么用)(?:\s*[？?。!！]*$|.{0,12}(?:管家|秘书|助理|assistant|butler|微信|语音|计划))|"
    r"\b(?:how (?:to|do i) (?:configure|set up|pair|bind|use)|troubleshoot|"
    r"why (?:didn't|did not) i receive|what can you do)\b", re.IGNORECASE,
)
_ACTION = re.compile(
    r"^(?:请|麻烦|劳驾)?\s*(?:"
    r"(?:帮我|给我|替我)?(?:添加|新增|新建|创建|制[定订]|取消|暂停|恢复|打开|关闭|删除|设置|设个|记[个笔一]|提醒|定[个时]|发给|推送|查询|看看|顺延|安排|重启)|"
    r"(?:从.{1,20})?(?:每天|每周|工作日).{0,30}(?:给我|提醒|推送|发我|生成|讲|教)|"
    r"(?:明天|今早|明早|今晚|今晨|后天|.{0,8}\d+点).{0,12}(?:提醒|发我|叫我)|"
    r"(?:please\s+)?(?:add|cancel|pause|resume|open|close|delete|set|schedule|remind|"
    r"record|send|defer|restart)\b|(?:every day|every week|on weekdays)\b)", re.IGNORECASE,
)
_STUDY = re.compile(r"自学|学习|伴学|学英语|案例|长难句|\b(?:study|lesson|learn)\b", re.IGNORECASE)
_OPT_OUT = re.compile(r"(?:关闭小提示|不再提示|别提示|(?:disable|turn off) (?:the )?hints)[。.!！]?", re.IGNORECASE)
_QUESTION = re.compile(r"[?？]|\b(?:what|why|how|which|who|when|where|can|could|is|are)\b|吗|如何|怎么|哪些|多少", re.IGNORECASE)
_WEEK = 7 * 24 * 3600

_TEACH_ZH = """【本轮讲解】先用一句直观结论开场，按 1. / 2. / 3. 分节，节间空一行，给具体应用，最后给一个轻量下一步。避免追问。
有助理解或被要求画图时，使用以下任一三反引号围栏块，首行是类型名，限 6–12 行。电路使用符号块，正文不要画 ASCII 连线。
- ```circuit：title: 标题，subtitle: 副标题（可选），loop: +5V -> R1(330Ω 限流电阻) -> LED1(发光二极管) -> GND，可选 branch: 另一条链，notes: 后接 - 要点。
- ```flowchart：title: 标题，A[起点] -> B[操作] -> C[结果]（或逐行编号），notes: 后接 - 要点。
- ```card：title: 标题，columns: 类型 | 特点 | 用例，接 | 类型值 | 特点值 | 用例值 | 各行，或逐行 - 要点。
需要参考资料时，给 1–2 个 [名称](https://...)。只用已核实的权威地址或 URL 编码的公开搜索入口（如 https://search.bilibili.com/all?keyword=…），避免猜测深层链接。总输出不超过 2,000 tokens。"""
_TEACH_EN = """[Teaching turn] Begin with one intuitive takeaway. Use 1. / 2. / 3. sections, separated by blank lines, with concrete applications and one gentle next step. Avoid follow-up questions.
When a diagram helps or is requested, use one triple-backtick fenced block, with the type on its opening line and 6–12 content lines. Use the block for schematics and avoid ASCII wiring in prose.
- ```circuit: title: Title, optional subtitle: Subtitle, loop: +5V -> R1(330Ω resistor) -> LED1(LED) -> GND, optional branch: another chain, notes: followed by - points.
- ```flowchart: title: Title, A[Start] -> B[Action] -> C[Result] (or numbered lines), notes: followed by - points.
- ```card: title: Title, columns: Type | Traits | Use, then | type | traits | use | rows, or - bullets.
When useful, include 1–2 [label](https://...) references using verified authoritative URLs or URL-encoded public search links. Avoid guessing deep links. Limit output to 2,000 tokens."""


@dataclass(frozen=True, slots=True)
class TurnStylePolicy:
    kind: str
    max_lines: int | None
    max_output_tokens: int
    prompt_directive: str
    allow_visual_aid: bool
    hint_candidate: str = ""


def _instance_path(data_dir: Path | None) -> Path:
    return Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)


def _preferred_style(data_dir: Path | None, config_path: Path | None) -> str:
    from app.brain_config import ROOT_DIR, get_brain_config

    base = _instance_path(data_dir)
    try:
        persona = require_plain_path(base / "memory" / "persona_model.md")
        with persona.open("r", encoding="utf-8") as handle:
            matches = list(_PREFERENCE.finditer(handle.read(65536)))
        if matches:
            return _STYLE_ALIASES[matches[-1][1].lower()]
    except (OSError, UnicodeError, ValueError):
        pass
    if config_path is None and data_dir is not None and base.resolve() != ROOT_DIR.resolve():
        config_path = base / "brain_config.json"
    return get_brain_config(config_path)["response_style"]


def resolve_turn_style_policy(
    user_text: str, *, channel: str = "desktop", background_plan: bool = False,
    data_dir: Path | None = None, config_path: Path | None = None,
) -> TurnStylePolicy:
    text = user_text.strip()[:4096]
    if not background_plan and (_GUIDE.search(text) or persona_pattern(
        r"(?:如何使用|怎么用).{0,12}{agent}(?![a-z0-9_])", data_dir=data_dir,
    ).search(text)):
        english = get_lang(data_dir) == "en"
        directive = ("[Setup turn] Use numbered 1. / 2. / 3. steps and one way to verify success." if english
                     else "【本轮引导】按 1. / 2. / 3. 分步写清设置或排查，最后给一个可操作的验收点。")
        return TurnStylePolicy("guided_setup", None, 1400, directive, False)
    teaching = bool(_TEACH.search(text))
    command = bool(_ACTION.search(strip_address_prefix(text, data_dir=data_dir)))
    if background_plan or (text and not command and (teaching or _QUESTION.search(text))):
        preference = _preferred_style(data_dir, config_path)
        if background_plan or teaching or preference == "detailed":
            english = get_lang(data_dir) == "en"
            directive = _TEACH_EN if english else _TEACH_ZH
            if preference == "concise" and not background_plan:
                directive += ("\nKeep the prose to 16 short lines." if english else "\n正文至多 16 行短句，围栏块另计。")
            hint = "" if background_plan or not teaching else ("study_plan" if _STUDY.search(text) else "visual_aid")
            return TurnStylePolicy("structured_teaching", None, 2000, directive, True, hint)
    return TurnStylePolicy("brief_action", 4 if channel == "mobile" else 5, 900, "", False)


class HintEngine:
    def __init__(self) -> None:
        self._lock = Lock()
        self._used = False

    def maybe_consume(
        self, policy: TurnStylePolicy | None = None, *, data_dir: Path | None = None,
        user_text: str = "", has_visual: bool = False, has_active_study_plan: bool | None = None,
        now: float | None = None, allow_test: bool = False,
    ) -> str:
        if os.environ.get("JARVIS_TEST_MODE") == "1" and not allow_test:
            return ""
        opt_out = bool(_OPT_OUT.fullmatch(user_text.strip()))
        topic = policy.hint_candidate if policy is not None else ""
        if not opt_out and (topic not in {"study_plan", "visual_aid"} or (topic == "visual_aid" and has_visual)):
            return ""
        base = _instance_path(data_dir)
        if not opt_out and topic == "study_plan" and has_active_study_plan is None:
            from core.cron_plans import list_plans
            try:
                has_active_study_plan = any(p.get("enabled") and p.get("mode") == "agent_prompt" for p in list_plans(base))
            except (OSError, ValueError):
                return ""
        if not opt_out and topic == "study_plan" and has_active_study_plan:
            return ""
        stamp = time.time() if now is None else now
        try:
            path = require_plain_path(base / "memory" / ".style_hints.json")
            with self._lock:
                if self._used and not opt_out:
                    return ""
                with file_lock(require_plain_path(path.with_suffix(".lock"))):
                    state = read_json(path, {})
                    state = state if isinstance(state, dict) else {}
                    if opt_out:
                        state["opt_out"] = True
                        write_json(path, state)
                        return ""
                    last = state.get(topic)
                    if state.get("opt_out") or (isinstance(last, (int, float)) and stamp - last < _WEEK):
                        return ""
                    state[topic] = stamp
                    write_json(path, state)
                    self._used = True
        except (OSError, ValueError):
            return ""
        if get_lang(base) == "en":
            return ("💡 Say “Teach me one hardware example every day at 8 a.m.” to schedule a lesson."
                    if topic == "study_plan" else "💡 Say “Add a diagram” for a schematic or comparison card.")
        return ("💡 小提示：可以说『每天早上8点给我讲一个硬件案例』设为自动伴学计划"
                if topic == "study_plan" else "💡 小提示：需要配套电路图或对比速查卡时，直接说『配张图』即可")


_HINTS = HintEngine()


def is_hint_opt_out(user_text: str) -> bool:
    return bool(_OPT_OUT.fullmatch(user_text.strip()))


def maybe_consume_hint(policy: TurnStylePolicy | None = None, **options) -> str:
    return _HINTS.maybe_consume(policy, **options)

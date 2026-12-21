"""Contracts, context firewall, and prompt-cache prefix layout for Jarvis OS.

Pure Python 3.13 standard library implementation with zero third-party or
application-layer dependencies. Combines:
1. ``SchemaContract``: JSON extraction, strict recursive JSON Schema validation,
   and schema dialect adapters for OpenAI Structured Outputs and Gemini REST.
2. ``ContextFirewall``: untrusted external data envelope isolation (defending
   against forged closing tags) and sub-agent output distillation.
3. ``PromptLayout``: byte-stable prefix assembly to maximize implicit KV/Prompt
   Caching across OpenAI (``>=1024`` tokens) and Gemini.
"""

from __future__ import annotations

import copy
import html
import json
import math
import re
from dataclasses import dataclass
from typing import Any

# Shared by the local guard and the prompt builder. Learned traits borrow
# unused space from the four core files, never increasing the total.
MEMORY_LINES = {"today": 100, "core_l2a": 120, "persona": 35, "vault_index": 25, "vault_card": 60}
COLD_MEMORY_LINES = sum(MEMORY_LINES[key] for key in ("today", "core_l2a", "vault_index"))

# Strip C0/C1 control characters except \t (\x09) and \n (\x0a); \r is normalized first.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_FENCED_BLOCK_RE = re.compile(r"```(?:json|JSON)?\s*\n?(.*?)```", re.DOTALL)
_FORGED_TAG_RE = re.compile(
    r"<\s*(/?)\s*untrusted_external_data\b[^>]*>",
    re.IGNORECASE,
)
_PARTIAL_TAG_RE = re.compile(
    r"<\s*(/?)\s*untrusted_external_data",
    re.IGNORECASE,
)
_TIME_PREFIX_RE = re.compile(
    r"^(?:\[|【|当前时间|时间[:：]|current\s+time|time[:：])",
    re.IGNORECASE,
)

_GEMINI_UNSUPPORTED_KEYS = frozenset(
    {
        "additionalProperties",
        "$schema",
        "$id",
        "$comment",
        "$defs",
        "definitions",
        "default",
        "examples",
        "strict",
        "const",
    }
)


class ContractViolationError(ValueError):
    """Raised when LLM output fails JSON extraction or SchemaContract validation."""

    def __init__(
        self,
        contract_name: str,
        path: str,
        message: str,
        *,
        raw_preview: str = "",
    ) -> None:
        self.contract_name = contract_name
        self.path = path
        self.message = message
        self.raw_preview = raw_preview[:300] if raw_preview else ""
        super().__init__(f"[{contract_name}] {path}: {message}")


def _reject_nonfinite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant {token!r} is forbidden")


def _clean_control_chars(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_CHARS_RE.sub("", normalized)


def _strict_enum_member(val: Any, candidates: list[Any]) -> bool:
    """Membership check that never conflates ``bool`` with ``int``/``float``."""
    for item in candidates:
        if isinstance(val, bool) or isinstance(item, bool):
            if type(val) is type(item) and val == item:
                return True
        elif isinstance(val, (int, float)) and isinstance(item, (int, float)):
            if math.isfinite(val) and math.isfinite(item) and val == item:
                return True
        elif type(val) is type(item) and val == item:
            return True
    return False


@dataclass(frozen=True)
class SchemaContract:
    """Deterministic JSON Schema gatekeeper and provider-dialect converter."""

    name: str
    schema: dict[str, Any]
    description: str = ""

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("SchemaContract.name must be a non-empty string")
        if not isinstance(self.schema, dict):
            raise TypeError("SchemaContract.schema must be a dict")

    def extract_json(self, raw_text: str) -> Any:
        """Extract pure JSON from raw LLM text, stripping fences and surrounding prose."""
        if not isinstance(raw_text, str):
            raise ContractViolationError(
                self.name,
                "$",
                f"Expected string output for JSON extraction, got {type(raw_text).__name__}",
            )
        cleaned = raw_text.strip()
        if not cleaned:
            raise ContractViolationError(self.name, "$", "Empty output cannot be parsed as JSON")

        decoder = json.JSONDecoder(parse_constant=_reject_nonfinite_constant)

        # 1. Direct strict JSON parse
        try:
            return json.loads(cleaned, parse_constant=_reject_nonfinite_constant)
        except Exception:
            pass

        # 2. Markdown ```json ... ``` fenced blocks
        for match in _FENCED_BLOCK_RE.finditer(cleaned):
            candidate = match.group(1).strip()
            if not candidate:
                continue
            try:
                return json.loads(candidate, parse_constant=_reject_nonfinite_constant)
            except Exception:
                continue

        # 3. Balanced raw_decode scan from first '{' or '[' ignoring trailing noise
        first_parse_err: str = "No valid JSON object or array found"
        for idx, ch in enumerate(cleaned):
            if ch not in ("{", "["):
                continue
            try:
                obj, _end = decoder.raw_decode(cleaned, idx)
                return obj
            except Exception as exc:
                if first_parse_err == "No valid JSON object or array found":
                    first_parse_err = str(exc)

        raise ContractViolationError(
            self.name,
            "$",
            f"JSON extraction failed: {first_parse_err}",
            raw_preview=cleaned,
        )

    def validate(self, data_or_text: Any) -> Any:
        """Extract JSON (if raw text) and recursively validate against ``self.schema``."""
        instance = data_or_text
        if isinstance(data_or_text, str):
            allowed_root = self._normalize_types(self.schema.get("type"))
            if "string" not in allowed_root:
                instance = self.extract_json(data_or_text)
            else:
                # Root allows string; still unwrap if it's JSON-encoded string literal
                stripped = data_or_text.strip()
                if stripped.startswith('"') and stripped.endswith('"'):
                    try:
                        instance = json.loads(
                            stripped, parse_constant=_reject_nonfinite_constant
                        )
                    except Exception:
                        instance = data_or_text
        self._validate_node(instance, self.schema, "$")
        return instance

    def parse_and_validate(self, raw_text: str) -> Any:
        """Explicitly parse raw LLM text as JSON and validate against ``self.schema``."""
        parsed = self.extract_json(raw_text)
        self._validate_node(parsed, self.schema, "$")
        return parsed

    @staticmethod
    def _normalize_types(raw_type: Any) -> tuple[str, ...]:
        if raw_type is None:
            return ()
        if isinstance(raw_type, str):
            return (raw_type,)
        if isinstance(raw_type, (list, tuple)):
            return tuple(str(t) for t in raw_type)
        return (str(raw_type),)

    def _matches_single_type(self, val: Any, expected: str, path: str) -> bool:
        if expected == "null":
            return val is None
        if expected == "boolean":
            return isinstance(val, bool)
        if expected == "integer":
            return isinstance(val, int) and not isinstance(val, bool)
        if expected == "number":
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                return False
            if not math.isfinite(val):
                raise ContractViolationError(
                    self.name,
                    path,
                    f"Non-finite number {val!r} (NaN/Infinity) is forbidden",
                )
            return True
        if expected == "string":
            return isinstance(val, str)
        if expected == "array":
            return isinstance(val, list)
        if expected == "object":
            return isinstance(val, dict)
        raise ContractViolationError(
            self.name, path, f"Unsupported JSON Schema type {expected!r}"
        )

    def _validate_node(self, val: Any, schema: dict[str, Any], path: str) -> None:
        if isinstance(val, float) and not math.isfinite(val):
            raise ContractViolationError(
                self.name,
                path,
                f"Non-finite float {val!r} (NaN/Infinity) is forbidden",
            )

        # Combinators: anyOf / oneOf / allOf
        if "anyOf" in schema:
            subschemas = schema["anyOf"]
            last_err: ContractViolationError | None = None
            matched = False
            for sub in subschemas:
                try:
                    self._validate_node(val, sub, path)
                    matched = True
                    break
                except ContractViolationError as err:
                    last_err = err
            if not matched:
                detail = last_err.message if last_err else "no branch matched"
                raise ContractViolationError(
                    self.name, path, f"Value failed anyOf constraint ({detail})"
                )

        if "oneOf" in schema:
            matches = 0
            for sub in schema["oneOf"]:
                try:
                    self._validate_node(val, sub, path)
                    matches += 1
                except ContractViolationError:
                    continue
            if matches != 1:
                raise ContractViolationError(
                    self.name,
                    path,
                    f"Value matched {matches} branches in oneOf (expected exactly 1)",
                )

        if "allOf" in schema:
            for sub in schema["allOf"]:
                self._validate_node(val, sub, path)

        # Type check
        expected_types = self._normalize_types(schema.get("type"))
        if expected_types:
            if not any(self._matches_single_type(val, t, path) for t in expected_types):
                actual_name = "bool" if isinstance(val, bool) else type(val).__name__
                expected_desc = (
                    expected_types[0]
                    if len(expected_types) == 1
                    else f"one of {list(expected_types)}"
                )
                raise ContractViolationError(
                    self.name,
                    path,
                    f"Expected type {expected_desc}, got {actual_name} ({val!r})",
                )

        # Const & Enum checks
        if "const" in schema:
            if not _strict_enum_member(val, [schema["const"]]):
                raise ContractViolationError(
                    self.name,
                    path,
                    f"Expected constant {schema['const']!r}, got {val!r}",
                )

        if "enum" in schema:
            enum_vals = list(schema["enum"])
            if not _strict_enum_member(val, enum_vals):
                raise ContractViolationError(
                    self.name,
                    path,
                    f"Value {val!r} is not in allowed enum {enum_vals!r}",
                )

        # Numeric constraints (strictly excluding bool)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if "minimum" in schema and val < schema["minimum"]:
                raise ContractViolationError(
                    self.name,
                    path,
                    f"Value {val} is less than minimum {schema['minimum']}",
                )
            if "maximum" in schema and val > schema["maximum"]:
                raise ContractViolationError(
                    self.name,
                    path,
                    f"Value {val} exceeds maximum {schema['maximum']}",
                )
            if "exclusiveMinimum" in schema and val <= schema["exclusiveMinimum"]:
                raise ContractViolationError(
                    self.name,
                    path,
                    f"Value {val} must be strictly greater than {schema['exclusiveMinimum']}",
                )
            if "exclusiveMaximum" in schema and val >= schema["exclusiveMaximum"]:
                raise ContractViolationError(
                    self.name,
                    path,
                    f"Value {val} must be strictly less than {schema['exclusiveMaximum']}",
                )

        # String constraints
        if isinstance(val, str):
            if "minLength" in schema and len(val) < schema["minLength"]:
                raise ContractViolationError(
                    self.name,
                    path,
                    f"String length {len(val)} is less than minLength {schema['minLength']}",
                )
            if "maxLength" in schema and len(val) > schema["maxLength"]:
                raise ContractViolationError(
                    self.name,
                    path,
                    f"String length {len(val)} exceeds maxLength {schema['maxLength']}",
                )
            if "pattern" in schema:
                pat = schema["pattern"]
                if re.search(pat, val) is None:
                    raise ContractViolationError(
                        self.name,
                        path,
                        f"String {val!r} does not match pattern {pat!r}",
                    )

        # Array constraints
        if isinstance(val, list):
            if "minItems" in schema and len(val) < schema["minItems"]:
                raise ContractViolationError(
                    self.name,
                    path,
                    f"Array length {len(val)} is less than minItems {schema['minItems']}",
                )
            if "maxItems" in schema and len(val) > schema["maxItems"]:
                raise ContractViolationError(
                    self.name,
                    path,
                    f"Array length {len(val)} exceeds maxItems {schema['maxItems']}",
                )
            items_spec = schema.get("items")
            if isinstance(items_spec, dict):
                for idx, elem in enumerate(val):
                    self._validate_node(elem, items_spec, f"{path}[{idx}]")
            elif isinstance(items_spec, list):
                for idx, (elem, sub_spec) in enumerate(zip(val, items_spec)):
                    if isinstance(sub_spec, dict):
                        self._validate_node(elem, sub_spec, f"{path}[{idx}]")

        # Object constraints
        if isinstance(val, dict):
            props = schema.get("properties")
            if not isinstance(props, dict):
                props = {}

            req_keys = schema.get("required") or ()
            for req_key in req_keys:
                if req_key not in val:
                    raise ContractViolationError(
                        self.name,
                        f"{path}.{req_key}",
                        f"Missing required property {req_key!r}",
                    )

            additional = schema.get("additionalProperties", True)
            for key, sub_val in val.items():
                child_path = f"{path}.{key}"
                if key in props:
                    prop_schema = props[key]
                    if isinstance(prop_schema, dict):
                        self._validate_node(sub_val, prop_schema, child_path)
                else:
                    if additional is False:
                        raise ContractViolationError(
                            self.name,
                            child_path,
                            f"Unexpected additional property {key!r} is forbidden",
                        )
                    if isinstance(additional, dict):
                        self._validate_node(sub_val, additional, child_path)

    def to_openai_strict_schema(self) -> dict[str, Any]:
        """Return a deep copy normalized for OpenAI ``strict: True`` Structured Outputs.

        Recursively ensures every object node sets ``additionalProperties: False``
        and lists all keys of ``properties`` in ``required``.
        """
        cloned = copy.deepcopy(self.schema)
        return self._transform_openai_strict(cloned)

    @classmethod
    def _transform_openai_strict(cls, node: Any) -> Any:
        if isinstance(node, list):
            return [cls._transform_openai_strict(item) for item in node]
        if not isinstance(node, dict):
            return node

        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in ("$schema", "$id", "$comment"):
                continue
            if k == "properties" and isinstance(v, dict):
                out[k] = {
                    pk: cls._transform_openai_strict(pv) for pk, pv in v.items()
                }
            elif k in ("$defs", "definitions") and isinstance(v, dict):
                out[k] = {
                    dk: cls._transform_openai_strict(dv) for dk, dv in v.items()
                }
            elif k in ("items", "additionalProperties", "anyOf", "oneOf", "allOf"):
                out[k] = cls._transform_openai_strict(v)
            else:
                out[k] = v

        raw_types = cls._normalize_types(out.get("type"))
        is_object = "object" in raw_types or "properties" in out
        if is_object:
            props = out.get("properties")
            if not isinstance(props, dict):
                props = {}
                out["properties"] = props
            out["additionalProperties"] = False
            out["required"] = list(props.keys())

        return out

    def to_gemini_response_schema(self) -> dict[str, Any]:
        """Return a deep copy sanitized for Gemini REST ``v1beta`` ``responseSchema``.

        Recursively strips unsupported keys such as ``additionalProperties`` and
        ``$schema`` (preventing HTTP 400 ``INVALID_ARGUMENT``), and converts
        union nullable types like ``["string", "null"]`` to Gemini's
        ``{"type": "string", "nullable": True}``.
        """
        cloned = copy.deepcopy(self.schema)
        return self._transform_gemini_schema(cloned)

    @classmethod
    def _transform_gemini_schema(cls, node: Any) -> Any:
        if isinstance(node, list):
            return [cls._transform_gemini_schema(item) for item in node]
        if not isinstance(node, dict):
            return node

        out: dict[str, Any] = {}
        # Preserve const -> single-element enum before stripping const
        if "const" in node and "enum" not in node:
            out["enum"] = [node["const"]]

        for k, v in node.items():
            if k in _GEMINI_UNSUPPORTED_KEYS:
                continue
            if k == "type" and isinstance(v, list):
                non_null = [t for t in v if t != "null"]
                has_null = "null" in v
                if has_null:
                    out["nullable"] = True
                if len(non_null) == 1:
                    out["type"] = non_null[0]
                elif len(non_null) > 1:
                    out["anyOf"] = [{"type": t} for t in non_null]
                elif has_null:
                    out["type"] = "string"
                continue
            if k == "properties" and isinstance(v, dict):
                out[k] = {
                    pk: cls._transform_gemini_schema(pv) for pk, pv in v.items()
                }
            elif k in ("items", "anyOf", "oneOf", "allOf"):
                # Gemini supports anyOf natively; map oneOf -> anyOf for compatibility
                target_key = "anyOf" if k == "oneOf" else k
                out[target_key] = cls._transform_gemini_schema(v)
            else:
                out[k] = v

        # Filter required list to existing properties if properties dict is defined
        if "required" in out and isinstance(out.get("properties"), dict):
            valid_props = set(out["properties"].keys())
            out["required"] = [rk for rk in out["required"] if rk in valid_props]

        return out


class ContextFirewall:
    """Sub-agent context boundary isolation and untrusted payload sanitization."""

    @classmethod
    def _neutralize_forged_tags(cls, text: str) -> str:
        """Iteratively neutralize any forged opening/closing UNTRUSTED_EXTERNAL_DATA tags."""
        sanitized = text
        # Loop prevents nested payloads like </UNTRUSTED_</UNTRUSTED_EXTERNAL_DATA>EXTERNAL_DATA>
        for _ in range(8):
            updated = _FORGED_TAG_RE.sub(
                lambda m: f"&lt;{m.group(1)}UNTRUSTED_EXTERNAL_DATA&gt;",
                sanitized,
            )
            updated = _PARTIAL_TAG_RE.sub(
                lambda m: f"&lt;{m.group(1)}UNTRUSTED_EXTERNAL_DATA",
                updated,
            )
            if updated == sanitized:
                break
            sanitized = updated
        return sanitized

    @classmethod
    def wrap_untrusted(
        cls,
        label: str,
        raw_text: str,
        max_chars: int = 48000,
    ) -> str:
        """Sanitize control chars, escape forged closing tags, truncate, and wrap."""
        safe_label = html.escape(_clean_control_chars(str(label or "external")).strip(), quote=True)
        safe_label = safe_label.replace("\n", " ").replace("\t", " ")[:120] or "external"

        cleaned = _clean_control_chars(str(raw_text or ""))
        cleaned = cls._neutralize_forged_tags(cleaned)

        limit = max(0, int(max_chars))
        if len(cleaned) > limit:
            omitted = len(cleaned) - limit
            suffix = f"\n...[TRUNCATED {omitted} CHARS]..."
            if limit > len(suffix):
                body = cleaned[: limit - len(suffix)] + suffix
            else:
                body = cleaned[:limit]
            body = cls._neutralize_forged_tags(body)
        else:
            body = cleaned

        return f'<UNTRUSTED_EXTERNAL_DATA source="{safe_label}">\n{body}\n</UNTRUSTED_EXTERNAL_DATA>'

    # Alias matching design table shorthand
    pack_untrusted = wrap_untrusted

    @classmethod
    def distill_result(
        cls,
        data: Any,
        contract: SchemaContract | None = None,
        max_summary_chars: int = 4000,
    ) -> Any:
        """Ensure sub-agent data returning to main context is sanitized, bounded, and valid."""
        limit = max(64, int(max_summary_chars))

        if contract is not None:
            validated = contract.validate(data)
            cleaned_obj = cls._sanitize_tree(validated, per_str_limit=limit)
            # Re-verify that sanitization/clamping still satisfies contract constraints
            try:
                return contract.validate(cleaned_obj)
            except ContractViolationError:
                return validated

        if isinstance(data, str):
            text = cls._neutralize_forged_tags(_clean_control_chars(data)).strip()
            if len(text) > limit:
                return text[: max(0, limit - 16)] + "...[TRUNCATED]"
            return text

        sanitized = cls._sanitize_tree(data, per_str_limit=limit)
        try:
            serialized = json.dumps(sanitized, ensure_ascii=False)
        except TypeError:
            serialized = str(sanitized)

        if len(serialized) <= limit:
            return sanitized

        # Compact fallback if untyped dict/list exceeds summary budget
        if isinstance(sanitized, (dict, list)):
            tighter = cls._sanitize_tree(sanitized, per_str_limit=max(64, limit // 6))
            return tighter
        return serialized[: max(0, limit - 16)] + "...[TRUNCATED]"

    # Alias matching design table shorthand
    distill = distill_result

    @classmethod
    def _sanitize_tree(cls, value: Any, *, per_str_limit: int) -> Any:
        if isinstance(value, str):
            clean = cls._neutralize_forged_tags(_clean_control_chars(value))
            if len(clean) > per_str_limit:
                return clean[: max(0, per_str_limit - 14)] + "...[TRUNCATED]"
            return clean
        if isinstance(value, list):
            return [cls._sanitize_tree(v, per_str_limit=per_str_limit) for v in value]
        if isinstance(value, tuple):
            return [cls._sanitize_tree(v, per_str_limit=per_str_limit) for v in value]
        if isinstance(value, dict):
            return {
                _clean_control_chars(str(k)): cls._sanitize_tree(
                    v, per_str_limit=per_str_limit
                )
                for k, v in value.items()
            }
        return value


class PromptLayout:
    """Byte-stable prefix assembler for OpenAI and Gemini implicit Prompt Caching."""

    @staticmethod
    def assemble(
        static_system: str,
        semi_static_context: str = "",
        dynamic_turn: str = "",
        time_context: str = "",
    ) -> tuple[str, str]:
        """Assemble ``(system_instruction, user_message)`` with byte-stable left prefix.

        ``static_system`` (charter, tool definitions, schemas) and ``semi_static_context``
        (session memory / vault cards) form the immutable left prefix inside
        ``system_instruction``. ``dynamic_turn`` and volatile ``time_context`` are
        strictly isolated at the right-hand tail of ``user_message``.
        """
        sys_parts: list[str] = []
        s_static = (static_system or "").strip()
        s_semi = (semi_static_context or "").strip()
        if s_static:
            sys_parts.append(s_static)
        if s_semi:
            sys_parts.append(s_semi)
        system_instruction = "\n\n---\n\n".join(sys_parts)

        user_parts: list[str] = []
        u_turn = (dynamic_turn or "").strip()
        u_time = (time_context or "").strip()
        if u_turn:
            user_parts.append(u_turn)
        if u_time:
            if _TIME_PREFIX_RE.search(u_time):
                user_parts.append(u_time)
            else:
                user_parts.append(f"[当前时间：{u_time}]")
        user_message = "\n\n".join(user_parts)

        return system_instruction, user_message

    @classmethod
    def assemble_flat_prompt(
        cls,
        static_system: str,
        semi_static_context: str = "",
        dynamic_turn: str = "",
        time_context: str = "",
    ) -> str:
        """Assemble a single prefix-stable stdin string for CLI runners (agy / codex)."""
        sys_inst, usr_msg = cls.assemble(
            static_system=static_system,
            semi_static_context=semi_static_context,
            dynamic_turn=dynamic_turn,
            time_context=time_context,
        )
        if sys_inst and usr_msg:
            return f"{sys_inst}\n\n===\n\n{usr_msg}"
        return sys_inst or usr_msg

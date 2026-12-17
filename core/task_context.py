"""Model-neutral snapshots. No chat history, local handles, credentials or tool parameters."""
from __future__ import annotations

from dataclasses import dataclass
from graphlib import TopologicalSorter
from hashlib import sha256
import json
import re


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def digest(value):
    return sha256(compact(value).encode("utf-8")).hexdigest()


def require(condition):
    if not condition:
        raise ValueError("Invalid task context")


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", value))
    return value


def text(value, limit=1024):
    require(isinstance(value, str) and value.strip() and len(value) <= limit and "\0" not in value)
    return value


def unique(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result))
    return result


@dataclass(frozen=True)
class Brief:
    goal: str
    steps: tuple[tuple[str, str], ...]
    facts: tuple[tuple[str, str], ...]
    verified: tuple[str, ...] = ()
    preferences: tuple[str, ...] = ()

    def render(self, question, *, budget=8192):
        text(self.goal)
        text(question)
        require(0 < len(self.steps) <= 32 and len(self.facts) <= 64 and len(self.preferences) <= 12)
        for rows in (self.steps, self.facts):
            for key, body in rows:
                identifier(key)
                text(body)
        steps = unique(self.steps)
        require(len(set(self.verified)) == len(self.verified) and set(self.verified) <= steps.keys())
        payload = compact(dict(goal=self.goal, steps=steps, facts=unique(self.facts),
                               verified=sorted(self.verified), preferences=[text(p, 300) for p in self.preferences],
                               question=question))
        wire = ("仅建议，不执行。以下是当前完整快照，取代旧版本。verified 是已核实的步骤编号。"
                "只返回 JSON 对象，needs 为所有步骤编号到直接前置编号数组的映射，"
                "next 为当前推荐的一个可做步骤编号（无则 null），answer 用一句话答复用户。"
                "本次要求优先于偏好。\n" + payload)
        require(0 < len(wire.encode("utf-8")) <= budget)
        return wire


def dependencies(keys, proposed):
    require(type(proposed) is dict and proposed.keys() == set(keys))
    for parents in proposed.values():
        require(type(parents) is list and all(type(p) is str for p in parents))
        require(len(set(parents)) == len(parents) and set(parents) <= proposed.keys())
    tuple(TopologicalSorter(proposed).static_order())  # reject cycles before saving
    return {k: sorted(parents) for k, parents in proposed.items()}


def suggestion(brief, raw):
    raw = text(raw, 8192).strip()
    if raw.startswith("```json\n") and raw.endswith("```"):
        raw = raw[8:-3]
    try:
        obj = json.loads(raw, object_pairs_hook=unique)
    except RecursionError as error:
        raise ValueError("Excessive nesting") from error
    require(type(obj) is dict and set(obj) == {"needs", "next", "answer"})
    graph = dependencies(dict(brief.steps), obj["needs"])
    done = set(brief.verified)
    require(all(set(graph[k]) <= done for k in done))
    ready = {k for k in graph.keys() - done if set(graph[k]) <= done}
    choice = obj["next"]
    require((type(choice) is str and choice in ready) if ready else choice is None)
    return graph, choice, text(obj["answer"])

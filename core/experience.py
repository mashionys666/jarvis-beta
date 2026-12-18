"""Owner-scoped default selection. The caller provides typed facts, never raw prompts.

A result may fill a reversible default only. No execution, persistence or permission
decisions here. Adapters supply newest-first observations from one owner's store.
"""
from dataclasses import dataclass
from enum import Enum


class Source(str, Enum):
    OBSERVED = "observed"
    CORRECTED = "corrected"
    PREDICTED = "predicted"


@dataclass(frozen=True)
class Situation:
    scope: str
    subject: str
    concept: str = ""
    purpose: str = ""


@dataclass(frozen=True)
class Example:
    situation: Situation
    choice: str
    day: str
    source: Source


@dataclass(frozen=True)
class Default:
    value: str
    basis: str
    support: int


def _concepts(target, relevant):
    """Allow different providers' labels only with shared, independent anchors.

    No edit distance, dictionary of synonyms or transitive alias expansion.
    Both labels must have been used on at least two of the same subjects in
    the same context. These links cannot establish a preference on their own.
    """
    accepted = {target.concept}
    if not target.concept:
        return accepted
    anchors = {}
    for e in relevant:
        s = e.situation
        if s.purpose == target.purpose and s.concept and s.subject != target.subject:
            anchors.setdefault(s.concept, set()).add(s.subject)
    baseline = anchors.get(target.concept, set())
    for label, subjects in anchors.items():
        if len(baseline & subjects) >= 2 and baseline == subjects:
            accepted.add(label)
    return accepted


def recommend(target: Situation, history, *, shorthand=False) -> Default | None:
    """Prefer deliberate feedback. Never train on our own recommendations.

    A new subject can inherit a default only through independent corrections
    sharing the same concept and purpose. A plain shorthand cannot do that.
    """
    if not target.scope or not target.subject:
        return None
    relevant = [e for e in history if e.situation.scope == target.scope and e.choice
                and e.source in (Source.OBSERVED, Source.CORRECTED)]
    own = [e for e in relevant if e.situation.subject == target.subject]
    if shorthand:
        # An unspecified purpose cannot disambiguate a context-dependent default.
        if any(e.situation.purpose for e in own) or len({e.situation.concept for e in own
                                                       if e.situation.concept}) > 1:
            return None
        local = own
    else:
        concepts = _concepts(target, relevant)
        local = [e for e in own if e.situation.purpose == target.purpose
                 and e.situation.concept in concepts]
    for e in local:
        if e.source == Source.CORRECTED:
            return Default(e.choice, "correction", 1)
    days = {e.day for e in local}
    if len(days) >= 2 and len({e.choice for e in local}) == 1:
        return Default(local[0].choice, "repeat", len(days))
    if shorthand or not target.concept or len({e.choice for e in local}) > 1:
        return None
    peers = {}
    for e in relevant:
        s = e.situation
        if (e.source == Source.CORRECTED and s.subject != target.subject
                and s.purpose == target.purpose and s.concept in concepts):
            peers.setdefault(s.subject, e)
    if len(peers) < 2 or len({e.day for e in peers.values()}) < 2:
        return None
    choices = {e.choice for e in peers.values()}
    if len(choices) != 1 or any(e.choice not in choices for e in local):
        return None
    if len(concepts) > 1 and any(
            e.choice not in choices for e in relevant
            if e.situation.purpose == target.purpose and e.situation.concept in concepts):
        return None
    return Default(choices.pop(), "transfer", len(peers))

"""Offline fielded retrieval. Only immutable catalog text is cached, never trust or read handles."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
import json
from math import isfinite, log, log1p, sqrt
import re
from typing import Protocol, Sequence

from .aliases import normalize
from .registry.models import Capability


class LocalEmbeddingProvider(Protocol):
    """Opt-in, in-process batch encoder. No discovery, installation or network client."""

    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]: ...


_DATA = json.loads(files("ach").joinpath("resources/semantic-concepts.json").read_text(encoding="utf-8"))
_GENERIC = set(_DATA["generic"])
_WORD = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z]{2,})")
_FILLER = re.compile("|".join(map(re.escape, sorted((w for w in _GENERIC if not w.isascii()), key=len, reverse=True))))
_WEIGHTS = (4., 4., 2.5, 1., 1.4)
_INTENTS = [(name, [set(row.split()) for row in rule["any"]], set(rule.get("exclude", [])))
            for name, rule in _DATA["intents"].items()]


def _stem(word):
    if len(word) <= 3 or not word.isalpha():
        return word
    if word == "wording":
        return word
    if word.endswith(("izer", "iser")):
        return word[:-2]
    if word.endswith("ies") and len(word) > 5:
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith(("ss", "is", "us")):
        word = word[:-1]
    for ending in ("ing", "ed"):
        if word.endswith(ending) and len(word) >= len(ending) + 3:
            word = word[:-len(ending)]
            if word[-1:] == word[-2:-1]:
                word = word[:-1]
            break
    return word[:-1] if len(word) > 4 and word.endswith("e") else word


def _words(text):
    return [_stem(w) if w.isascii() else w for w in _WORD.findall(normalize(_CAMEL.sub(" ", text)))]


def _ngrams(word):
    for n in (2, 3):
        for i in range(len(word) - n + 1):
            yield word[i:i+n]


def _lexicon():
    patterns = defaultdict(set)
    for concept, words in _DATA["terms"].items():
        for word in words:
            pieces = _words(word)
            if pieces:
                patterns[" ".join(pieces)].add(concept)
    # English terms use token boundaries. Chinese words can occur inside a run.
    by_first = defaultdict(list)
    for phrase, ids in patterns.items():
        by_first[phrase[0]].append((phrase, ids))
    return by_first, patterns


_TERMS, _PHRASES = _lexicon()
_GENERIC.update(_stem(t) for t in tuple(_GENERIC) if t.isascii())


def concepts(words):
    line = " ".join(words)
    found = set()
    for i, c in enumerate(line):
        if c.isascii() and i and line[i-1] != " ":
            continue
        for phrase, ids in _TERMS.get(c, ()):
            if not line.startswith(phrase, i):
                continue
            end = i + len(phrase)
            if phrase[-1].isascii() and end < len(line) and line[end] != " ":
                continue
            found.update(ids)
    return found


def intents(features):
    return {name for name, rules, veto in _INTENTS
            if not veto & features and any(group <= features for group in rules)}


def _tokens(words):
    for word in words:
        if word.isascii():
            yield word
        else:
            yield from _ngrams(word)
            if len(word) > 3:
                yield word


def generic_request(text):
    words = _WORD.findall(normalize(text))
    return bool(words) and all(w in _GENERIC or (not w.isascii() and not _FILLER.sub("", w)) for w in words)


def _values(value):
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, dict):
        value = (value.get("zh"), value.get("en"))
    if isinstance(value, (list, tuple)):
        return tuple(v for v in value if isinstance(v, str) and v.strip())
    return ()


@lru_cache(maxsize=4096)
def _roman(identifier):
    # Split known transliterations only on whole ID components, never substrings.
    words = _words(identifier)
    pieces = set(words)
    pieces.update(a + b for a, b in zip(words, words[1:]))
    aliases = []
    for chinese, spellings in _DATA["romanized"].items():
        if any(s.replace(" ", "") in pieces for s in spellings) or chinese in pieces:
            aliases.extend([chinese, *spellings, *(s.replace(" ", "") for s in spellings)])
    return tuple(aliases)


@dataclass(frozen=True)
class Document:
    identifier: str
    names: tuple[str, ...]
    triggers: tuple[str, ...]
    descriptions: tuple[str, ...]
    labels: tuple[str, ...]

    @property
    def fields(self):
        return ((self.identifier,), self.names, self.triggers, self.descriptions, self.labels)


def document(cap):
    """Project a fresh snapshot into public matching fields, ignoring bodies and review remarks."""
    meta = cap.source_metadata
    names = [cap.name]
    for field in ("display_names", "display_name", "displayName", "display_name_zh", "display_name_en",
                  "purpose_name", "profession", "purpose_role_context", "aliases", "supplemental_names"):
        if field in meta:
            names.extend(_values(meta[field]))
    names.extend(_roman(cap.id))
    descriptions = _values(meta.get("purpose_descriptions")) or (cap.description,)
    for key in ("summary", "description_zh", "description_en", "profession", "purpose_role_context", "purpose_name"):
        if key in meta:
            descriptions += _values(meta[key])
    return Document(cap.id, tuple(dict.fromkeys(names)),
                    tuple(dict.fromkeys((*_values(meta.get("triggers")), *_values(meta.get("tags")), *cap.tags))),
                    descriptions, (*cap.domains, *cap.functions))


def _vector(words, features, purposes):
    # Separate namespaces prevent a literal word from posing as an intent.
    result = Counter(_tokens(words))
    for word in words:
        if word.isascii():
            for gram in _ngrams(word):
                result["~"+gram] += .18
    for label in features:
        result["#"+label] = 2.
    for purpose in purposes:
        result["!"+purpose] = 4.
    return result


def _unit(components):
    norm = sqrt(sum(v*v for v in components.values())) or 1.
    return {k: v/norm for k, v in components.items()}


def _external(provider, query, docs):
    if provider is None or not docs:
        return {}
    try:
        vectors = provider.embed([query, *(" ".join(d.descriptions) for d in docs)])
        if len(vectors) != len(docs) + 1 or not len(vectors[0]):
            return {}
        unit = []
        for v in vectors:
            if len(v) != len(vectors[0]) or not all(isfinite(x) for x in v):
                return {}
            norm = sqrt(sum(x*x for x in v))
            unit.append([x/norm for x in v] if norm else [0.]*len(v))
        return {i: sum(a*b for a, b in zip(unit[0], v)) for i, v in enumerate(unit[1:])}
    except Exception:
        # An unavailable opt-in model must not disable deterministic retrieval.
        return {}


@dataclass(frozen=True)
class Match:
    bm25: float
    cosine: float
    intent: str | None
    exact: bool
    external: float
    evidence: tuple[str, ...]
    focused: bool
    platform: bool

    def bonus(self):
        return round(min(16, self.bm25 * 1.6) + 16*self.cosine + 12*max(0., self.external))

    def reasons(self):
        result = []
        if self.intent:
            result.append(f"semantic: {self.intent}")
        if self.focused:
            result.append("primary purpose in title")
        if self.platform:
            result.append("requested platform in title")
        if self.bm25 and self.evidence:
            result.append(f"bm25: {self.bm25:.2f} ({', '.join(t[:32] for t in self.evidence)})")
        if self.cosine:
            result.append(f"tfidf: {self.cosine:.2f}")
        if self.external > 0:
            result.append(f"local vector: {self.external:.2f}")
        return tuple(result)


class SemanticIndex:
    """BM25F postings plus sparse TF-IDF vectors for a fixed set of metadata projections."""

    def __init__(self, documents):
        self.documents = documents
        self.postings = defaultdict(list)
        self.names = defaultdict(set)
        self.purposes = []
        self.by_intent = defaultdict(set)
        self.focus = []
        self.title_features = []
        self.platforms = defaultdict(set)
        raw_vectors, df, lengths, frequencies = [], Counter(), [], []
        for i, doc in enumerate(documents):
            fields = [_words(" ".join(field)) for field in doc.fields]
            for label in (doc.identifier, *doc.names, *doc.triggers, *doc.descriptions):
                if label and len(label) <= 128:
                    self.names[normalize(label)].add(i)
            tf = [Counter(_tokens(field)) for field in fields]
            frequencies.append(tf)
            lengths.append([sum(count.values()) for count in tf])
            words = [word for field in fields for word in field]
            # Secondary example sentences and body text cannot declare a purpose.
            primary = [re.split(r"[。！？;；]|[.!?](?:\s|$)|[，,]\s*(?:附带|可选|也可|并支持|optionally)", s, maxsplit=1)[0] for s in doc.descriptions]
            features = concepts(_words(" ".join(primary)) + fields[2])
            # Names distinguish a dedicated method from a secondary example in a long description.
            title = concepts(fields[0]) if any(doc.descriptions) or doc.triggers else set()
            focus = intents(title)
            for key in title:
                if key.startswith("platform"):
                    self.platforms[key].add(i)
            self.title_features.append(title)
            self.focus.append(focus)
            purposes = intents(features) | focus
            self.purposes.append(purposes)
            for purpose in purposes:
                self.by_intent[purpose].add(i)
            vector = _vector(words, features, purposes)
            raw_vectors.append(vector)
            df.update(vector.keys())
        n = len(documents)
        self.common = {t for t, freq in df.items() if n >= 8 and freq >= .6*n}
        self.idf = {t: log1p((n - freq + .5)/(freq + .5)) * (.05 if t in _GENERIC else 1.)
                    for t, freq in df.items()}
        self.vectors = [self._weight(v) for v in raw_vectors]
        means = [sum(col)/n or 1 for col in zip(*lengths)]
        for i, fields in enumerate(frequencies):
            tf = Counter()
            for count, length, mean, weight in zip(fields, lengths[i], means, _WEIGHTS):
                for token, amount in count.items():
                    tf[token] += weight*amount/(.35+.65*length/mean)
            for token, amount in tf.items():
                score = self.idf[token] * (2.2*amount)/(1.2+amount)
                self.postings[token].append((i, score))

    def _weight(self, vector):
        return _unit({t: log1p(v)*self.idf[t] for t, v in vector.items() if t in self.idf})

    def match(self, text, provider=None, *, discovery=False):
        if not text.strip():
            return {}, set()
        words = _words(text)
        features = concepts(words)
        goals = intents(features)
        if discovery and not goals and not generic_request(text):
            # A complete keyword can browse related purposes. It cannot select a task by itself.
            cues = _PHRASES.get(" ".join(words))
            if cues:
                goals = {name for name, rules, veto in _INTENTS if not veto & features
                         and any(group & cues for group in rules)}
        exact = self.names.get(normalize(text), set())
        vec = self._weight(_vector(words, features, goals))
        scores = Counter()
        evidence = defaultdict(list)
        for token in sorted(set(_tokens(words))):
            for i, score in self.postings.get(token, ()):
                scores[i] += score
                if token not in _GENERIC and token not in self.common:
                    evidence[i].append(token)
        external = _external(provider, text, self.documents)
        platform = {i for key in features for i in self.platforms.get(key, ())}
        candidates = set(scores) | exact | platform | {i for i, value in external.items() if value >= .84}
        for purpose in goals:
            candidates.update(self.by_intent.get(purpose, ()))
        found = {}
        for i in sorted(candidates):
            # One ubiquitous cue cannot qualify a candidate. Independent cues can corroborate it.
            if not evidence[i]:
                repeated = {w for w in words if w in self.common and w not in _GENERIC and w in self.vectors[i]}
                if len(repeated) > 1:
                    evidence[i].extend(repeated)
            shared = goals & self.purposes[i]
            overlap = sum(weight*self.vectors[i].get(t, 0.) for t, weight in vec.items())
            strongest = sorted(evidence[i], key=lambda t: (-self.idf[t], t))[:3]
            focused = shared & self.focus[i]
            if "failureMode" in self.title_features[i] and "failureMode" not in features:
                focused = focused - {"debugging"}
            if "offline" in features and "online" in self.title_features[i]:
                continue
            found[i] = Match(scores[i], overlap, min(focused or shared) if shared else None,
                             i in exact, external.get(i, 0.), tuple(strongest), bool(focused), i in platform)
        return found, goals


@lru_cache(maxsize=3)
def _compiled(documents):
    return SemanticIndex(documents)


def index_for(capabilities):
    return _compiled(tuple(document(c) for c in capabilities))


@dataclass(frozen=True)
class SearchCandidate:
    capability: Capability
    literal: bool
    card: dict | None = None


def rank_search(query, candidates, limit, aliases=(), provider=None):
    """Fuse all filtered sources before limiting. Keep the caller's typed read authority."""
    if not query.strip():
        return candidates[:limit]
    q = normalize(query)
    alias_keys = {(kind, normalize(key)) for label, kind, key in aliases if label == q}
    index = index_for(row.capability for row in candidates)
    matches, _ = index.match(query, provider, discovery=True)
    terms = set(_tokens(_words(query))) - _GENERIC
    ranked = []
    for pos, row in enumerate(candidates):
        cap = row.capability
        hit = matches.get(pos)
        key = cap.type, normalize(cap.id)
        direct = key[1] == q
        alias = key in alias_keys
        score = 0
        if hit:
            score = (80 * hit.exact + 35 * bool(hit.intent) + 30 * hit.focused + 35 * hit.platform + min(20, hit.bm25)
                     + 15 * hit.cosine + 24 * max(0., hit.external))
        if not (direct or alias or row.literal or (hit and (
            hit.exact or hit.intent or hit.platform or hit.external >= .84 or
            (terms and terms <= index.vectors[pos].keys())
        ))):
            continue
        ranked.append((-(160*direct + 120*alias + 5*row.literal + score), key, pos))
    return [candidates[pos] for _, _, pos in sorted(ranked)[:limit]]

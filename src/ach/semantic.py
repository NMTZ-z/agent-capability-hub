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
from .entry_terms import entry_terms
from .registry.models import Capability


class LocalEmbeddingProvider(Protocol):
    """Opt-in, in-process batch encoder. No discovery, installation or network client."""

    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]: ...


_DATA = json.loads(files("ach").joinpath("resources/semantic-concepts.json").read_text(encoding="utf-8"))
MODIFIERS = frozenset(_DATA["modifiers"])
_MODIFIER = re.compile("|".join(map(re.escape, sorted(MODIFIERS, key=len, reverse=True))))
_GENERIC = set(_DATA["generic"]) | MODIFIERS
_CHANNELS = {key: terms for key, terms in _DATA["terms"].items() if key.startswith("platformMedia")}
_EXCLUDED_CHANNEL = re.compile(
    r"(?:^|[,;。!?\n])\s*(?:也|请|先)?(?:别|不要|不做|不是|而非|不含|不发|不用|排除|not\b|except\b)[^,;。!?\n]*")
GENERIC_PROFESSIONS = {
    "expert", "assistant", "agent", "specialist", "advisor", "consultant",
    "extractor", "writer", "designer", "developer", "engineer", "helper",
    "专家", "助手", "智能体", "顾问", "工程师", "设计师", "开发者",
}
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


_SENTENCES = re.compile(r"[。！？;；\n]|[.!?](?:\s|$)|[，,]\s*(?:附带|可选|也可|并支持|optionally)")
_DECLARATION = re.compile(
    r"^(?:use(?: it| this (?:tool|skill|method))? (?:when|whenever|for|to)\b|used (?:when|for|to)\b|"
    r"(?:designed|intended|suitable|ideal) for|triggers?(?: when)?|"
    r"适用(?:于|场景)|用于|使用场景|触发(?:条件|场景|词)|当.{1,72}时)", re.I)
_NOISE = re.compile(
    r"(?:^|[。！？;；\n]|[.!?]\s)\s*(?:examples?\b|for (?:example|instance)\b|e\.g\.|usage example|"
    r"(?:do not|never|don't) use\b|not (?:intended|designed) for\b|示例|例如|举例|案例|注意事项|不适用于)", re.I)


@lru_cache(maxsize=4096)
def searchable_description(text):
    return _NOISE.split(text, maxsplit=1)[0]


def purpose_statements(description):
    """Limit later sentences to affirmative declarations before examples."""
    for i, part in enumerate(_SENTENCES.split(description[:1200], maxsplit=6)):
        part = part.strip()
        if i == 0 or (_DECLARATION.match(part) and not re.search(
                r"\b(?:not|never|except|without)\b|不适用|禁止|不要|不得|不用于|例如|示例|https?://", part, re.I)):
            yield part[:400]


def _equivalents():
    labels = {}
    for group in (*_DATA["equivalents"], *_CHANNELS.values()):
        for alias in group:
            phrase = " ".join(_words(alias))
            key = "=" + group[0]
            if not phrase or labels.setdefault(phrase, key) != key:
                raise ValueError("overlapping concept vocabulary")
    pattern = re.compile("|".join(
        r"(?<![a-z0-9])" + re.escape(s) + r"(?![a-z0-9])" if s.isascii() else re.escape(s)
        for s in sorted(labels, key=len, reverse=True)))
    return labels, pattern


_EQUIVALENTS, _PHRASE = _equivalents()
_CHANNEL_TERMS = {"=" + group[0] for group in _CHANNELS.values()}


def _spans(words):
    """A literal and its translation occupy the same query span."""
    line = " ".join(words)
    for m in _PHRASE.finditer(line):
        yield _EQUIVALENTS[m[0]], m.start(), m.end()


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
            # Keep intent phrases intact, but never join adjacent fillers into new evidence.
            for part in _MODIFIER.split(word):
                yield from _ngrams(part)
                if len(part) > 3:
                    yield part


def lexical_text(text):
    return _MODIFIER.sub(" ", text)


def generic_request(text):
    request = re.sub(r"^(?:let['’]s|let us|could you|would you|can you|i['’]d like to)\s+", "", normalize(text))
    words = _WORD.findall(request)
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
    entry: tuple = ((), ())
    localized: tuple = ()
    roles: tuple = ()

    @property
    def fields(self):
        return ((self.identifier,), self.names, self.triggers, self.descriptions + self.roles, self.labels)


def document(cap):
    """Project a fresh snapshot into public matching fields, ignoring bodies and review remarks."""
    meta = cap.source_metadata
    names = [cap.name, *_values(meta.get("name"))]
    for field in ("display_names", "display_name", "displayName", "display_name_zh", "display_name_en",
                  "purpose_name", "profession", "purpose_role_context", "aliases", "supplemental_names"):
        if field in meta:
            names.extend(_values(meta[field]))
    names.extend(_roman(cap.id))
    descriptions = _values(meta.get("purpose_descriptions")) or (cap.description,)
    for key in ("summary", "description_zh", "description_en"):
        if key in meta:
            descriptions += _values(meta[key])
    descriptions = tuple(searchable_description(s) for s in descriptions)
    roles = tuple(v for key in ("profession", "purpose_role_context", "purpose_name") for v in _values(meta.get(key)))
    localized = []
    for key in ("profession", "purpose_role_context", "display_names", "display_name", "displayName"):
        pair = _values(meta.get(key))
        if len(pair) == 2 and pair[0].isascii() != pair[1].isascii():
            localized.append(pair if pair[0].isascii() else pair[::-1])
    return Document(cap.id, tuple(dict.fromkeys(names)),
                    tuple(dict.fromkeys((*_values(meta.get("triggers")), *_values(meta.get("tags")), *cap.tags))),
                    descriptions, (*cap.domains, *cap.functions, *_values(meta.get("domains")), *_values(meta.get("functions"))),
                    cap.entry_keywords or entry_keywords(cap.body), tuple(localized), roles)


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


def entry_keywords(body):
    """Keep only unordered search tokens, never raw Markdown or authorization metadata."""
    if not body:
        return (), ()
    title, lead = entry_terms(body)
    return tuple(tuple(sorted(_signal_tokens(_words(" ".join(parts))))) for parts in (title[:2], lead[:4]))


@dataclass(frozen=True)
class Support:
    weight: float = 0.
    terms: tuple[str, ...] = ()
    title: bool = False
    primary: bool = False
    coverage: int = 0
    declared: int = 0
    anchors: tuple[str, ...] = ()

    @property
    def independent(self):
        return len(self.terms)

    def covers_purpose(self, purpose):
        # A scoped action needs its object too, even when both were translated.
        required = {_EQUIVALENTS.get(w, w) for w in _words(purpose)}
        return len(required) >= 2 and self.declared >= 2 and required <= {
            _EQUIVALENTS.get(t, t) for t in self.terms
        }

    @property
    def strong(self):
        return bool(self.anchors) or self.weight >= 1.15 and self.independent >= 2 and self.primary and (
            self.title or (self.declared >= 2 and self.weight >= 1.6)
        )


def normalized_terms(terms):
    return frozenset(_stem(t) if t.isascii() else t for t in terms)


def _signal_tokens(words):
    return {t for t in _tokens(words) if _informative(t)} | {t for t, _, _ in _spans(words)}


def _informative(t):
    return len(t) >= 2 and t not in _GENERIC and not t.isdecimal() and (t.isascii() or len(t) <= 3)


class CatalogSignals:
    """IDF-weighted support across independent fields and non-overlapping query spans."""

    def __init__(self):
        self.fields = []
        self.labels = []
        self.confirmed = []
        self.postings = defaultdict(set)

    def add(self, fields, doc):
        title = _signal_tokens(fields[0] + fields[1] + fields[2] + fields[4])
        descriptions = _signal_tokens(fields[3])
        heading, lead = map(set, doc.entry)
        i = len(self.fields)
        self.fields.append((title, descriptions, heading, lead))
        labels = _signal_tokens(fields[4])
        # A translated role is evidence for this card only, never a global alias.
        for english, local in doc.localized:
            shared = set(_words(english)) & descriptions
            if len(shared - GENERIC_PROFESSIONS) >= 2:
                labels.update(_signal_tokens(_words(local)))
        self.labels.append(labels)
        identity = _signal_tokens(fields[0] + fields[1])
        self.confirmed.append((identity & descriptions) | (heading & lead))
        for term in title | descriptions | heading | lead:
            self.postings[term].add(i)

    def compile(self):
        n = len(self.fields)
        self.confirmations = Counter(t for terms in self.confirmed for t in terms)
        scale = log1p((n - .5) / 1.5) if n else 1.
        self.rarity = {t: log1p((n - len(ids) + .5) / (len(ids) + .5)) / scale
                       for t, ids in self.postings.items()}
        # Learn high precision translations from repeated bilingual titles. A lone
        # catalog record cannot introduce an alias for unrelated capabilities.
        aligned = defaultdict(set)
        for i, (title, _, _, _) in enumerate(self.fields):
            for t in title:
                if not t.startswith("="):
                    aligned[t].add(i)
        self.bridges = defaultdict(set)
        for word, ids in aligned.items():
            if not word.isascii() or not 2 <= len(ids) <= 32:
                continue
            for term in set().union(*(self.fields[i][0] for i in ids)):
                if term.isascii() or term.startswith("="):
                    continue
                common = len(ids & aligned[term])
                if common >= 2 and 3 * common >= len(ids) + len(aligned[term]):
                    self.bridges[word].add(term)
                    self.bridges[term].add(word)

    def match(self, words):
        spans = {}
        for term, start, end in _spans(words):
            spans.setdefault(term, set(range(start, end)))
        pos = 0
        for word in words:
            for term in _tokens([word]):
                if not _informative(term):
                    continue
                # Adjoining fillers must not form an independent Chinese term.
                if not term.isascii() and len(_FILLER.sub("", term)) < 2:
                    continue
                offset = pos + word.index(term)
                spans.setdefault(term, set(range(offset, offset + len(term))))
            pos += len(word) + 1
        hits = defaultdict(dict)
        for term in spans:
            for token in (term, *sorted(self.bridges.get(term, ()))):
                for i in self.postings.get(token, ()):
                    title, descriptions, heading, lead = self.fields[i]
                    named = token in title or token in heading
                    primary = token in descriptions or (token in lead and token in heading) or token in self.labels[i]
                    strength = 1.8 if token in title else 1.35 if token in heading else 1. if token in descriptions else .5
                    if token in _CHANNEL_TERMS and token in descriptions and not named:
                        strength = 1.5
                    if named and (token in descriptions or token in lead):
                        strength += .45
                    weight = strength * self.rarity[token] * (1. if token == term else .65)
                    hits[i][term] = max(hits[i].get(term, (0., False, False)), (weight, named, primary))
        support = {}
        for i, found in hits.items():
            used, meanings = set(), set()
            total = declared_count = 0
            terms = []
            title = primary = False
            for term in sorted(found, key=lambda t: (-found[t][0], -len(t), t)):
                weight, named, declared = found[term]
                meaning = _EQUIVALENTS.get(term, term)
                if weight < .15 or meaning in meanings or not used.isdisjoint(spans[term]):
                    continue
                meanings.add(meaning)
                used.update(spans[term])
                total += weight
                if declared or named:
                    terms.append(term)
                declared_count += int(declared)
                title |= named
                primary |= declared
            anchors = tuple(t for t in terms if t in self.confirmed[i] and not t.startswith("=") and len(t) >= 3
                            and self.rarity[t] >= .8 and self.confirmations[t] == 1
                            and (t.isascii() or (len(self.postings[t]) == 1 and not _FILLER.search(t))))
            support[i] = Support(total, tuple(terms), title, primary, len(used), declared_count, anchors)
        return support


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
    support: Support = Support()
    named: bool = False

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
        if self.named:
            result.append("distinct catalog name in task")
        if self.support.anchors:
            result.append("rare title term confirmed by purpose")
        if any(t.startswith("=") for t in self.support.terms):
            result.append("bilingual vocabulary")
        if self.support.strong:
            result.append(f"catalog support: {self.support.independent} spans, weight {self.support.weight:.2f}")
        if self.cosine:
            result.append(f"tfidf: {self.cosine:.2f}")
        if self.external > 0:
            result.append(f"local vector: {self.external:.2f}")
        return tuple(result)


class SemanticIndex:
    """BM25F postings plus sparse TF-IDF vectors for a fixed set of metadata projections."""

    def __init__(self, documents):
        self.documents = documents
        self.signals = CatalogSignals()
        self.postings = defaultdict(list)
        self.names = defaultdict(set)
        self.compound_names = defaultdict(set)
        self.purposes = []
        self.by_intent = defaultdict(set)
        self.focus = []
        self.title_features = []
        self.platforms = defaultdict(set)
        self.channels = {}
        raw_vectors, df, lengths, frequencies = [], Counter(), [], []
        for i, doc in enumerate(documents):
            fields = [_words(" ".join(field)) for field in doc.fields]
            for name in doc.names:
                label = normalize(name)
                if not 3 <= len(label) <= 80 or label in GENERIC_PROFESSIONS or generic_request(label):
                    continue
                mixed = re.search(r"[a-z]{2}", label) and re.search(r"[\u3400-\u9fff]{2}", _FILLER.sub("", label))
                if mixed or re.search(r"[\u3400-\u9fff]{3}", label) or len(label.split()) >= 2:
                    self.compound_names[label].add(i)
            for label in (doc.identifier, *doc.names, *doc.triggers, *doc.descriptions):
                if label and len(label) <= 128:
                    self.names[normalize(label)].add(i)
            tf = [Counter(_tokens(field)) for field in fields]
            frequencies.append(tf)
            lengths.append([sum(count.values()) for count in tf])
            words = [word for field in fields for word in field]
            # Secondary example sentences and body text cannot declare a purpose.
            primary = [part for text in doc.descriptions for part in purpose_statements(text)]
            primary_words = _words(" ".join(primary))
            self.signals.add([*fields[:3], primary_words, fields[4]], doc)
            # Roles inform intent without letting a title corroborate itself.
            features = concepts(primary_words + fields[2] + _words(" ".join(doc.roles)))
            # Names distinguish a dedicated method from a secondary example in a long description.
            title = concepts(fields[0]) if any(doc.descriptions) or doc.triggers else set()
            focus = intents(title)
            channels = (features | concepts(fields[0] + fields[1] + fields[4])) & _CHANNELS.keys()
            if channels:
                self.channels[i] = channels
            for key in title:
                if key.startswith("platform") and key not in _CHANNELS:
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
        self.signals.compile()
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

    def channel_scope(self, text):
        """Constrain only channel-specific methods, within a single operation."""
        excluded = set()

        def omit(match):
            denied = concepts(_words(match[0])) & _CHANNELS.keys()
            excluded.update(denied)
            return " " if denied else match[0]

        text = _EXCLUDED_CHANNEL.sub(omit, text).strip()
        requested = concepts(_words(text)) & _CHANNELS.keys()
        if not requested and not excluded:
            return text, set()
        return text, {i for i, channels in self.channels.items()
                      if channels <= excluded or (requested and channels.isdisjoint(requested))}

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
        q = normalize(text)
        exact = self.names.get(q, set())
        named = set()
        for label, owners in self.compound_names.items():
            if len(owners) != 1 or label not in q:
                continue
            left = r"(?<![a-z0-9])" if label[0].isascii() else ""
            right = r"(?![a-z0-9])" if label[-1].isascii() else ""
            if re.search(left + re.escape(label) + right, q):
                named.update(owners)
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
        support = self.signals.match(words)
        candidates = set(scores) | set(support) | exact | named | platform | {i for i, value in external.items() if value >= .84}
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
                             i in exact, external.get(i, 0.), tuple(strongest), bool(focused), i in platform,
                             support.get(i, Support()), i in named)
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
    # Reuse the task parser for typed references, without running eligibility or planning.
    from .resolver import search_references
    requested = search_references(q, candidates, aliases, index.documents)
    query, conflicts = index.channel_scope(query)
    matches, _ = index.match(query, provider, discovery=True)
    terms = set(_tokens(_words(query))) - _GENERIC
    ranked = []
    for pos, row in enumerate(candidates):
        cap = row.capability
        hit = matches.get(pos)
        key = cap.type, normalize(cap.id)
        direct = key[1] == q
        alias = key in alias_keys
        if pos in conflicts and not (direct or alias or key in requested):
            continue
        score = 0
        if hit:
            score = (80 * hit.exact + 90 * hit.named + 35 * bool(hit.intent) + 30 * hit.focused + 35 * hit.platform + min(20, hit.bm25)
                     + 15 * hit.cosine + 24 * max(0., hit.external)
                     + min(75, 13 * hit.support.weight) + 12 * hit.support.strong)
        if not (key in requested or direct or alias or row.literal or (hit and (
            hit.exact or hit.named or hit.intent or hit.platform or hit.external >= .84 or hit.support.strong or
            (hit.support.independent >= 2 and (hit.support.primary or hit.support.title)) or
            (not index.names.get(q) and hit.support.title and hit.support.primary
             and hit.support.weight >= 1.15 and hit.support.coverage >= 2) or
            (terms and terms <= index.vectors[pos].keys())
        ))):
            continue
        ranked.append((key not in requested, -(160*direct + 120*alias + 5*row.literal + score), key, pos))
    return [candidates[pos] for *_, pos in sorted(ranked)[:limit]]

"""Expansion of a target's words into new candidate words (`--expand`).

`compose` (standard library only) recombines the target's own tokens: verbs with
nouns, nouns with nouns in the slots the target already uses, singular/plural.
`neighbours` (optional ML dependencies, see semantic.py) adds words that sit inside
the semantic clusters of the target's words. This module merges both and renders
the result in the target's own naming style.
"""
import collections
import math
import os
import re
import shutil
import sys
import urllib.request
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
VERBS_FILE = DATA_DIR / "verbs.txt"
PARAM_TAILS_FILE = DATA_DIR / "param_tails.txt"
ASSETNOTE_PARAMETERS = (
    "https://wordlists-cdn.assetnote.io/data/automated/httparchive_parameters_top_1m_2026_08_27.txt"
)
PARAM_POOL_TOP = 100_000
HUMANIZE_VERSION = 1
MODES = ("compose", "neighbours")

CAMEL_SPLIT_1 = re.compile(r"([a-z0-9])([A-Z])")
CAMEL_SPLIT_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
SEPARATORS = re.compile(r"[_\-.\s]+")
TOKEN = re.compile(r"^[a-z][a-z0-9]{1,24}$")
PARAM_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]{0,39}$")


def humanize(word):
    "getUserById / user_profile / user-profile -> 'get user by id', 'user profile'"
    text = CAMEL_SPLIT_1.sub(r"\1 \2", word)
    text = CAMEL_SPLIT_2.sub(r"\1 \2", text)
    return SEPARATORS.sub(" ", text).strip().lower()


def tokens(word):
    return humanize(word).split()


def load_verbs(path=VERBS_FILE):
    with open(path, encoding="utf-8") as file:
        return [line.strip().lower() for line in file if line.strip() and not line.startswith("#")]


def load_param_tails(path=PARAM_TAILS_FILE):
    "Common last parts of parameter names (id, url, token...) to combine with the target's own"
    return load_verbs(path)


def default_cache_dir():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(base) / "wordlist_generator"


def download(url, destination):
    "Downloads once into the cache; later calls reuse the file"
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        return destination
    print(f"Downloading {url}", file=sys.stderr, flush=True)
    temporary = destination.with_suffix(".part")
    request = urllib.request.Request(url, headers={"User-Agent": "wordlist_generator"})
    with urllib.request.urlopen(request, timeout=120) as response, open(temporary, "wb") as file:
        shutil.copyfileobj(response, file)
    os.replace(temporary, destination)
    return destination


def param_names(cache_dir=None, top=PARAM_POOL_TOP):
    "Assetnote's most common parameter names on the web, most common first, case kept"
    cache_dir = Path(cache_dir) if cache_dir else default_cache_dir()
    path = download(ASSETNOTE_PARAMETERS, cache_dir / "downloads" / Path(ASSETNOTE_PARAMETERS).name)
    names, seen = [], set()
    with open(path, encoding="utf-8", errors="replace") as file:
        for line in file:
            name = line.strip()
            # Names of 1-2 characters and single English stop words are too generic to suggest
            if PARAM_NAME.match(name) and len(name) >= 3 and name.count(".") <= 1 and name not in seen:
                seen.add(name)
                names.append(name)
                if len(names) >= top:
                    break
    return names


def param_ranks(cache_dir=None):
    return {name: rank for rank, name in enumerate(param_names(cache_dir))}


def detect_style(seeds, default="-"):
    "The separator most multi-token seeds use: '-', '_', 'camel' or '' (joined)"
    votes = collections.Counter()
    for seed in seeds:
        if len(tokens(seed)) < 2:
            continue
        if "-" in seed:
            votes["-"] += 1
        elif "_" in seed:
            votes["_"] += 1
        elif re.search(r"[a-z][A-Z]", seed):
            votes["camel"] += 1
        else:
            votes[""] += 1
    return votes.most_common(1)[0][0] if votes else default


def render(parts, style):
    if style == "camel":
        return parts[0] + "".join(part.capitalize() for part in parts[1:])
    return style.join(parts)


def plural_variants(noun):
    "Simple English singular/plural of one noun"
    if noun.endswith("ies") and len(noun) > 4:
        return [noun[:-3] + "y"]
    if noun.endswith(("ses", "xes", "ches", "shes")):
        return [noun[:-2]]
    if noun.endswith("s") and not noun.endswith("ss"):
        return [noun[:-1]]
    if noun.endswith("y") and len(noun) > 2 and noun[-2] not in "aeiou":
        return [noun[:-1] + "ies"]
    if noun.endswith(("s", "x", "ch", "sh")):
        return [noun + "es"]
    return [noun + "s"]


def same_stem(a, b):
    "True for token pairs that are one word twice: pay/paypal, payment/payments"
    return a == b or a.startswith(b) or b.startswith(a) or a.rstrip("s") == b.rstrip("s")


def compose(seeds, pool_rank=None, limit=500, per_head=20, verbs=None, extra_tails=(), default_style="-"):
    """Recombines the tokens of `seeds` (a Counter of word -> how often the target uses it).
    Score = log(1 + min(support(a), support(b))) + 1[joined word is in the pool] / log(2 + pool rank),
    where support(t) is how many seeds contain token t. Returns [(word, score, reason)]."""
    pool_rank = pool_rank or {}
    verbs = set(verbs if verbs is not None else load_verbs())
    style = detect_style(seeds, default_style)
    support = collections.Counter()
    pairs = set()
    seed_keys = set()
    for seed in seeds:
        parts = [part for part in tokens(seed) if TOKEN.match(part)]
        seed_keys.add(" ".join(tokens(seed)))
        support.update(set(parts))
        if len(parts) == 2:
            pairs.add(tuple(parts))
    if not support:
        return []

    nouns = [t for t, _ in support.most_common() if t not in verbs and len(t) >= 3][:300]
    observed_verbs = [t for t, _ in support.most_common() if t in verbs]
    all_verbs = observed_verbs + sorted(verbs - set(observed_verbs))
    heads = {a for a, _ in pairs}
    tails = {b for _, b in pairs}
    tail_order = {}
    for position, tail in enumerate(extra_tails):
        # Common endings (id, url, token) count as seen once, so they rank below the target's own;
        # among themselves the list order breaks ties (id before hash)
        tails.add(tail)
        support[tail] = max(support[tail], 1)
        tail_order[tail] = position
    if extra_tails:
        heads |= {t for t in nouns if t not in extra_tails}

    def pool_bonus(parts):
        best = None
        for candidate in (render(parts, "-"), render(parts, "_"), render(parts, "")):
            rank = pool_rank.get(candidate)
            if rank is not None and (best is None or rank < best):
                best = rank
        return 0.0 if best is None else 1.0 / math.log(2 + best)

    candidates = {}

    def add(parts, reason, support_of=None):
        key = " ".join(parts)
        if key in seed_keys or " ".join(reversed(parts)) in seed_keys:
            return
        if len(parts) == 2 and same_stem(*parts):
            return  # pay-paypal, payment-payments
        score = math.log(1 + min(support[p] for p in (support_of or parts))) + pool_bonus(parts)
        score -= 1e-4 * tail_order.get(parts[-1], 0)
        if key not in candidates or score > candidates[key][1]:
            candidates[key] = (parts, score, reason)

    for verb in all_verbs:
        for noun in nouns:
            add([verb, noun], "verb+noun")
    for head in heads:
        for tail in tails:
            if head != tail and head not in verbs:
                add([head, tail], "noun+noun")
    for noun in nouns:
        if len(noun) >= 4:
            for variant in plural_variants(noun):
                if variant not in support:
                    add([variant], "plural", support_of=[noun])

    ranked = sorted(candidates.values(), key=lambda item: (-round(item[1], 6), " ".join(item[0])))
    per_head_count = collections.Counter()
    result = []
    for parts, score, reason in ranked:
        if score <= 0:
            continue
        if per_head_count[parts[0]] >= per_head:
            continue
        per_head_count[parts[0]] += 1
        result.append((render(parts, style), score, reason))
        if len(result) >= limit:
            break
    return result


def merge(streams, limit, exclude_keys=(), weights=None):
    """Round-robin over ranked streams [(word, ...)], `weights[i]` items from stream i per round.
    Drops words whose humanized form is excluded or already taken."""
    weights = weights or [1] * len(streams)
    taken = set(exclude_keys)
    iterators = [iter(stream) for stream in streams]
    result = []
    while iterators and len(result) < limit:
        still_open = []
        for iterator, weight in zip(iterators, weights):
            exhausted = False
            for _ in range(weight):
                item = next(iterator, None)
                while item is not None and humanize(item[0]) in taken:
                    item = next(iterator, None)
                if item is None:
                    exhausted = True
                    break
                taken.add(humanize(item[0]))
                result.append(item)
                if len(result) >= limit:
                    return result
            if not exhausted:
                still_open.append((iterator, weight))
        iterators = [it for it, _ in still_open]
        weights = [w for _, w in still_open]
    return result


def read_seeds_file(path):
    """One word per line. A line with several words ('car, motorcycle, bicycle')
    is an explicit cluster. Returns (Counter of all words, list of explicit clusters)."""
    words = collections.Counter()
    clusters = []
    with open(path, encoding="utf-8") as file:
        for line in file:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            members = [m for m in re.split(r"[,\s]+", line) if m]
            words.update(members)
            if len(members) > 1:
                clusters.append(members)
    return words, clusters

#!/usr/bin/env python3
"""Generate a target-specific wordlist from the URLs gau knows about."""
import sys

if sys.version_info < (3, 11):
    sys.exit("wordlist_generator needs Python 3.11 or newer")

import argparse
import asyncio
import collections
import hashlib
import multiprocessing
import os
import re
import signal
import subprocess
import threading
import zlib
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp
from bs4 import BeautifulSoup, Comment
from bs4.dammit import EncodingDetector

BASE_DIR = Path(__file__).resolve().parent
DENYLISTS_DIR = BASE_DIR / "denylists"
COMMON_PATHS_DENYLIST = DENYLISTS_DIR / "raft-large-directories-lowercase.txt"
ALLOW_EXTENSIONS_FILE = BASE_DIR / "parsing_allow_extensions.txt"
DENY_EXTENSIONS_FILE = BASE_DIR / "scraping_deny_extensions.txt"

DEFAULT_AMOUNT = 2000
GAU_OVERSAMPLE = 5  # read this many times --amount usable URLs, then sample them evenly
GAU_TIMEOUT = 600
DEFAULT_MAX_FANOUT = 30

CONCURRENCY = 50
PER_HOST_CONCURRENCY = 10
HOST_FAILURE_LIMIT = 5  # consecutive network failures before a host is skipped
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=10, sock_read=15)
MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024
PARSE_WORKERS = min(8, os.cpu_count() or 1)
MAX_POOL_RESTARTS = 20
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)

EXIT_USAGE = 2
EXIT_NO_URLS = 3
EXIT_INTERRUPTED = 130
GAU_INSTALL_HINT = "go install github.com/lc/gau/v2/cmd/gau@latest"

# Thanks to https://github.com/BonJarber/SecUtils/tree/master/clean_wordlist
DIGIT_RULES = (
    r"[0-9]{4,}",  # 4 or more consecutive digits
    r"[0-9]{3,}$",  # Ends with 3 or more digits
)
SHAPE_RULES = (
    r"[!(),%&\s\[\]<>:$*+'\"{}|\\^`;=]",  # Noisy characters, query and matrix parameters
    r".{100,}",  # 100 or more characters
    r"^.{1,2}$",  # One or two characters: almost always noise in a unique wordlist
    r"(?:^|[._-])(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,}(?:$|[._-])",  # Hex ids, bundle hashes
    r"[a-z0-9]{32}",  # MD5 hash or similar
    r"[0-9]+[A-Z0-9]{5,}",  # Number followed by 5 or more numbers and letters
    r"\w{8}-\w{4}-\w{4}-\w{4}-\w{12}",  # UUIDs
    r"[0-9]+[a-zA-Z]+[0-9]+[a-zA-Z]+[0-9]+",  # Mixed numbers and letters
    r"^AA[\w-]{20,}$",  # Dropbox-style share keys
    r"(?i)(?:^|[^a-z0-9])u00[0-9a-f]{2}",  # Leftovers of JSON escapes like \u003c
)
WORD_NOISE = tuple(re.compile(rule) for rule in SHAPE_RULES + DIGIT_RULES)
# Years and version numbers are normal in real filenames: report-2023.pdf
FILE_NOISE = tuple(re.compile(rule) for rule in SHAPE_RULES)
# Parameter names: short ones (id, q, v) are real, brackets are normal (filter[name], ids[])
PARAM_NOISE = tuple(
    re.compile(rule)
    for rule in (r"[^A-Za-z0-9_.\-\[\]]", r"^\[|\[\[|\]\]", r"\..*\.") + SHAPE_RULES[1:2] + SHAPE_RULES[3:]
)
TRACKING_PARAMS = re.compile(
    r"^(utm|utm_\w+|hsa_\w+|gad_\w+|gclid|gclsrc|dclid|fbclid|msclkid|yclid|igshid|mc_cid|mc_eid|_ga|_gl|_hs\w+|__hs\w+"
    r"|mkt_tok|_rsc|_ptid|cb|_|__)$",
    re.IGNORECASE,
)
FORM_FIELDS = ("input", "select", "textarea", "button")

WORD = re.compile(r"[A-Za-z0-9_]+")
JSON_ESCAPE = re.compile(r"\\u[0-9a-fA-F]{4}")
MAX_WORD_LENGTH = 99  # longer tokens are always dropped by the ".{100,}" noise rule
HAS_LETTER = re.compile(r"[a-zA-Z]")
LOWER_RUN = re.compile(r"[a-z]{4,}")
BUNDLE_HASH_SUFFIX = re.compile(r"[-.]([A-Za-z0-9]{8})\.(?:m?js|css)$")  # Authorize-CAkixKSU.js
CHUNK_SEPARATORS = re.compile(r"[._-]+")
URL_LINE = re.compile(r"^https?://", re.IGNORECASE)
DOMAIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*$")
COMMENT_HAS_WORD = re.compile(r"[A-Za-z]{3}")
CONDITIONAL_COMMENT = re.compile(r"^\[if [^\]]*\]|<!\[endif\]|^\[endif\]", re.IGNORECASE)
NON_TEXT_TAGS = ("script", "style", "noscript", "template")
LINK_ATTRIBUTES = ("href", "src", "action", "formaction", "data-src", "data-href")
TEXT_CONTENT_TYPES = ("text/", "html", "xml", "json")
GZIP_ANY = zlib.MAX_WBITS | 32  # accepts both gzip and zlib headers


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def non_negative_int(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be zero or a positive integer")
    return number


def domain_name(value):
    "Validates the target so it can never be read by gau as an option"
    value = value.strip().lower().rstrip(".")
    if not DOMAIN.match(value):
        raise argparse.ArgumentTypeError(f"'{value}' is not a domain name, e.g. example.com")
    return value


EXPAND_MODES = ("compose", "neighbours")


def expand_modes(value):
    modes = [m.strip() for m in value.split(",") if m.strip()]
    unknown = [m for m in modes if m not in EXPAND_MODES]
    if not modes or unknown:
        raise argparse.ArgumentTypeError(f"choose from {', '.join(EXPAND_MODES)}")
    return tuple(dict.fromkeys(modes))


def fraction(value):
    number = float(value)
    if not 0 < number < 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1, e.g. 0.75")
    return number


def header(value):
    name, separator, content = value.partition(":")
    if not separator or not name.strip():
        raise argparse.ArgumentTypeError("headers look like 'Name: value'")
    return name.strip(), content.strip()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="""Generates a wordlist unique to the target.
        Extracts words and comments from pages and directories and filenames from URLs.
        By default takes 2000 URLs from gau and prints the words found on those pages."""
    )
    parser.add_argument("--domain", "-domain", "-d", type=domain_name, help="Domain of the target")
    parser.add_argument(
        "--amount",
        "-amount",
        "-a",
        nargs="?",
        type=positive_int,
        default=DEFAULT_AMOUNT,
        const=DEFAULT_AMOUNT,
        help="Amount of gau URLs to use (default %(default)s)",
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--comments",
        "-comments",
        "-c",
        action="store_true",
        help="Extract only HTML comments, one per line, without the word filters",
    )
    mode.add_argument(
        "--files",
        "-files",
        "-f",
        action="store_true",
        help="""Extract only filenames.
        E.g 'http://example.com/test.php' will print 'test.php'""",
    )
    mode.add_argument(
        "--params",
        "-p",
        action="store_true",
        help="""Extract only parameter names, e.g. 'https://x.com/a?user_id=1&debug=' prints 'user_id', 'debug'.
        One per line, ready for x8 -w. Tracking parameters (utm_*, gclid, ...) are skipped""",
    )
    mode.add_argument(
        "--dir",
        "-dir",
        "-directories",
        action="store_true",
        help="""Extract only directories.
        E.g 'https://hackerone.com/test/folder/' will print 'test', 'folder'""",
    )

    parser.add_argument(
        "--links",
        action="store_true",
        help="With -dir, -files or -p: also fetch the pages and use their same-site links "
        "(and, for -p, the names of their form fields)",
    )
    parser.add_argument(
        "--max-fanout",
        type=non_negative_int,
        default=DEFAULT_MAX_FANOUT,
        help="""With -dir: drop leaf segments whose parent has more than this many children,
        which are almost always usernames, slugs or IDs. 0 keeps everything (default %(default)s)""",
    )
    parser.add_argument(
        "--gau-lines",
        type=positive_int,
        help=f"Usable gau URLs to read before sampling --amount of them (default {GAU_OVERSAMPLE}x --amount)",
    )
    parser.add_argument(
        "--gau-timeout",
        type=positive_int,
        default=GAU_TIMEOUT,
        help="Seconds to wait for gau before using the URLs collected so far (default %(default)s)",
    )
    parser.add_argument("--user-agent", default=USER_AGENT, help="User-Agent for page requests")
    parser.add_argument(
        "--header", "-H", type=header, action="append", default=[], help="Extra request header, 'Name: value'"
    )
    parser.add_argument("--proxy", help="HTTP proxy for page requests, e.g. http://127.0.0.1:8080")
    parser.add_argument(
        "--verify-tls",
        action="store_true",
        help="Verify TLS certificates (off by default so staging hosts with bad certs still count)",
    )
    expansion = parser.add_argument_group(
        "expansion",
        "With -x the tool prints only NEW words related to what it found, best first, "
        "instead of the found words themselves.",
    )
    expansion.add_argument(
        "--expand",
        "-x",
        nargs="?",
        const=",".join(EXPAND_MODES),
        type=expand_modes,
        help="compose (recombine the target's tokens), neighbours (words inside the semantic "
        "clusters of the target's words) or both, comma-separated (default: both)",
    )
    expansion.add_argument(
        "--coverage",
        type=fraction,
        default=0.75,
        help="Cluster width for neighbours: share of a cluster's own members a new word must be as "
        "typical as. Higher is wider and always a superset (default %(default)s)",
    )
    expansion.add_argument("--limit", type=positive_int, default=500, help="Words to print (default %(default)s)")
    expansion.add_argument(
        "--per-cluster", type=positive_int, default=50, help="Neighbours per cluster (default %(default)s)"
    )
    expansion.add_argument(
        "--pool",
        help="Words neighbours are chosen from: raft (bundled), web (raft + Assetnote + common English), "
        "params (Assetnote's top parameter names) or a path to a word list. Downloaded pools are fetched "
        "once. Default: params with -p, raft otherwise",
    )
    expansion.add_argument(
        "--seeds",
        help="File with seed words, one per line; a line with several words ('car, motorcycle, bicycle') "
        "is a cluster of its own. Works without -d",
    )
    expansion.add_argument("--max-seeds", type=positive_int, default=5000, help="Most frequent seeds to use")
    expansion.add_argument("--explain", action="store_true", help="Print a TSV with scores and clusters")
    expansion.add_argument("--cache-dir", help="Where the model and embedded pools are cached")

    args = parser.parse_args(argv)
    if args.links and not (args.dir or args.files or args.params):
        parser.error("--links only works together with -dir, -files or -p")
    if not args.domain and not args.seeds:
        parser.error("the following arguments are required: -d/--domain (or --seeds with -x)")
    if args.seeds and not args.expand:
        parser.error("--seeds only works together with -x/--expand")
    if args.expand and args.comments:
        parser.error("-x does not work with -c: comments are sentences, not words")
    if args.pool is None:
        args.pool = "params" if args.params else "raft"
    return args


def read_lines(path):
    "Returns non-empty stripped lines of a text file"
    with open(path, encoding="utf-8", errors="replace") as file:
        return [line.strip() for line in file if line.strip()]


def load_denylist(paths=None):
    "Returns lowercased words from the given files, or from every file in denylists/"
    if paths is None:
        paths = sorted(path for path in DENYLISTS_DIR.iterdir() if path.is_file())
    denylist = set()
    for path in paths:
        denylist.update(word.lower() for word in read_lines(path))
    return denylist


def load_extensions(path):
    return {extension.lower().lstrip(".") for extension in read_lines(path)}


def url_parts(url):
    "Returns urlsplit(url), or None for URLs Python cannot parse, like 'https://x.com]/a'"
    try:
        parts = urlsplit(url)
        parts.hostname  # raises ValueError on a broken IPv6 netloc
        return parts
    except ValueError:
        return None


def url_host(url):
    parts = url_parts(url)
    return (parts.hostname or "") if parts else ""


def url_segments(url):
    "Returns the percent-decoded path segments of a URL"
    parts = url_parts(url)
    if parts is None:
        return []
    return [unquote(segment) for segment in parts.path.split("/")]


def path_has_slash(url):
    parts = url_parts(url)
    return bool(parts) and parts.path.endswith("/")


def split_filename(name):
    "Returns (stem, extension) and treats dotfiles like '.htaccess' as extension-only names"
    if name.startswith(".") and name.count(".") == 1:
        return "", name[1:].lower()
    stem, extension = os.path.splitext(name)
    return stem, extension[1:].lower()


def url_extension(url):
    "Returns the lowercased file extension of a URL path, without the dot"
    segments = url_segments(url)
    return split_filename(segments[-1])[1] if segments else ""


def in_scope(host, domain):
    host = (host or "").lower().rstrip(".")
    return host == domain or host.endswith("." + domain)


def has_strange_characters(word):
    "Non-ASCII symbols and truncation marks ('…', '␝', '’') never belong in a path or word"
    return any(not (char.isalnum() or char in "-_.~@") for char in word if ord(char) > 127)


def mixes_upper_lower_digit(chunk):
    return any(c.isupper() for c in chunk) and any(c.islower() for c in chunk) and any(c.isdigit() for c in chunk)


def is_random_chunk(chunk):
    """True for chunks that read as generated, not written.
    10+ characters with no lowercase run of 4: keys and invite codes like 3DljvIuDG9.
    Exactly 8 mixed-case characters with a digit before or between letters: hashes like
    ogVLWx9T or Qz75D8gU, but not iPhone15 or ChaCha20. Bundler hashes without digits
    (Authorize-CAkixKSU.js) are caught by their position in the filename instead."""
    if not chunk.isascii() or not chunk.isalnum():
        return False
    has_upper = any(c.isupper() for c in chunk)
    has_lower = any(c.islower() for c in chunk)
    if len(chunk) >= 10:
        return mixes_upper_lower_digit(chunk) and not LOWER_RUN.search(chunk)
    if len(chunk) == 8 and has_upper and has_lower:
        # A digit before or between letters: Qz75D8gU, HVTZu1O7; not iPhone15 or BLHeli32
        return not chunk.rstrip("0123456789").isalpha()
    return False


def looks_random(word):
    "Any chunk between '_', '-' and '.' is generated: keys, invite codes, content hashes"
    suffix = BUNDLE_HASH_SUFFIX.search(word)
    if suffix and any(c.isupper() for c in suffix[1]) and any(c.islower() for c in suffix[1]):
        return True
    return any(is_random_chunk(chunk) for chunk in CHUNK_SEPARATORS.split(word))


def is_clean(word, denylist, noise=WORD_NOISE):
    "True if the word has a letter, is not in the denylist and matches none of the noise rules"
    if not HAS_LETTER.search(word) or word.lower() in denylist:
        return False
    if looks_random(word) or has_strange_characters(word):
        return False
    return not any(regex.search(word) for regex in noise)


def filter_scrape_urls(urls, deny_extensions):
    "Returns URLs whose extension is not in scraping_deny_extensions.txt"
    return {url for url in urls if url_extension(url) not in deny_extensions}


def extract_files(urls, allow_extensions):
    """Extract filenames from URLs, not from pages.
    Uses parsing_allow_extensions.txt as the allow list.
    Skips names with no letters, like '123.php'."""
    files = set()
    for url in urls:
        segments = url_segments(url)
        name = segments[-1] if segments else ""
        stem, extension = split_filename(name)
        if extension in allow_extensions and HAS_LETTER.search(stem or name):
            files.add(name)
    return files


def extract_directories(urls, max_fanout=0):
    """Extract directories from URLs, including dot-directories like '.git'.
    With max_fanout, a segment is dropped when every parent it appears under has more than
    max_fanout distinct children and it never has children itself: /<username>, /p/<slug>."""
    children = collections.defaultdict(set)
    occurrences = collections.defaultdict(set)
    parents = set()
    for url in urls:
        host = url_host(url)
        segments = [segment for segment in url_segments(url) if segment]
        for position, segment in enumerate(segments):
            last = position == len(segments) - 1
            if last and ("." in segment[1:] or (segment.startswith(".") and not path_has_slash(url))):
                continue  # A filename like 'index.php' or '.htaccess', not a directory
            parent = (host, tuple(segments[:position]))
            node = (host, tuple(segments[: position + 1]))
            children[parent].add(segment)
            occurrences[segment].add((parent, node))
            if position < len(segments) - 1:
                parents.add(node)

    directories = set()
    for segment, places in occurrences.items():
        if not HAS_LETTER.search(segment) or "." in segment[1:]:
            continue
        if max_fanout and all(
            len(children[parent]) > max_fanout and node not in parents for parent, node in places
        ):
            continue
        directories.add(segment)
    return directories


def parse_html(page):
    "Parses a page with lxml, falling back to html.parser on markup lxml rejects"
    try:
        return BeautifulSoup(page, "lxml")
    except Exception:
        return BeautifulSoup(page, "html.parser")


def page_words(page, url=None):
    "Returns words from page text and comments, ignoring script and style contents"
    soup = parse_html(page)
    for tag in soup(NON_TEXT_TAGS):
        tag.decompose()
    words = set()
    for text in soup.find_all(string=True):
        text = JSON_ESCAPE.sub(" ", text)
        words.update(
            token for token in WORD.findall(text) if len(token) <= MAX_WORD_LENGTH and HAS_LETTER.search(token)
        )
    return words


def page_comments(page, url=None):
    """Returns HTML comments of a page, one line each.
    Skips framework markers ('$', '/$', 't.1.425.14.0') and IE conditional comments."""
    soup = parse_html(page)
    comments = set()
    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        line = " ".join(comment.split())
        if COMMENT_HAS_WORD.search(line) and not CONDITIONAL_COMMENT.search(line):
            comments.add(line)
    return comments


def page_links(page, url=None):
    "Returns absolute http(s) URLs the page links to"
    soup = parse_html(page)
    links = set()
    for tag in soup.find_all(True):
        for attribute in LINK_ATTRIBUTES:
            value = tag.get(attribute)
            if not isinstance(value, str) or not value.strip():
                continue
            try:
                absolute = urljoin(url or "", value.strip())
            except ValueError:
                continue
            parts = url_parts(absolute)
            if parts and parts.scheme in ("http", "https") and parts.hostname:
                links.add(absolute.split("#")[0])
    return links


def query_param_names(url):
    "Names of the query parameters of a URL, in order: '/a?id=1&x[]=2&debug' -> ['id', 'x[]', 'debug']"
    parts = url_parts(url)
    if parts is None or not parts.query:
        return []
    return [unquote(pair.split("=", 1)[0]).strip() for pair in parts.query.split("&") if pair.split("=", 1)[0]]


def is_param(name):
    return bool(name) and is_clean(name, set(), PARAM_NOISE) and not TRACKING_PARAMS.match(name)


def extract_params(urls):
    "Counter of parameter names: how many URLs use each one"
    counts = collections.Counter()
    for url in urls:
        counts.update({name for name in query_param_names(url) if is_param(name)})
    return counts


def page_params(page, url=None):
    "Parameter names a page reveals: query names of its links and names of its form fields"
    soup = parse_html(page)
    names = set()
    for link in page_links(page, url):
        names.update(query_param_names(link))
    for tag in soup.find_all(FORM_FIELDS):
        value = tag.get("name")
        if isinstance(value, str):
            names.add(value.strip())
    return {name for name in names if is_param(name)}


def dedupe_templates(lines):
    "Keeps one line per template that differs only in digits: 'Rendered at 12:00' vs '13:05'"
    best = {}
    for line in lines:
        key = re.sub(r"[0-9]+", "0", line)
        if key not in best or line < best[key]:
            best[key] = line
    return set(best.values())


def extract_words(pages):
    return set().union(*(page_words(page) for page in pages))


def extract_comments(pages):
    return set().union(*(page_comments(page) for page in pages))


def spread_sample(urls, amount):
    """Picks `amount` URLs spread over the whole gau output instead of its first lines.
    gau output is sorted, so the first N lines are often one prefix like /0-day-user/...
    URLs are taken in a stable pseudo-random order (md5), at most amount/20 per
    (host, first path segment) bucket first, so one huge bucket like /_next/image cannot
    fill the sample; the rest is filled in the same order."""
    if len(urls) <= amount:
        return list(urls)
    ordered = sorted(urls, key=lambda url: hashlib.md5(url.encode()).digest())
    cap = max(1, amount // 20)
    per_bucket = collections.Counter()
    sample, rest = [], []
    for url in ordered:
        segments = url_segments(url)
        bucket = (url_host(url), segments[1] if len(segments) > 2 else "")
        if len(sample) < amount and per_bucket[bucket] < cap:
            per_bucket[bucket] += 1
            sample.append(url)
        else:
            rest.append(url)
    return sample + rest[: amount - len(sample)]


def get_gau_urls(domain, amount, gau_args=(), accept=None, max_lines=None, timeout=GAU_TIMEOUT):
    """Reads up to `max_lines` usable, distinct URLs from gau and returns `amount` of them.
    Lines that are not http(s) URLs (gau logs, JSON output), URLs a provider truncated with '…',
    and URLs `accept` rejects do not count."""
    max_lines = max(max_lines or amount, amount)
    try:
        process = subprocess.Popen(
            ["gau", *gau_args, domain],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            text=True,
            errors="replace",
        )
    except FileNotFoundError:
        sys.exit(f"gau was not found in PATH. Install it with: {GAU_INSTALL_HINT}")
    except OSError as error:
        sys.exit(f"Could not run gau: {error}")

    timed_out = threading.Event()

    def stop_gau():
        timed_out.set()
        process.kill()

    timer = threading.Timer(timeout, stop_gau)
    timer.daemon = True
    timer.start()

    urls, seen, reached_eof = [], set(), False
    try:
        for line in process.stdout:
            url = line.strip()
            if not URL_LINE.match(url) or "\u2026" in url or url in seen or url_parts(url) is None:
                continue
            seen.add(url)
            if accept is None or accept(url):
                urls.append(url)
                if len(urls) >= max_lines:
                    break
        else:
            reached_eof = True
    finally:
        timer.cancel()
        if not reached_eof and process.poll() is None:
            # Enough URLs, an error, or Ctrl-C: never leave gau running in the background
            process.terminate()
        process.stdout.close()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    if timed_out.is_set():
        print(f"gau timed out after {timeout}s, using the {len(urls)} URLs collected so far", file=sys.stderr)
    elif reached_eof and process.returncode != 0:
        sys.exit(f"gau exited with code {process.returncode}")
    return spread_sample(urls, amount)


def is_text_response(content_type, first_chunk):
    "True for pages worth parsing: a textual Content-Type (or none) and no NUL bytes"
    content_type = content_type.lower()
    if content_type and not any(kind in content_type for kind in TEXT_CONTENT_TYPES):
        return False
    return b"\0" not in first_chunk[:1024]


def make_decompressor(content_encoding):
    "Returns a zlib decompressor for gzip/deflate, None for identity, False for unsupported"
    encoding = content_encoding.lower().strip()
    if encoding in ("", "identity"):
        return None
    if encoding in ("gzip", "x-gzip", "deflate"):
        return zlib.decompressobj(GZIP_ANY)
    return False


async def fetch_page(session, url, scope=None, proxy=None):
    """Returns (body bytes, charset) or None for pages that should be skipped.
    Network errors propagate so the caller can count failures per host.
    Decompresses manually, so a gzip bomb stops at MAX_PAGE_BYTES of output."""
    try:
        async with session.get(url, proxy=proxy) as response:
            if scope and not in_scope(response.url.host, scope):
                return None  # redirected off the target
            decompressor = make_decompressor(response.headers.get("Content-Encoding", ""))
            if decompressor is False:
                return None
            content_type = response.headers.get("Content-Type", "")
            body = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                if decompressor is not None:
                    chunk = decompressor.decompress(chunk, MAX_PAGE_BYTES - len(body))
                if chunk and not body and not is_text_response(content_type, chunk):
                    return None
                body += chunk[: MAX_PAGE_BYTES - len(body)]
                if len(body) >= MAX_PAGE_BYTES:
                    break
            return bytes(body), response.charset
    except (ValueError, zlib.error):
        return None  # Unusable URL or corrupt compressed body


def decode_page(body, charset=None):
    "Decodes a page using the header charset, then <meta charset>, then UTF-8"
    charset = charset or EncodingDetector.find_declared_encoding(body, is_html=True) or "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except (LookupError, UnicodeError):
        return body.decode("utf-8", errors="replace")


def parse_job(extractor, body, charset, url):
    "Runs in a worker process: decode and parse one page. A page nothing can parse yields nothing"
    try:
        return extractor(decode_page(body, charset), url)
    except Exception:
        return set()


def make_executor():
    return ProcessPoolExecutor(max_workers=PARSE_WORKERS, mp_context=multiprocessing.get_context("spawn"))


def make_session(user_agent=USER_AGENT, headers=(), verify_tls=False):
    request_headers = {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}
    request_headers.update(headers)
    return aiohttp.ClientSession(
        timeout=REQUEST_TIMEOUT,
        headers=request_headers,
        auto_decompress=False,
        trust_env=True,
        max_line_size=MAX_HEADER_BYTES,
        max_field_size=MAX_HEADER_BYTES,
        connector=aiohttp.TCPConnector(
            limit=CONCURRENCY, limit_per_host=PER_HOST_CONCURRENCY, ssl=None if verify_tls else False
        ),
    )


async def scrape(urls, extractor, result, scope=None, executor=None, proxy=None, **session_options):
    """Downloads pages and adds what `extractor` finds on each one to `result`.
    `result` is filled as pages arrive, so an interrupted run keeps what it already found.
    A page holds its concurrency slot until it is parsed, so at most CONCURRENCY
    pages are in memory at a time. Parsing runs in worker processes started with
    'spawn', so a script that calls this must keep its own work under
    `if __name__ == "__main__":`, or every worker will re-run that script."""
    own_executor = executor is None
    pool = {"executor": executor or make_executor(), "restarts": 0}
    loop = asyncio.get_running_loop()
    semaphore = asyncio.Semaphore(CONCURRENCY)
    host_failures = collections.Counter()
    seen_bodies = set()
    quarantine = asyncio.Lock()

    async def worker(session, url):
        host = url_host(url)
        async with semaphore:
            if host_failures[host] >= HOST_FAILURE_LIMIT:
                return
            try:
                fetched = await fetch_page(session, url, scope, proxy)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                host_failures[host] += 1
                return
            host_failures[host] = 0
            if not fetched or not fetched[0]:
                return
            body, charset = fetched
            digest = hashlib.sha1(body).digest()
            if digest in seen_bodies:
                return  # Same page under another URL, e.g. a shared 404 template
            seen_bodies.add(digest)
            result.update(await parse(body, charset, url))

    def replace_pool(broken):
        if pool["executor"] is not broken:
            return  # another worker already replaced it
        pool["restarts"] += 1
        if not own_executor or pool["restarts"] > MAX_POOL_RESTARTS:
            raise RuntimeError("page parser processes keep dying, giving up")
        broken.shutdown(wait=False, cancel_futures=True)
        pool["executor"] = make_executor()

    async def parse(body, charset, url):
        executor = pool["executor"]
        try:
            return await loop.run_in_executor(executor, parse_job, extractor, body, charset, url)
        except BrokenProcessPool:
            # A parser process died (e.g. killed for memory) and took every page in flight with it.
            # Retry those pages one at a time, so only the page that kills the parser is lost.
            replace_pool(executor)
        async with quarantine:
            executor = pool["executor"]
            try:
                return await loop.run_in_executor(executor, parse_job, extractor, body, charset, url)
            except BrokenProcessPool:
                replace_pool(executor)
                return set()

    try:
        async with make_session(**session_options) as session:
            async with asyncio.TaskGroup() as group:
                for url in urls:
                    group.create_task(worker(session, url))
    finally:
        if own_executor:
            # Wait for clean worker exit normally; on Ctrl-C or errors just drop pending work
            pool["executor"].shutdown(wait=sys.exc_info()[0] is None, cancel_futures=True)


def write_lines(lines):
    "Prints the wordlist; a reader that stops early (head, less) is not an error"
    try:
        for line in lines:
            sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        sys.exit(0)


def collect(args, deny_extensions, allow_extensions, denylist):
    """Runs gau and the chosen mode for the target.
    Returns (result, seeds, interrupted): the wordlist the mode prints, and a Counter of
    seed words for --expand (how many URLs or pages each word appears in)."""
    page_mode = not (args.dir or args.files or args.params)
    # --fp collapses URLs that differ only in parameters, which is exactly what -p needs to see
    gau_args = [] if args.params else ["--fp"]
    accept = None
    if page_mode:
        gau_args += ["--blacklist", ",".join(sorted(deny_extensions))]
        accept = lambda url: url_extension(url) not in deny_extensions  # noqa: E731
    elif args.params and not args.links:
        accept = lambda url: bool(query_param_names(url))  # noqa: E731  only URLs with parameters count
    urls = set(
        get_gau_urls(
            args.domain,
            args.amount,
            gau_args,
            accept,
            max_lines=args.gau_lines or args.amount * GAU_OVERSAMPLE,
            timeout=args.gau_timeout,
        )
    )
    if not urls:
        kind = "URLs with parameters" if args.params and not args.links else "URLs"
        print(f"gau returned no {kind} for {args.domain}", file=sys.stderr)
        sys.exit(EXIT_NO_URLS)

    http = dict(
        scope=args.domain,
        proxy=args.proxy,
        user_agent=args.user_agent,
        headers=args.header,
        verify_tls=args.verify_tls,
    )
    collected = collections.Counter()  # word -> number of pages it was found on
    interrupted = False
    try:
        if page_mode:
            extractor = page_comments if args.comments else page_words
            asyncio.run(scrape(filter_scrape_urls(urls, deny_extensions), extractor, collected, **http))
        elif args.links and args.params:
            asyncio.run(scrape(filter_scrape_urls(urls, deny_extensions), page_params, collected, **http))
        elif args.links:
            links = set()
            try:
                asyncio.run(scrape(filter_scrape_urls(urls, deny_extensions), page_links, links, **http))
            finally:
                urls |= {link for link in links if in_scope(url_host(link), args.domain)}
    except KeyboardInterrupt:
        interrupted = True

    seeds = collections.Counter()
    if args.comments:
        result = dedupe_templates(collected)
    elif page_mode:
        result = {word for word in collected if is_clean(word, denylist)}
        # Page words seed only with words unique to the target: common English makes poor seeds
        seeds.update({word: collected[word] for word in result})
    elif args.params:
        seeds = extract_params(urls) + collected  # URLs + pages (with --links)
        result = set(seeds)
    elif args.dir:
        found = {d for d in extract_directories(urls, args.max_fanout) if is_clean(d, set())}
        result = {d for d in found if d.lower() not in denylist}
        for url in urls:
            seeds.update({segment for segment in url_segments(url) if segment in found})
    else:
        found = {f for f in extract_files(urls, allow_extensions) if is_clean(f, set(), FILE_NOISE)}
        result = {f for f in found if f.lower() not in denylist}
        for url in urls:
            segments = url_segments(url)
            if segments and segments[-1] in found:
                stem = split_filename(segments[-1])[0]
                if stem:
                    seeds[stem] += 1
    return result, seeds, interrupted


def common_path_ranks():
    "raft word -> rank (its file order is by popularity), for compose without the ML pool"
    ranks = {}
    for rank, word in enumerate(read_lines(COMMON_PATHS_DENYLIST)):
        ranks.setdefault(word.lower(), rank)
    return ranks


def run_expansion(args, result, target_seeds):
    """--expand: prints only new words related to the seeds, best first."""
    import expand  # stdlib only

    semantic = None
    if "neighbours" in args.expand:
        import semantic  # noqa: F811  (needs the optional ML packages, checked in main)

    file_words, file_clusters = (collections.Counter(), [])
    if args.seeds:
        try:
            file_words, file_clusters = expand.read_seeds_file(args.seeds)
        except OSError as error:
            sys.exit(f"Could not read --seeds: {error}")
    seeds = target_seeds + file_words
    top_seeds = collections.Counter(dict(seeds.most_common(args.max_seeds)))
    if not top_seeds:
        print("No seed words to expand", file=sys.stderr)
        return
    exclude = {expand.humanize(w) for w in seeds} | {expand.humanize(w) for w in result}

    noise = PARAM_NOISE if args.params else WORD_NOISE

    def clean(rows):
        return [r for r in rows if r["word"].isascii() and is_clean(r["word"], set(), noise)
                and not (args.params and TRACKING_PARAMS.match(r["word"]))]

    streams, weights = [], []
    pool = encoder = None
    if semantic:
        encoder = semantic.Encoder()
        pool = semantic.load_pool(args.pool, encoder, args.cache_dir)
    if "compose" in args.expand:
        if pool:
            ranks = semantic.prior_ranks(pool)
        elif args.params:
            ranks = expand.param_ranks(args.cache_dir)
        else:
            ranks = common_path_ranks()
        options = dict(verbs=[], extra_tails=expand.load_param_tails(), default_style="_") if args.params else {}
        rows = [
            {"word": word, "score": round(score, 4), "source": f"compose:{reason}"}
            for word, score, reason in expand.compose(top_seeds, ranks, limit=args.limit * 4, **options)
        ]
        streams.append(clean(rows))
        weights.append(2)
    if semantic:
        lam = semantic.POOL_LAMBDA.get(args.pool, semantic.LAMBDA)
        explicit = semantic.neighbours([], encoder, pool, coverage=args.coverage, per_cluster=args.per_cluster,
                                       limit=args.limit * 4, clusters=file_clusters, lam=lam) if file_clusters else []
        clustered = {w for c in file_clusters for w in c}
        auto_seeds = [w for w, _ in top_seeds.most_common() if w not in clustered]
        auto = semantic.neighbours(auto_seeds, encoder, pool, coverage=args.coverage, per_cluster=args.per_cluster,
                                   limit=args.limit * 4, lam=lam) if len(auto_seeds) > 1 else []
        streams.append(clean(explicit + auto))
        weights.append(1)

    rows = expand.merge([[(r["word"], r) for r in stream] for stream in streams], args.limit, exclude, weights)
    if args.explain:
        lines = ["word\tscore\tsource\tsem\tprior_rank\tcluster_id\tcluster_label\tnearest_seed\tseed_cos"]
        for _, row in rows:
            lines.append("\t".join(str(row.get(k, "")) for k in
                                   ("word", "score", "source", "sem", "prior_rank", "cluster_id",
                                    "cluster_label", "nearest_seed", "seed_cos")))
        write_lines(lines)
    else:
        write_lines([word for word, _ in rows])


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, signal.default_int_handler)  # SIGTERM behaves like Ctrl-C
    args = parse_args(argv)

    if args.expand and "neighbours" in args.expand:
        try:
            import semantic

            semantic.import_check(args.pool)
        except ImportError as error:  # semantic.MissingDependency or numpy itself
            print(error if "pip3" in str(error) else
                  f"--expand neighbours needs optional packages ({error}): pip3 install -r requirements-semantic.txt",
                  file=sys.stderr)
            sys.exit(EXIT_USAGE)

    # Read every data file before the slow part, so a missing file fails in a second
    try:
        deny_extensions = load_extensions(DENY_EXTENSIONS_FILE)
        allow_extensions = load_extensions(ALLOW_EXTENSIONS_FILE) if args.files else set()
        if args.dir or args.files:
            # Directory and file names only need to be new compared to common path lists
            denylist = load_denylist([COMMON_PATHS_DENYLIST])
        elif args.comments or args.params:
            denylist = set()
        else:
            denylist = load_denylist()
    except OSError as error:
        sys.exit(f"Could not read a data file: {error}")

    result, seeds, interrupted = set(), collections.Counter(), False
    if args.domain:
        result, seeds, interrupted = collect(args, deny_extensions, allow_extensions, denylist)

    if args.expand:
        if interrupted:
            print("Interrupted: expanding the words collected so far", file=sys.stderr)
        run_expansion(args, result, seeds)
    else:
        if interrupted:
            print(f"Interrupted: printing the {len(result)} results collected so far", file=sys.stderr)
        write_lines(sorted(result))
    if interrupted:
        sys.exit(EXIT_INTERRUPTED)


if __name__ == "__main__":
    main()

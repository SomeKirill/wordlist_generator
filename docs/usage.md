# Usage

```
./wordlist_generator.py -d DOMAIN [mode] [options]
```

## Modes

Pick one; without a mode the tool prints words from the pages.

| Flag | Prints | Example output |
|------|--------|----------------|
| *(none)* | words found on the pages, minus common English and noise | `Quixotic`, `internalUserId` |
| `-dir`, `--dir` | directories from the URLs, including dot-directories | `.git`, `zzpanel` |
| `-f`, `--files` | file names whose extension is in `parsing_allow_extensions.txt`, including dotfiles | `.htaccess`, `backup.bak` |
| `-p`, `--params` | parameter names (`?user_id=1` gives `user_id`); tracking parameters such as `utm_*`, `gclid`, `hsa_*` are skipped | `user_id`, `filter[name]` |
| `-c`, `--comments` | HTML comments, one per line, without framework markers like `<!--$-->` | `TODO remove /internal/debug` |

Directories and file names are only checked against raft, so real paths that happen to be English words are kept. Page words are checked against every list in `denylists/`.

The old single-dash long forms (`-domain`, `-amount`, `-files`, `-comments`, `-directories`) still work.

## Options

| Flag | Default | Description |
|------|---------|-------------|
| `-d`, `--domain` | | target domain, e.g. `example.com` |
| `-a`, `--amount` | 2000 | URLs to take from gau |
| `--links` | off | with `-dir`, `-f` or `-p`: also download the pages and use their same-site links; for `-p` also the names of form fields |
| `--max-fanout N` | 30 | with `-dir`: drop leaf segments whose parent has more than N children (usernames, slugs, IDs); `0` keeps everything |
| `--gau-lines N` | 5 × `--amount` | usable gau URLs to read before sampling `--amount` of them |
| `--gau-timeout S` | 600 | seconds to wait for gau before using what it printed so far |
| `-H`, `--header` | | extra request header, `Name: value`, repeatable |
| `--user-agent` | desktop Chrome | User-Agent for page requests |
| `--proxy URL` | | HTTP proxy for page requests; `HTTP_PROXY` / `HTTPS_PROXY` work too |
| `--verify-tls` | off | verify TLS certificates; off so staging hosts with broken certs still count |

Expansion options (`-x`, `--coverage`, `--pool`, `--seeds`, ...) are described in [expansion.md](expansion.md).

## How URLs are chosen

gau prints URLs sorted, so its first lines are often one long prefix (`/0-day-user/...`). The tool reads `--gau-lines` usable URLs and samples `--amount` of them across the whole output in a stable pseudo-random order. It first takes at most 1/20 of the sample from each first path segment, then fills the rest. Lines that are not URLs, URLs truncated with `…` and URLs that cannot be parsed are skipped.

gau is run with `--fp` (except for `-p`, which needs the parameter variants) and, in the page modes, with `--blacklist` set from `scraping_deny_extensions.txt`.

## How pages are fetched

- 50 requests at a time, 10 per host, connect timeout 10 s, read timeout 15 s.
- At most 5 MB per page after decompression, so a gzip bomb stops there.
- Redirects that leave the target domain are dropped.
- Non-text responses (images, archives, JavaScript, binaries) and byte-identical duplicates are skipped.
- A host that fails 5 times in a row is skipped.
- `<script>` and `<style>` contents are ignored; the charset comes from the header, then `<meta charset>`, then UTF-8.
- Pages are parsed in parallel worker processes. If one dies, the pool is restarted and only that page is lost.

## Output and exit codes

Only the wordlist goes to stdout, sorted and UTF-8. Logs and errors go to stderr. Piping into `head` is fine.

| Code | Meaning |
|------|---------|
| 0 | done |
| 1 | error, e.g. gau failed or a data file is missing |
| 2 | bad arguments, or `-x neighbours` without its optional packages |
| 3 | gau returned no URLs (often rate limiting by its providers) |
| 130 | interrupted by Ctrl-C or SIGTERM; what was collected so far is printed |

gau is never left running in the background, even on Ctrl-C.

## Data files

| File | Purpose |
|------|---------|
| `denylists/*.txt` | common words removed from the output |
| `parsing_allow_extensions.txt` | extensions `-f` prints |
| `scraping_deny_extensions.txt` | extensions that are never downloaded |
| `data/verbs.txt` | verbs `-x compose` combines with the target's nouns |
| `data/param_tails.txt` | common endings `-p -x` combines with the target's names (`id`, `url`, `token`) |

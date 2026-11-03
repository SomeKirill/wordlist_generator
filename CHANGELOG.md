# Changelog

## 2.0.0

A rewrite. The command line stays compatible: the old flags (`-d`, `-a`, `-dir`, `-files`, `-c`) work as before.

### New

- `-p` / `--params`: parameter names for hidden-parameter tools like x8.
- `-x` / `--expand`: suggests new words that fit the target (`compose` and semantic `neighbours`), with `--coverage` for the cluster width, `--seeds` for your own clusters and `--explain`.
- `--links`: use the same-site links (and, for `-p`, form fields) found on the pages.
- `--max-fanout`: drops usernames, slugs and IDs from `-dir`.
- `-H`, `--user-agent`, `--proxy`, `--verify-tls`, `--gau-lines`, `--gau-timeout`.
- Tests (pytest), docs in `docs/`.

### Fixed

- Only the first URL was ever downloaded.
- `scraping_deny_extensions.txt` had no effect.
- Noise regexes only matched at the start of a word.
- One failed request, one malformed URL or one bad page crashed the whole run.
- Data files were looked up in the current directory, and errors were printed into the wordlist.
- Words next to punctuation were dropped; JSON keys gave nothing.
- `-c` with `-dir` silently printed nothing; the modes are now mutually exclusive.
- A missing or failing gau gave no error.
- Dotfiles (`.htaccess`) and dot-directories (`.git`) were dropped.
- The domain was passed to a shell.

### Changed

- Needs Python 3.11+. Dependencies updated (aiohttp 3.14, beautifulsoup4 4.15, lxml 6.1).
- Pages are fetched with limits (50 at a time, 10 per host, timeouts, 5 MB), off-target redirects and non-text responses are skipped, and parsing runs in parallel processes.
- gau URLs are sampled across its whole output instead of taking the first lines.
- Directory and file names are only filtered against raft, so real paths that are English words are kept.
- JavaScript files are no longer parsed as page text.
- Output is sorted; Ctrl-C prints partial results; exit codes are documented.
- TLS certificates are not verified unless `--verify-tls` is given.

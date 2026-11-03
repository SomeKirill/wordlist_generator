# wordlist_generator

Builds a wordlist that is unique to your target, with the ideas from tomnomnom's talk ["Who, What, Where, When"](https://www.youtube.com/watch?v=W4_QCSIujQ4).

It takes the target's known URLs from [gau](https://github.com/lc/gau) and extracts:

- **words** from the pages (default),
- **directories** (`-dir`) and **file names** (`-f`) from the URLs,
- **parameter names** (`-p`) for hidden-parameter tools like [x8](https://github.com/Sh1Yo/x8),
- **HTML comments** (`-c`).

Common words are removed (SecLists raft, the 10,000 most common English words and more, see [`denylists/`](denylists)), and so is noise: hashes, IDs, share keys, tracking parameters. What is left is what makes this target different.

With `-x` it goes one step further and suggests **new** words that fit the target: recombinations of its own name parts and words that sit inside the semantic clusters of what it found.

## Install

Needs Python 3.11+ and gau.

```
$ go install github.com/lc/gau/v2/cmd/gau@latest
$ git clone https://github.com/SomeKirill/wordlist_generator
$ cd wordlist_generator
$ pip3 install -r requirements.txt
$ pip3 install -r requirements-semantic.txt   # optional, only for -x neighbours
```

## Quick start

```
$ ./wordlist_generator.py -d example.com > words.txt          # words from the pages
$ ./wordlist_generator.py -d example.com -dir > dirs.txt       # directories
$ ./wordlist_generator.py -d example.com -f > files.txt        # file names, dotfiles included
$ ./wordlist_generator.py -d example.com -p --links > params.txt
$ ./wordlist_generator.py -d example.com -dir -x --limit 1000 > new-dirs.txt
$ ./wordlist_generator.py -d example.com -p --links -x > new-params.txt
```

Only the wordlist goes to stdout, so redirecting is safe. `./wordlist_generator.py -h` lists every option.

## Documentation

- [Usage](docs/usage.md): every flag, defaults, how pages are fetched, exit codes.
- [Expansion](docs/expansion.md): how `-x` and `-p -x` work, the cluster width (`--coverage`), measured results and limits.
- [Guide](docs/guide.md): recipes with ffuf, feroxbuster and x8.
- [Contributing](CONTRIBUTING.md): development setup, tests, code layout.
- [Changelog](CHANGELOG.md).

## Credits

- Noise filters are based on BonJarber's [clean_wordlist](https://github.com/BonJarber/SecUtils/tree/master/clean_wordlist).
- Denylists: [raft-large-directories-lowercase](https://github.com/danielmiessler/SecLists/blob/master/Discovery/Web-Content/raft-large-directories-lowercase.txt), [google-10000-english](https://github.com/first20hours/google-10000-english), [dutch](https://github.com/oprogramador/most-common-words-by-language/blob/master/src/resources/dutch.txt), [RFC 1866](https://tools.ietf.org/html/rfc1866).
- `-x` downloads on first use (nothing third-party is bundled): the [snowflake-arctic-embed-xs](https://huggingface.co/Snowflake/snowflake-arctic-embed-xs) model (Apache-2.0), [Assetnote wordlists](https://wordlists.assetnote.io/) for `--pool web` and `--pool params`, and [wordfreq](https://github.com/rspeer/wordfreq) (data CC BY-SA 4.0) for `--pool web`.

Licensed under the [Apache License 2.0](LICENSE.md).

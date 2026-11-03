import asyncio
import gzip
import os
import signal
import stat
import subprocess
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from aiohttp import web

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import wordlist_generator as wg  # noqa: E402

SCRIPT = ROOT / "wordlist_generator.py"


# ---------- filters ----------

@pytest.mark.parametrize(
    "word",
    [
        "admin123",  # ends with 3 digits
        "foo(bar", "atteasy12)", "expressticketing]", "signin:", "bitcoin<", "$$$IWSX$$$", "**developers",
        "has space", "quote'", "a+b", "matrix;param", "dGVzdA==",  # noisy characters
        "a" * 100,  # too long
        "zQ",  # too short
        "x" + "a" * 32,  # md5-like
        "id2021",  # 4 digits
        "2abcdef",  # number + 5 alnum
        "c9bf9e57-1685-4c89-bafb-ff5af830be8a",  # uuid
        "abc1def2ghi3",  # mixed numbers and letters
        "529f78d", "a2caddd20e", "main.4f3a2b1.js",  # hex ids, bundle hashes
        "AAACyL4VIhMrfMZuNMq-KqJSa", "zt42nlw2lhh8NLbYGzUtI5FTcbxY7Mpw",  # random keys
        "___", "1_2",  # no letters
        "3DljvIuDG9", "NCGHIzU95LX", "TW0hank0", "agent-runtime-CyWBaOV2.js", "route-VkRKdEb3.js", "Authorize-CAkixKSU.js", "theme.vto.BgO4xakU.js",
        "AuthorizeOneClick-BIiZlGcJ.js",  # hashes
        "u003cbr", "u00c9l",  # JSON escape leftovers
        "index-ogVLWx9T.js", "chunk.init_D4ufR3pg.esm.js", "_plugin-vue_export-helper-gRI1SsS3.js",  # bundle hashes
        "u1puu0\u2026", "claim-\u241d", "new\u2019", "\u223cmgcr",  # truncation marks, odd symbols
    ],
)
def test_noise_is_filtered(word):
    assert not wg.is_clean(word, set())


@pytest.mark.parametrize(
    "word",
    ["deadbeef", "api", "getUserById", "v2raytun", "backup.bak", ".git", ".well-known", "@vite",
     "PythonPydanticV1ClientCodegenTest", "x86_64", "~admin", "über-uns", "ssoInactivityEmail1",
     "DuongCoder04", "X509Certificate", "global_deliverytimer.min.js", "iPhone15", "ChaCha20", "Context7",
     "Backup32", "PlanExe2", "MacBook_Pro_13", "BLHeli32", "BLHeliSuite32_BLHeli32_Firmware.zip", "WiFiPlus",
     "terms.VVMTerms.html", "exhibitV", "iOSVideo",
     "BioNTech", "ScyllaDB", "AsyncAPI", "PlantUML", "AndroidX", "HaikuRAG", "ViGEmBus", "ScrollTo.js"],
)
def test_real_words_are_kept(word):
    assert wg.is_clean(word, set())


def test_filenames_may_contain_years():
    assert wg.is_clean("2023-tesla-annual-report.pdf", set(), wg.FILE_NOISE)
    assert wg.is_clean("2026-ICF.pdf", set(), wg.FILE_NOISE)
    assert not wg.is_clean("agent-runtime-CyWBaOV2.js", set(), wg.FILE_NOISE)
    assert not wg.is_clean("2023-tesla-annual-report.pdf", set())


def test_denylist_is_case_insensitive():
    assert not wg.is_clean("Admin", {"admin"})
    assert wg.is_clean("dashboard", {"admin"})


def test_load_denylist_reads_all_files_or_the_given_ones():
    everything = wg.load_denylist()
    common_paths = wg.load_denylist([wg.COMMON_PATHS_DENYLIST])
    assert "about" in everything and "" not in everything
    assert common_paths < everything


# ---------- URL helpers ----------

def test_broken_urls_do_not_crash_extractors():
    urls = {"https://example.com]/x/", "http://[::1/x", "http://[example.com]/a.php", "https://ok.com/real/dir/"}
    assert wg.extract_directories(urls) == {"real", "dir"}
    assert wg.extract_files(urls, {"php"}) == set()
    assert wg.filter_scrape_urls(urls, {"php"}) >= {"https://ok.com/real/dir/"}


def test_filter_scrape_urls_uses_extension_case_insensitively():
    urls = {"https://x.com/a.PNG", "https://x.com/b.png?v=1", "https://x.com/page", "https://x.com/c.php"}
    assert wg.filter_scrape_urls(urls, {"png"}) == {"https://x.com/page", "https://x.com/c.php"}


def test_extract_files_keeps_dotfiles_and_normalizes_extension_case():
    urls = {
        "https://ex.com/.htaccess", "https://ex.com/app/.htpasswd", "https://ex.com/.gitignore",
        "https://ex.com/static/.DS_Store", "https://ex.com/~bob/.bash_history", "https://ex.com/test.PHP",
        "https://ex.com/static/123.php", "https://ex.com/img/logo.png", "https://ex.com/.env.local",
    }
    allow = wg.load_extensions(wg.ALLOW_EXTENSIONS_FILE)
    assert wg.extract_files(urls, allow) == {
        ".htaccess", ".htpasswd", ".gitignore", ".DS_Store", ".bash_history", "test.PHP", ".env.local"
    }


def test_extract_directories_keeps_dot_dirs_and_skips_filenames():
    urls = {"https://hackerone.com/.git/config", "https://ex.com/.well-known/security.txt",
            "https://ex.com/api/v1.2/x", "https://ex.com/static/123/", "https://ex.com/a%20b/c"}
    assert wg.extract_directories(urls) == {".git", "config", ".well-known", "api", "x", "static", "a b", "c"}


def test_extract_directories_drops_slugs_under_high_fanout_parents():
    users = {f"https://ex.com/user{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(40)}
    urls = users | {"https://ex.com/docs/intro", "https://ex.com/blog/post"}
    kept = wg.extract_directories(urls, max_fanout=30)
    assert {"docs", "blog", "intro", "post"} <= kept
    assert not any(d.startswith("user") for d in kept)
    assert len(wg.extract_directories(urls, max_fanout=0)) == 44


# ---------- page parsing ----------

def test_page_words_splits_on_punctuation_and_skips_script_style():
    page = (
        "<html><head><style>.cls{}</style><script>var secretVar=1</script></head><body>"
        "<p>Welcome, Dashboard! Sign-up for \"Premium\" today? user's path /api/v2/internal_users</p>"
        "<!-- internal note --><noscript>enableJs</noscript></body></html>"
    )
    words = wg.page_words(page)
    assert {"Welcome", "Dashboard", "Sign", "up", "Premium", "today", "user", "api", "v2",
            "internal_users", "internal", "note"} <= words
    assert not {"secretVar", "cls", "enableJs"} & words


def test_page_words_reads_json_keys():
    words = wg.page_words('{"internalUserId": 5, "adminPanelUrl": "/x", "featureFlags": ["betaReports"], '
                          '"t": "\\u003cbr\\u003eHola\\u00c9l"}')
    assert not {"u003cbr", "u003eHola", "u00c9l"} & words and {"br", "Hola", "l"} & words
    assert {"internalUserId", "adminPanelUrl", "featureFlags", "betaReports"} <= words
    assert "5" not in words


def test_markup_that_crashes_lxml_still_yields_words():
    assert {"hello", "world"} <= wg.page_words("<div {foo=1>hello world</div>")


def test_page_comments_one_line_without_framework_markers():
    page = ("<div><!--$--><p>x</p><!--/$--><!--$?--><!--t.1.102.10.0--><!-- line one\n  line two -->"
            "<!--[if lte IE 8]><p>old</p><![endif]--><!--   --><!-- TODO remove /internal/debug --></div>")
    assert wg.page_comments(page) == {"line one line two", "TODO remove /internal/debug"}


def test_dedupe_templates_keeps_one_line_per_digit_template():
    lines = {"Rendered timeline since 2026-11-01 14:15:20", "Rendered timeline since 2025-12-29 12:40:44", "real"}
    assert wg.dedupe_templates(lines) == {"Rendered timeline since 2025-12-29 12:40:44", "real"}


def test_page_links_resolves_relative_links():
    page = '<a href="/a/b">x</a><img src="img/c.png"><form action="https://x.com/f"></form><a href="mailto:a@b">m</a>'
    assert wg.page_links(page, "https://x.com/base/") == {
        "https://x.com/a/b", "https://x.com/base/img/c.png", "https://x.com/f"
    }


@pytest.mark.parametrize(
    "body, charset, expected",
    [
        ("<p>Пароль</p>".encode("cp1251"), "windows-1251", "Пароль"),
        ('<meta charset="windows-1251"><!-- Пароль -->'.encode("cp1251"), None, "Пароль"),
        (b"<p>plain</p>", None, "plain"),
        (b"<p>bad charset</p>", "nope", "bad charset"),
        (b"<p>idna</p>", "idna", "idna"),
        (b"\xff\xfe broken", "utf-8", "broken"),
    ],
)
def test_decode_page(body, charset, expected):
    assert expected in wg.decode_page(body, charset)


@pytest.mark.parametrize(
    "content_type, chunk, expected",
    [
        ("text/html; charset=utf-8", b"<html>", True),
        ("application/json", b"{}", True),
        ("", b"<html>", True),
        ("application/javascript", b"var a", False),
        ("application/zip", b"PK", False),
        ("image/png", b"\x89PNG", False),
        ("", b"MZ\x90\x00\x03", False),
    ],
)
def test_is_text_response(content_type, chunk, expected):
    assert wg.is_text_response(content_type, chunk) is expected


def test_spread_sample_is_stable_and_not_dominated_by_one_prefix():
    noise = [f"https://x.com/_next/image?url={i}" for i in range(1000)]
    others = [f"https://x.com/page{i}/x" for i in range(50)]
    urls = sorted(noise + others)
    sample = wg.spread_sample(urls, 100)
    assert len(sample) == len(set(sample)) == 100
    assert set(others) <= set(sample)
    assert wg.spread_sample(urls, 100) == sample
    assert wg.spread_sample(urls[:5], 10) == urls[:5]


# ---------- CLI ----------

def test_modes_are_mutually_exclusive():
    with pytest.raises(SystemExit):
        wg.parse_args(["-d", "x.com", "-c", "-dir"])


def test_legacy_flags_still_work_and_defaults():
    args = wg.parse_args(["-domain", "X.com.", "-amount", "5", "-files"])
    assert (args.domain, args.amount, args.files) == ("x.com", 5, True)
    defaults = wg.parse_args(["-d", "x.com"])
    assert defaults.amount == wg.DEFAULT_AMOUNT and not (defaults.dir or defaults.files or defaults.comments)
    assert wg.parse_args(["-d", "x.com", "-a"]).amount == wg.DEFAULT_AMOUNT


@pytest.mark.parametrize(
    "argv",
    [["-d", "x.com", "-a", "0"], ["-d", "x.com", "-a", "abc"], ["--domain=--o=/tmp/pwn"], ["-d", ""],
     ["-d", "https://x.com/"], ["-d", "x.com", "--links"], ["-d", "x.com", "-H", "nocolon"]],
)
def test_bad_arguments_are_rejected(argv):
    with pytest.raises(SystemExit):
        wg.parse_args(argv)


def test_headers_are_parsed():
    args = wg.parse_args(["-d", "x.com", "-H", "Cookie: a=b; c=d", "-H", "X-Bug: 1"])
    assert args.header == [("Cookie", "a=b; c=d"), ("X-Bug", "1")]


# ---------- gau ----------

def fake_gau(tmp_path, monkeypatch, script):
    gau = tmp_path / "gau"
    gau.write_text("#!/bin/sh\n" + script)
    gau.chmod(gau.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return gau


def test_gau_missing_is_an_error(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(SystemExit) as error:
        wg.get_gau_urls("x.com", 10)
    assert "gau was not found" in str(error.value.code)


def test_gau_not_executable_is_an_error(tmp_path, monkeypatch):
    gau = fake_gau(tmp_path, monkeypatch, "echo x\n")
    gau.chmod(0o644)
    monkeypatch.setenv("PATH", str(tmp_path))  # otherwise the real gau further down PATH would run
    with pytest.raises(SystemExit) as error:
        wg.get_gau_urls("x.com", 10)
    assert "Could not run gau" in str(error.value.code)


def test_gau_failure_is_an_error(tmp_path, monkeypatch):
    fake_gau(tmp_path, monkeypatch, "exit 3\n")
    with pytest.raises(SystemExit) as error:
        wg.get_gau_urls("x.com", 10)
    assert "code 3" in str(error.value.code)


def test_gau_output_is_limited_and_gau_is_stopped(tmp_path, monkeypatch):
    fake_gau(tmp_path, monkeypatch, 'i=0; while true; do i=$((i+1)); echo "https://x.com/$i"; done\n')
    assert len(wg.get_gau_urls("x.com", 3)) == 3


def test_gau_non_url_lines_and_rejected_urls_do_not_count(tmp_path, monkeypatch):
    fake_gau(tmp_path, monkeypatch, 'echo "{\\"url\\":\\"https://x.com/j\\"}"; echo "time=x level=warning";'
                                    ' echo https://x.com/a.png; echo https://x.com/a; echo https://x.com/a;'
                                    ' echo "https://x.com]/bad"; echo "https://x.com/trunc\u2026"; echo https://x.com/b\n')
    urls = wg.get_gau_urls("x.com", 10, accept=lambda u: not u.endswith(".png"))
    assert sorted(urls) == ["https://x.com/a", "https://x.com/b"]


def test_gau_gets_the_domain_last_and_no_stdin(tmp_path, monkeypatch):
    fake_gau(tmp_path, monkeypatch, 'read line && echo "https://x.com/stdin"; echo "https://x.com/$#/$1/$4"\n')
    assert wg.get_gau_urls("x.com", 10, ["--fp", "--blacklist", "png"]) == ["https://x.com/4/--fp/x.com"]


def test_gau_timeout_keeps_collected_urls(tmp_path, monkeypatch, capsys):
    fake_gau(tmp_path, monkeypatch, "echo https://x.com/a; echo https://x.com/b; exec sleep 100\n")
    started = time.monotonic()
    urls = wg.get_gau_urls("x.com", 10, timeout=1)
    assert sorted(urls) == ["https://x.com/a", "https://x.com/b"]
    assert time.monotonic() - started < 10
    assert "timed out" in capsys.readouterr().err


def test_interrupting_the_tool_does_not_orphan_gau(tmp_path):
    marker = tmp_path / "gau.pid"
    gau = tmp_path / "gau"
    gau.write_text(f"#!/bin/sh\necho $$ > {marker}\necho https://x.com/a\nexec sleep 100\n")
    gau.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    proc = subprocess.Popen([sys.executable, str(SCRIPT), "-d", "x.com", "-dir"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for _ in range(100):
        if marker.exists() and marker.read_text().strip():
            break
        time.sleep(0.1)
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=20)
    gau_pid = int(marker.read_text())
    time.sleep(0.5)
    with pytest.raises(ProcessLookupError):
        os.kill(gau_pid, 0)


# ---------- fetching ----------

def respond(**kwargs):
    async def handler(request):
        return web.Response(**kwargs)
    return handler


async def serve(routes):
    app = web.Application()
    for path, handler in routes.items():
        app.router.add_get(path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


def run_scrape(routes, paths, extractor, **kwargs):
    async def scenario():
        runner, port = await serve(routes)
        base = f"http://127.0.0.1:{port}"
        result = set()
        try:
            urls = [p if p.startswith("http") or " " in p else base + p for p in paths]
            with ThreadPoolExecutor(2) as executor:
                await wg.scrape(urls, extractor, result, executor=executor, **kwargs)
            return result
        finally:
            await runner.cleanup()
    return asyncio.run(scenario())


def test_scrape_survives_errors_limits_size_and_extractor_failures(monkeypatch):
    monkeypatch.setattr(wg, "MAX_PAGE_BYTES", 1000)

    def extractor(page, url):
        if "boom" in page:
            raise RuntimeError("parser bug")
        return {f"len{len(page)}"} if page.startswith("aaa") else {page}

    routes = {
        "/ok": respond(text="<p>ok</p>"),
        "/big": respond(text="a" * 100_000),
        "/boom": respond(text="boom"),
        "/zip": respond(body=b"PK\x03\x04<!-- x -->", content_type="application/zip"),
        "/js": respond(text="var x", content_type="application/javascript"),
        "/badcharset": respond(body=b"<p>hi</p>", headers={"Content-Type": "text/html; charset=nope"}),
        "/dup": respond(text="<p>ok</p>"),
        "/huge-header": respond(text="<p>bigheader</p>", headers={"Content-Security-Policy": "x" * 11000}),
    }
    result = run_scrape(routes, list(routes) + ["http://127.0.0.1:1/refused", "not a url"], extractor)
    assert result == {"<p>ok</p>", "<p>hi</p>", "len1000", "<p>bigheader</p>"}


def test_gzip_bomb_is_capped(monkeypatch):
    monkeypatch.setattr(wg, "MAX_PAGE_BYTES", 10_000)
    bomb = gzip.compress(b"a" * 50_000_000)
    sizes = []

    def extractor(page, url):
        sizes.append(len(page))
        return set()

    routes = {"/bomb": respond(body=bomb, headers={"Content-Encoding": "gzip", "Content-Type": "text/html"}),
              "/deflate": respond(body=zlib.compress(b"<p>deflated</p>"),
                                  headers={"Content-Encoding": "deflate", "Content-Type": "text/html"}),
              "/br": respond(body=b"xx", headers={"Content-Encoding": "br", "Content-Type": "text/html"})}
    result = run_scrape(routes, ["/bomb"], extractor)
    assert result == set() and sizes == [10_000]
    assert run_scrape(routes, ["/deflate", "/br"], lambda page, url: {page}) == {"<p>deflated</p>"}


def test_redirects_off_target_are_ignored():
    async def offsite(request):
        raise web.HTTPFound("http://127.0.0.2:%d/third" % request.url.port)

    routes = {"/redir": offsite, "/third": respond(text="thirdparty"), "/stay": respond(text="mine")}
    result = run_scrape(routes, ["/redir", "/stay"], lambda page, url: {page}, scope="127.0.0.1")
    assert result == {"mine"}


def test_failing_host_is_skipped_after_a_few_errors(monkeypatch):
    calls = []
    real_fetch = wg.fetch_page

    async def counting_fetch(session, url, *args):
        calls.append(url)
        return await real_fetch(session, url, *args)

    monkeypatch.setattr(wg, "fetch_page", counting_fetch)
    monkeypatch.setattr(wg, "CONCURRENCY", 1)
    run_scrape({}, [f"http://127.0.0.1:1/{i}" for i in range(20)], lambda page, url: set())
    assert len(calls) == wg.HOST_FAILURE_LIMIT


def test_user_agent_and_headers_are_sent():
    async def echo(request):
        return web.Response(text=f"{request.headers['User-Agent']}|{request.headers.get('X-Bug')}")

    result = run_scrape({"/ua": echo}, ["/ua"], lambda page, url: {page}, headers=[("X-Bug", "1")])
    assert result == {f"{wg.USER_AGENT}|1"}


def crash_on_marker(page, url):
    if "killme" in page:
        os._exit(1)  # a parser process dying, like an OOM kill
    return set(page.split())


def test_dead_parser_process_does_not_kill_the_run():
    async def scenario():
        routes = {f"/p{i}": respond(text=f"word{chr(97 + i)}", content_type="text/plain") for i in range(5)}
        routes["/kill"] = respond(text="killme", content_type="text/plain")
        runner, port = await serve(routes)
        try:
            result = set()
            await wg.scrape([f"http://127.0.0.1:{port}{p}" for p in routes], crash_on_marker, result)
            return result
        finally:
            await runner.cleanup()

    result = asyncio.run(scenario())
    assert result == {f"word{chr(97 + i)}" for i in range(5)}  # only the page that kills the parser is lost


def test_scrape_with_real_process_pool():
    result = asyncio.run(_scrape_with_pool())
    assert {"hello", "world"} <= result


async def _scrape_with_pool():
    runner, port = await serve({"/p": respond(text="<p>hello world</p>", content_type="text/html")})
    try:
        result = set()
        await wg.scrape([f"http://127.0.0.1:{port}/p"], wg.page_words, result)
        return result
    finally:
        await runner.cleanup()


# ---------- end to end ----------

def run_cli(tmp_path, gau_script, *args, input_pages=None):
    gau = tmp_path / "gau"
    gau.write_text("#!/bin/sh\n" + gau_script)
    gau.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, capture_output=True, text=True,
                          timeout=120, cwd=tmp_path)


def test_cli_dir_and_files_modes(tmp_path):
    urls = ("https://x.com/zzpanel/zzsettings/backupzz.bak https://x.com/.git/config "
            "https://x.com/admin/ https://x.com/.htaccess https://x.com/report-2023.pdf")
    script = f"for u in {urls}; do echo $u; done\n"
    dirs = run_cli(tmp_path, script, "-d", "x.com", "-dir")
    assert dirs.returncode == 0, dirs.stderr
    # 'admin' and 'config' are common paths (raft), so only the new ones are printed, sorted
    assert dirs.stdout.split() == [".git", "zzpanel", "zzsettings"]
    files = run_cli(tmp_path, script, "-d", "x.com", "-files")
    assert files.stdout.split() == [".htaccess", "backupzz.bak", "report-2023.pdf"]


def test_cli_no_urls_exits_with_code_3(tmp_path):
    result = run_cli(tmp_path, "true\n", "-d", "x.com", "-dir")
    assert result.returncode == wg.EXIT_NO_URLS
    assert "no URLs" in result.stderr and result.stdout == ""


def test_cli_broken_pipe_is_quiet(tmp_path):
    script = 'i=0; while [ $i -lt 3000 ]; do i=$((i+1)); echo "https://x.com/zz$i/qq$i/"; done\n'
    gau = tmp_path / "gau"
    gau.write_text("#!/bin/sh\n" + script)
    gau.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    pipeline = subprocess.run(
        f"'{sys.executable}' '{SCRIPT}' -d x.com -dir -a 3000 --max-fanout 0 | head -n 2; echo rc=${{PIPESTATUS[0]}}",
        shell=True, executable="/bin/bash", env=env, capture_output=True, text=True, timeout=120,
    )
    assert "rc=0" in pipeline.stdout
    assert "Traceback" not in pipeline.stderr


def test_cli_words_mode_end_to_end(tmp_path):
    async def scenario():
        runner, port = await serve({
            "/a": respond(text="<p>Quixotic zebrafinch, hello!</p><!-- secret note -->", content_type="text/html"),
            "/b.png": respond(body=b"\x89PNG", content_type="image/png"),
        })
        try:
            script = f"echo http://127.0.0.1:{port}/a; echo http://127.0.0.1:{port}/b.png\n"
            words = await asyncio.to_thread(run_cli, tmp_path, script, "-d", "127.0.0.1")
            comments = await asyncio.to_thread(run_cli, tmp_path, script, "-d", "127.0.0.1", "-c")
            return words, comments
        finally:
            await runner.cleanup()

    words, comments = asyncio.run(scenario())
    assert words.returncode == 0, words.stderr
    assert words.stdout.split() == ["Quixotic", "zebrafinch"]  # 'hello', 'secret', 'note' are common words
    assert comments.stdout.splitlines() == ["secret note"]


def test_cli_interrupt_prints_partial_results(tmp_path):
    async def slow(request):
        await asyncio.sleep(8)
        return web.Response(text="never")

    async def scenario():
        runner, port = await serve({
            "/fast": respond(text="<p>Quixotic zebrafinch</p>", content_type="text/html"),
            "/slow": slow,
        })
        try:
            gau = tmp_path / "gau"
            gau.write_text(f"#!/bin/sh\necho http://127.0.0.1:{port}/fast\necho http://127.0.0.1:{port}/slow\n")
            gau.chmod(0o755)
            env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(SCRIPT), "-d", "127.0.0.1", env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            await asyncio.sleep(4)
            proc.send_signal(signal.SIGINT)
            out, err = await asyncio.wait_for(proc.communicate(), 20)
            return proc.returncode, out.decode(), err.decode()
        finally:
            await runner.cleanup()

    code, out, err = asyncio.run(scenario())
    assert code == wg.EXIT_INTERRUPTED
    assert out.split() == ["Quixotic", "zebrafinch"]
    assert "Interrupted" in err


def test_cli_missing_data_file_fails_before_gau(tmp_path):
    copy = tmp_path / "app"
    copy.mkdir()
    (copy / "wordlist_generator.py").write_text(SCRIPT.read_text())
    marker = tmp_path / "gau-ran"
    gau = tmp_path / "gau"
    gau.write_text(f"#!/bin/sh\ntouch {marker}\necho https://x.com/a\n")
    gau.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run([sys.executable, str(copy / "wordlist_generator.py"), "-d", "x.com", "-dir"],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert "Could not read a data file" in result.stderr
    assert not marker.exists()

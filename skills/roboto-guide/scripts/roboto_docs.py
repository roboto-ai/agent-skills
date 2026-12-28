#!/usr/bin/env python3
"""Resolve names to pages on the Roboto docs and print pages as Markdown.

The docs live at https://www.roboto.ai/docs, a Blume site. This script reads
four things it publishes:

* ``llms-full.txt``, every page's Markdown in one file (about 5 MB), each page
  opening with a ``# <title>`` line and a ``Source: <url>`` line. Python SDK
  module pages are titled with their import path (``roboto.domain.datasets``).
  Every subcommand except ``versions`` and ``env`` reads it: ``search`` indexes
  its titles and headings, and ``fetch`` and ``restapi`` print pages from it.
* ``reference/python-sdk/objects.json``, the SDK symbol index (about 3 MB):
  every documented module, class, function, method, property, and attribute,
  by the name you import it by, with the URL and anchor that documents it.
  ``search`` lists SDK symbols from it, and ``fetch`` resolves dotted names
  (``roboto.Dataset.from_id``) through it.
* ``reference/rest-api/openapi.json``, the REST API's schemas (about 7 MB).
  ``restapi --path`` prints an endpoint's field types and enum values from it.
* ``<page url>.md``, the same Markdown for one page, fetched only for a page
  that is not in the cached ``llms-full.txt`` (one published since it was
  downloaded, say).

Subcommands:

  search <term> [<term> ...]   List pages, sections, SDK symbols, and CLI
                               commands whose name or title contains every
                               term (case-insensitive), with the URL of each.
  fetch <target>               Print one page, or one symbol's, command's, or
                               section's part of a page, as Markdown.
                               ``target`` is a page path (``learn/sdk``), a URL
                               under www.roboto.ai/docs (old docs.roboto.ai
                               URLs are accepted too), ``page#anchor``, a
                               Python name (``roboto.Dataset.from_id``), or a
                               CLI command (``"roboto datasets create"``).
  versions                     Print the SDK release the skill's reference
                               files were last checked against (from the
                               ``metadata`` block of SKILL.md), the latest
                               release on PyPI and GitHub, and the installed
                               CLI version, then say whether the references
                               are behind.
  env                          Print what this machine offers: platform and
                               shell, the Python running the script and
                               whether the SDK can use it, uv and the roboto
                               CLI with versions, whether credentials are
                               present (never their values), and the path
                               the no-uv fallback environment would use.
  restapi [<term> ...]         List REST API endpoints whose method, path, tag,
                               or summary contains every term. With --path
                               (and optionally --method), print each matching
                               operation's reference page: access control,
                               parameters, request body, and responses.

``llms-full.txt`` and ``objects.json`` are cached under
``$XDG_CACHE_HOME/roboto-docs`` (override with ROBOTO_DOCS_CACHE_DIR) for 24
hours; ``--refresh`` downloads them again.

Standard library only. Runs on Python 3.9 or newer.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "https://www.roboto.ai/docs/"
# Links inside the docs' Markdown are site-relative and start with this.
SITE_PREFIX = "/docs/"
# The retired Sphinx site. Its URLs now 301 to BASE_URL, and fetch still
# accepts them so links in old notes keep working.
LEGACY_BASE_URL = "https://docs.roboto.ai/"
LLMS_FULL_URL = BASE_URL + "llms-full.txt"
SYMBOLS_URL = BASE_URL + "reference/python-sdk/objects.json"
RESTAPI_PAGE = "reference/rest-api"
OPENAPI_URL = BASE_URL + "reference/rest-api/openapi.json"
USER_AGENT = "roboto-guide-skill (+https://github.com/roboto-ai/agent-skills)"
INVENTORY_MAX_AGE_SECONDS = 24 * 60 * 60
PYPI_JSON_URL = "https://pypi.org/pypi/roboto/json"
GITHUB_LATEST_RELEASE_URL = "https://api.github.com/repos/roboto-ai/roboto-python-sdk/releases/latest"
# SKILL.md sits one directory above scripts/. Its frontmatter ``metadata``
# block is the one place that records which SDK release and date the files
# under references/ were last checked against.
SKILL_FILE = pathlib.Path(__file__).resolve().parent.parent / "SKILL.md"

SDK_SECTION = "reference/python-sdk/"
CLI_SECTION = "reference/cli"
REST_SECTION = "reference/rest-api"

# The kinds of index row ``search --role`` can keep. Each comment says which
# rows of the index have that kind.
ROLES = {
    "doc": "one row per page; name is the page path, title the page title",
    "label": "h2 and h3 sections of guide pages, named <page>#<anchor>",
    "cli": "each roboto command group page and each subcommand, named like 'roboto datasets create'",
    "module": "Python SDK modules, named by import path",
    "class": "classes",
    "exception": "exception classes",
    "function": "module-level functions",
    "method": "methods, classmethods, and staticmethods",
    "property": "properties",
    "attribute": "class attributes and module constants",
    "type_alias": "type aliases",
}
# Wider roles that also keep related kinds, so ``--role function`` finds
# methods and ``--role attribute`` finds properties.
ROLE_GROUPS = {
    "class": {"class", "exception"},
    "function": {"function", "method"},
    "attribute": {"attribute", "property", "type_alias"},
}

# SDK headings that group symbols rather than name one.
SDK_GROUP_HEADINGS = {"Module Contents", "Package Contents", "Submodules"}

HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")
# An explicit heading id, written after the heading text: ``### Topic [#topics-section]``.
HEADING_ID = re.compile(r"\s*\[#([\w-]+)\]$")
# A property or attribute in an SDK page: ``- **Dataset.created** (`type`): ...``.
ATTRIBUTE_BULLET = re.compile(r"^- \*\*([A-Za-z_][\w.]*)\*\*")
# A REST operation in reference/rest-api.md:
# ``- [`POST /v1/actions`](/docs/reference/rest-api/actions/create-action) — Create action.``
REST_LINE = re.compile(r"^- \[`(?P<method>[A-Z]+) (?P<path>[^`]+)`\]\((?P<link>[^)]+)\)\s*(?:—\s*(?P<summary>.*?))?\.?\s*$")


def cache_dir() -> pathlib.Path:
    """ROBOTO_DOCS_CACHE_DIR if set, else ``$XDG_CACHE_HOME/roboto-docs``.

    Per the XDG Base Directory Specification, XDG_CACHE_HOME defaults to
    ``$HOME/.cache`` when unset or empty, and a relative value is invalid and
    ignored.
    """
    override = os.environ.get("ROBOTO_DOCS_CACHE_DIR")
    if override:
        return pathlib.Path(override)
    xdg = os.environ.get("XDG_CACHE_HOME")
    root = pathlib.Path(xdg) if xdg and os.path.isabs(xdg) else pathlib.Path.home() / ".cache"
    return root / "roboto-docs"


def http_get(url: str, timeout: float = 30.0) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def cached_text(filename: str, url: str, refresh: bool = False, timeout: float = 60.0, valid=None) -> str:
    """Return ``url``'s body, kept at ``cache_dir()/filename`` for 24 hours.

    The file is downloaded again when it is absent, older than
    INVENTORY_MAX_AGE_SECONDS, or ``refresh`` is true. When a download fails,
    or returns a body ``valid`` rejects (an HTML block page, say), a cached
    copy is used with a warning, and nothing is written. When the cache cannot
    be written, the download is returned with a warning.
    """
    path = cache_dir() / filename
    if path.is_file() and not refresh and (time.time() - path.stat().st_mtime) <= INVENTORY_MAX_AGE_SECONDS:
        return path.read_text(encoding="utf-8")
    try:
        raw = http_get(url, timeout=timeout)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        if path.is_file():
            print(f"warning: could not download {url} ({exc}); using the copy at {path}", file=sys.stderr)
            return path.read_text(encoding="utf-8")
        raise SystemExit(f"error: could not download {url}: {exc}")
    text = raw.decode("utf-8", errors="replace")
    if valid and not valid(text):
        if path.is_file():
            print(f"warning: {url} returned an unexpected body; using the copy at {path}", file=sys.stderr)
            return path.read_text(encoding="utf-8")
        raise SystemExit(f"error: {url} returned an unexpected body (not cached); try again later")
    # Write beside the cache and rename into place, so a run killed mid-write
    # or a parallel reader never sees a partial file.
    partial = path.with_name(f"{path.name}.{os.getpid()}.partial")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial.write_text(text, encoding="utf-8")
        os.replace(partial, path)
    except OSError as exc:  # a read-only sandbox or a full disk: the download is still good
        print(f"warning: could not cache {url} at {path} ({exc})", file=sys.stderr)
        try:
            partial.unlink()
        except OSError:
            pass
    return text


def page_path(url: str) -> str:
    """The page path of a docs URL or site-relative link: ``learn/sdk``, ``index`` for the root."""
    for prefix in (BASE_URL, BASE_URL.rstrip("/"), SITE_PREFIX, SITE_PREFIX.rstrip("/"), LEGACY_BASE_URL):
        if url.startswith(prefix):
            url = url[len(prefix):]
            break
    url = url.split("#", 1)[0].split("?", 1)[0].strip("/")
    for suffix in (".html", ".md", ".rst.txt"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
    if url.startswith("_sources/"):
        url = url[len("_sources/"):]
    return url or "index"


def page_url(path: str) -> str:
    return BASE_URL.rstrip("/") if path == "index" else BASE_URL + path


def slugify(text: str) -> str:
    """The id Blume gives a heading: lowercase, punctuation but ``_`` dropped, spaces to ``-``."""
    text = re.sub(r"\\(.)", r"\1", text)  # Markdown escapes: ``lerobot\_names``
    text = re.sub(r"[`*\[\]()]", "", text).strip().lower()
    text = re.sub(r"[^\w\s-]", "", text)
    return re.sub(r"\s", "-", text)


def strip_frontmatter(markdown: str) -> tuple[str, str]:
    """Split a page's ``.md`` into (title from its frontmatter, body)."""
    title = ""
    match = re.match(r"---\n(.*?)\n---\n?", markdown, re.S)
    if match:
        found = re.search(r"^title:\s*(.+?)\s*$", match.group(1), re.M)
        if found:
            title = found.group(1).strip("'\"")
        markdown = markdown[match.end():]
    return title, markdown


def headings(lines: list[str]) -> list[tuple[int, int, str, str]]:
    """(line index, level, text, anchor) of every Markdown heading outside fenced code.

    The anchor is the heading's explicit id when it has one
    (``### Topic [#topics-section]``, which the id is dropped from the text
    of), and its slug otherwise, numbered from ``-1`` when it repeats.
    """
    found = []
    seen: dict[str, int] = {}
    in_fence = False
    for index, line in enumerate(lines):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = HEADING.match(line)
        if match:
            text = match.group(2)
            explicit = HEADING_ID.search(text)
            if explicit:
                text = text[: explicit.start()]
            if explicit:
                anchor = explicit.group(1)
            else:
                # The site numbers a repeated slug: basic-fields, basic-fields-1, ...
                anchor = slugify(text)
                count = seen.get(anchor, 0)
                seen[anchor] = count + 1
                if count:
                    anchor = f"{anchor}-{count}"
            found.append((index, len(match.group(1)), text, anchor))
    return found


def sdk_symbol_name(module: str, heading_text: str) -> str:
    """``roboto.domain.datasets.dataset`` + ``Dataset.from_id()`` -> the symbol's full name."""
    return f"{module}.{heading_text.strip('`').removesuffix('()')}"


_PAGES: dict[str, tuple[str, str]] | None = None


def load_pages(refresh: bool = False) -> dict[str, tuple[str, str]]:
    """Map every page path to (title, Markdown body), read from ``llms-full.txt``.

    The file holds every page of the site, each body identical to the page's
    ``.md``, so one cached download serves search, fetch, and restapi. It is
    parsed once per run; ``refresh`` on the first call downloads it again.
    """
    global _PAGES
    if _PAGES is None:
        full = cached_text("llms-full.txt", LLMS_FULL_URL, refresh=refresh, timeout=120.0, valid=lambda t: "\nSource: " + BASE_URL.rstrip("/") in t)
        _PAGES = {path: (title, "\n".join(body)) for title, path, body in split_full_pages(full)}
    return _PAGES


def sdk_modules(refresh: bool = False) -> dict[str, str]:
    """Map each SDK module's import path to its page path (module pages are titled with it)."""
    return {
        title: path
        for path, (title, _) in load_pages(refresh=refresh).items()
        if path.startswith(SDK_SECTION) and re.fullmatch(r"roboto(\.\w+)*", title)
    }


_SYMBOLS: dict[str, dict[str, str]] | None = None


def symbol_entries(raw: str) -> list | None:
    """The ``symbols`` list of an ``objects.json`` body, or None when it is not one."""
    try:
        entries = json.loads(raw)["symbols"]
    except (ValueError, KeyError, TypeError):
        return None
    return entries if isinstance(entries, list) else None


def load_symbols(refresh: bool = False) -> dict[str, dict[str, str]]:
    """Map every SDK symbol's import name to its ``objects.json`` entry.

    Each entry has ``kind`` (a key of ROLES), ``url`` (page and anchor), and,
    for a name a package re-exports such as ``roboto.Dataset``, ``alias_of``
    naming the object where it is defined.
    """
    global _SYMBOLS
    if _SYMBOLS is None:
        raw = cached_text("objects.json", SYMBOLS_URL, refresh=refresh, valid=symbol_entries)
        entries = symbol_entries(raw)
        if entries is None:
            raise SystemExit(f"error: the cached {SYMBOLS_URL} is not the symbol index this script expects; rerun with --refresh")
        _SYMBOLS = {entry["name"]: entry for entry in entries}
    return _SYMBOLS


def split_full_pages(full: str) -> list[tuple[str, str, list[str]]]:
    """Split ``llms-full.txt`` into (title, page path, body lines) per page.

    A page starts at a ``# <title>`` line directly followed by
    ``Source: <url under BASE_URL>``. The ``---`` separating it from the next
    page is dropped from the body.
    """
    lines = full.splitlines()
    starts = [
        i for i in range(1, len(lines))
        if lines[i].startswith("Source: " + BASE_URL.rstrip("/")) and lines[i - 1].startswith("# ")
    ]
    pages = []
    for n, start in enumerate(starts):
        end = starts[n + 1] - 1 if n + 1 < len(starts) else len(lines)
        body = lines[start + 1: end]
        while body and body[-1].strip() in ("", "---"):
            body.pop()
        pages.append((lines[start - 1][2:].strip(), page_path(lines[start][len("Source: "):].strip()), body))
    return pages


def load_index(refresh: bool = False) -> list[tuple[str, str, str, str]]:
    """Return (name, role, url, title) rows for ``search``.

    Roles are the keys of ROLES. SDK symbols come from ``objects.json``, with a
    re-export's title naming the object it points to. Everything else comes
    from ``llms-full.txt``: guide pages give a ``doc`` row and a ``label`` row
    per h2/h3 section, and CLI pages give ``cli`` rows for the command group
    and each ``## roboto ...`` subcommand. REST API operation pages give
    ``doc`` rows only; the ``restapi`` subcommand covers them in detail.
    """
    rows: list[tuple[str, str, str, str]] = []
    try:
        symbols = load_symbols(refresh=refresh)
    except SystemExit as exc:
        # Page and CLI search do not need the SDK index; search without it.
        print(f"warning: {str(exc).removeprefix('error: ')}; SDK symbols other than modules are left out", file=sys.stderr)
        symbols = {}
    for name, entry in symbols.items():
        rows.append((name, entry["kind"], entry["url"], entry.get("alias_of") or name))
    # A module page objects.json lists under another kind (or not at all)
    # still gets a module row.
    for module, path in sdk_modules(refresh=refresh).items():
        if symbols.get(module, {}).get("kind") != "module":
            rows.append((module, "module", page_url(path), module))
    for path, (title, text) in load_pages(refresh=refresh).items():
        if path.startswith(SDK_SECTION):
            continue
        body = text.splitlines()
        url = page_url(path)
        if path == CLI_SECTION or path.startswith(CLI_SECTION + "/"):
            rows.append((title, "cli", url, title))
            for _, level, text, anchor in headings(body):
                if level == 2 and text.startswith("roboto "):
                    rows.append((text, "cli", f"{url}#{anchor}", text))
        else:
            rows.append((path, "doc", url, title))
            if not path.startswith(REST_SECTION):
                for _, level, text, anchor in headings(body):
                    if level in (2, 3):
                        rows.append((f"{path}#{anchor}", "label", f"{url}#{anchor}", text))
    return rows


def cmd_search(args: argparse.Namespace) -> int:
    rows = load_index(refresh=args.refresh)
    terms = [t.lower() for t in args.terms]
    roles = set().union(*(ROLE_GROUPS.get(r, {r}) for r in args.role)) if args.role else None

    scored = []
    seen = set()
    for name, role, url, title in rows:
        if roles and role not in roles:
            continue
        if (name, role) in seen:
            continue
        haystack = f"{name} {title}".lower()
        if not all(t in haystack for t in terms):
            continue
        seen.add((name, role))
        # Every term filters; only the first term ranks. Rank 0: the whole name
        # or its last dotted or spaced segment equals the first term. Rank 1:
        # the name ends with the first term. Rank 2: any other substring match.
        # Ties sort by name length, then role, then name.
        lowered = name.lower()
        last = re.split(r"[.\s#/]", lowered)[-1]
        if lowered == terms[0] or last == terms[0] or title.lower() == terms[0]:
            rank = 0
        elif lowered.endswith(terms[0]):
            rank = 1
        else:
            rank = 2
        scored.append((rank, len(name), role, name, url, title))

    scored.sort()
    if not scored:
        print("no matches")
        return 1
    shown = scored[: args.limit]
    for _, _, role, name, url, title in shown:
        label = f"  ({title})" if title != name else ""
        print(f"{role:10} {name}{label}\n{'':10} {url}")
    if len(scored) > len(shown):
        print(f"... {len(scored) - len(shown)} more; narrow the terms or raise --limit")
    return 0


def moved_page(path: str) -> str | None:
    """The live path of a page the Sphinx site had at ``path``, or None.

    Sphinx section pages ended in ``/index`` and Blume's do not, and some
    user guides moved into a subfolder (``user-guides/get-started-ros`` is now
    ``user-guides/working-with-ros-logs/get-started-ros``). A unique page in
    the same section with the same last segment is taken as the new home.
    """
    live = set(load_pages())
    if path == "restapi":  # the Sphinx site's Redoc page, restapi.html
        return RESTAPI_PAGE
    if path.endswith("/index") and path[: -len("/index")] in live:
        return path[: -len("/index")]
    leaf = path.rsplit("/", 1)[-1]
    candidates = [page for page in live if page.rsplit("/", 1)[-1] == leaf and page.split("/", 1)[0] == path.split("/", 1)[0]]
    return candidates[0] if len(candidates) == 1 else None


def fetch_markdown(path: str, follow_moves: bool = True) -> tuple[str, str, str, str]:
    """Return (path, source, title, body) of one page. Exits on a missing page.

    The page comes from the cached ``llms-full.txt``. A page not in it, such
    as one published since the cache was written, is fetched as ``<url>.md``.
    When that fails too (a 404, or no network), the path is tried as a moved
    Sphinx path against the cached pages, and the path returned is the new one.
    """
    pages = load_pages()
    if path in pages:
        title, body = pages[path]
        return path, f"{page_url(path)} (via llms-full.txt)", title, body
    url = page_url(path) + ".md" if path != "index" else BASE_URL + "index.md"
    try:
        raw = http_get(url).decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        moved = moved_page(path) if follow_moves else None
        if moved:
            print(f"note: {path} is now {moved}; using that page", file=sys.stderr)
            return fetch_markdown(moved, follow_moves=False)
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code == 404:
                raise SystemExit(f"error: no page at {url}; try `search` to find the page path")
            raise SystemExit(f"error: {url} returned HTTP {exc.code}")
        raise SystemExit(f"error: could not fetch {url}: {exc}")
    if raw.lstrip().startswith("<"):
        raise SystemExit(f"error: {url} returned HTML, not Markdown")
    title, body = strip_frontmatter(raw)
    return path, url, title, body


def heading_ids(path: str, title: str, text: str, anchor: str) -> set[str]:
    """Every anchor a heading answers to: its own, its slug, and on SDK pages the symbol's full name."""
    ids = {anchor, slugify(text), text}
    if path.startswith(SDK_SECTION) and text not in SDK_GROUP_HEADINGS:
        ids.add(sdk_symbol_name(title, text))
    return ids


def cut_section(path: str, title: str, body: str, anchor: str) -> str | None:
    """The part of ``body`` the anchor names, or None when nothing matches.

    A heading's section runs to the next heading of the same or a higher
    level, so a class includes its methods. An SDK property bullet
    (``- **Dataset.created**``) runs to the next unindented line.
    """
    lines = body.splitlines()
    found = headings(lines)
    for n, (index, level, text, own) in enumerate(found):
        if anchor in heading_ids(path, title, text, own):
            end = next((i for i, lvl, _, _ in found[n + 1:] if lvl <= level), len(lines))
            return "\n".join(lines[index:end]).strip()
    if path.startswith(SDK_SECTION):
        for index, line in enumerate(lines):
            match = ATTRIBUTE_BULLET.match(line)
            if match and anchor in (match.group(1), f"{title}.{match.group(1)}"):
                # Properties have no anchor of their own on the rendered page.
                end = next(
                    (i for i in range(index + 1, len(lines)) if lines[i].strip() and not lines[i].startswith(" ")),
                    len(lines),
                )
                return "\n".join(lines[index:end]).strip()
    return None


def resolve_python_name(name: str, refresh: bool) -> tuple[str, str]:
    """Map a dotted Python name to (page path, anchor), anchor "" for a whole module.

    A module page titled with the name wins. Otherwise ``objects.json`` gives
    the page and anchor, which for a re-export such as ``roboto.Dataset`` is
    the defining page. A name the index does not list is not documented.
    """
    modules = sdk_modules(refresh=refresh)
    if name in modules:
        return modules[name], ""
    entry = load_symbols(refresh=refresh).get(name)
    if entry is None:
        raise SystemExit(f"error: '{name}' is not in the SDK symbol index; try `search {name.rsplit('.', 1)[-1]}`")
    url = entry["url"]
    return page_path(url), urllib.parse.unquote(url.split("#", 1)[1]) if "#" in url else ""


def resolve_cli_anchor(anchor: str) -> tuple[str, str] | None:
    """Map an anchor of the Sphinx site's one CLI page to (page path, anchor), or None.

    Sphinx had ``#roboto-datasets-create`` for a command and
    ``#cmdoption-roboto-datasets-create-metadata`` for its options. Here each
    command group has its own page. An option leads to its command, the longest
    one its anchor starts with.
    """
    option = anchor.startswith("cmdoption-")
    wanted = anchor[len("cmdoption-"):] if option else anchor
    places: dict[str, tuple[str, str]] = {}
    for path, (_, body) in load_pages().items():
        if path.startswith(CLI_SECTION + "/"):
            places["roboto-" + path.rsplit("/", 1)[-1]] = (path, "")
            for _, _, _, own in headings(body.splitlines()):
                if own.startswith("roboto-"):
                    places.setdefault(own, (path, own))
    if wanted in places:
        return places[wanted]
    commands = [command for command in places if option and wanted.startswith(command + "-")]
    return places[max(commands, key=len)] if commands else None


def resolve_target(target: str, refresh: bool) -> tuple[str, str]:
    """Map a fetch target to (page path, anchor or "")."""
    target = target.strip()
    if target.startswith("http://") or target.startswith("https://"):
        if not (target.startswith(BASE_URL.rstrip("/")) or target.startswith(LEGACY_BASE_URL)):
            raise SystemExit(f"error: only URLs under {BASE_URL} are supported")
        anchor = urllib.parse.unquote(target.split("#", 1)[1]) if "#" in target else ""
        path = page_path(target)
        # Sphinx anchored SDK symbols by full name; Blume does too, but on the
        # defining module's page, which may differ from the old page.
        if re.fullmatch(r"roboto(\.\w+)+", anchor):
            try:
                return resolve_python_name(anchor, refresh)
            except SystemExit:
                pass  # not in the index (renamed or removed): print the page instead
        if path == CLI_SECTION and anchor:
            return resolve_cli_anchor(anchor) or (path, anchor)
        return path, anchor
    if target == "roboto" or target.startswith("roboto "):
        words = target.split()
        if len(words) == 1:
            return CLI_SECTION, ""
        group = f"{CLI_SECTION}/{words[1]}"
        return group, slugify(target) if len(words) > 2 else ""
    page, _, anchor = target.partition("#")
    # A dotted name with no slash is a Python name, not a page path.
    if "." in page and "/" not in page and not page.endswith((".md", ".html")):
        path, symbol = resolve_python_name(page, refresh)
        return path, anchor or symbol
    return page_path(page), anchor


def emit(text: str, max_chars: int) -> None:
    if max_chars and len(text) > max_chars:
        print(text[:max_chars])
        print(f"\n... truncated at {max_chars} characters; raise --max-chars to see more")
    else:
        print(text)


def cmd_fetch(args: argparse.Namespace) -> int:
    load_pages(refresh=args.refresh)
    path, anchor = resolve_target(args.target, refresh=args.refresh)
    path, url, title, body = fetch_markdown(path)
    text = body.strip()
    section = None
    if anchor:
        section = cut_section(path, title, body, anchor)
        if section is None:
            text = f"(no heading or symbol '{anchor}' on this page; printing the whole page)\n\n" + text
        else:
            text = section
    elif title and not text.startswith("# "):
        text = f"# {title}\n\n{text}"
    print(f"# source: {url}")
    print(f"# section: {page_url(path)}#{anchor}\n" if section is not None else "")
    emit(text, args.max_chars)
    return 0


def verified_stamp() -> dict[str, str]:
    """Return the ``verified-*`` entries from SKILL.md's frontmatter ``metadata``.

    Expected keys are ``verified-sdk`` (an SDK release such as ``0.55.0``) and
    ``verified-on`` (an ISO date). Missing file or block yields an empty dict.
    """
    try:
        text = SKILL_FILE.read_text(encoding="utf-8")
    except OSError:
        return {}
    frontmatter = re.match(r"---\n(.*?)\n---", text, re.S)
    if not frontmatter:
        return {}
    stamp: dict[str, str] = {}
    for match in re.finditer(r"^\s+(verified-[a-z]+):\s*\"?([^\"\n]+?)\"?\s*$", frontmatter.group(1), re.M):
        stamp[match.group(1)] = match.group(2)
    return stamp


def version_key(version: str) -> tuple[int, ...]:
    """Leading numeric components of a version string, for ordering.

    ``v0.55.0`` and ``0.55.0`` compare equal; a suffix such as ``rc1`` and
    everything after it is ignored.
    """
    parts: list[int] = []
    for piece in re.split(r"[.\-+]", version.lstrip("v")):
        if not piece.isdigit():
            break
        parts.append(int(piece))
    return tuple(parts)


def tool_version(name: str) -> tuple[str, str] | None:
    """Return (path, first line of ``<name> --version``) or None when not on PATH."""
    path = shutil.which(name)
    if not path:
        return None
    try:
        proc = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=30)
        line = (proc.stdout or proc.stderr).strip().splitlines()
        return path, line[0] if line else "(no version output)"
    except (OSError, subprocess.SubprocessError) as exc:
        return path, f"(failed to run: {exc})"


def fallback_venv() -> pathlib.Path:
    """Where the no-uv fallback environment lives (see sdk-cookbook.md, "Without uv")."""
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return pathlib.Path(os.environ["LOCALAPPDATA"]) / "roboto-guide" / "venv"
    return pathlib.Path.home() / ".cache" / "roboto-guide" / "venv"


def cmd_env(args: argparse.Namespace) -> int:
    windows = os.name == "nt"
    print(f"platform:       {platform.system()} {platform.release()} {platform.machine()}")
    if windows:
        print("shell:          Windows; PowerShell and cmd quote differently, see references/platforms.md")
    else:
        print(f"shell:          {os.environ.get('SHELL', 'unknown')}")

    major, minor = sys.version_info[:2]
    sdk_ok = (major, minor) >= (3, 10)
    print(f"python:         {platform.python_version()} at {sys.executable}")
    print("                " + ("new enough for the roboto SDK (3.10+)" if sdk_ok else "too old for the roboto SDK, which needs 3.10+; use uv or a newer interpreter for scripts"))
    if windows:
        launcher = "py -3" if shutil.which("py") else "python"
        print(f"launcher:       use `{launcher}` where the skill says `python3`")
    elif not shutil.which("python3"):
        print("launcher:       `python3` is not on PATH; use the interpreter above")

    uv = tool_version("uv")
    print(f"uv:             {uv[1]} at {uv[0]}" if uv else "uv:             not found; install it (references/platforms.md) or build the fallback environment below")
    cli = tool_version("roboto")
    print(f"roboto CLI:     {cli[1]} at {cli[0]}" if cli else "roboto CLI:     not found on PATH; references/getting-started.md step 3 installs it")

    endpoint = os.environ.get("ROBOTO_SERVICE_ENDPOINT")
    if endpoint:
        print(f"endpoint:       {endpoint} (from ROBOTO_SERVICE_ENDPOINT)")
    else:
        print("endpoint:       not set in the environment; the config profile decides. If org names or data look unfamiliar,")
        print("                print RobotoClient.from_env().endpoint from a script to confirm which deployment answers")
    config_path = pathlib.Path(os.environ.get("ROBOTO_CONFIG_FILE") or (pathlib.Path.home() / ".roboto" / "config.json"))
    found: list[str] = []
    if os.environ.get("ROBOTO_API_KEY") or os.environ.get("ROBOTO_BEARER_TOKEN"):
        found.append("ROBOTO_API_KEY is set (checked first by the SDK)")
    if config_path.exists():
        found.append(f"config file present at {config_path}")
    print("credentials:    " + ("; ".join(found) if found else f"none: no ROBOTO_API_KEY and no file at {config_path}; see references/getting-started.md step 2"))
    for var in ("ROBOTO_ORG_ID", "ROBOTO_PROFILE", "ROBOTO_SERVICE_ENDPOINT", "ROBOTO_CACHE_DIR"):
        if os.environ.get(var):
            print(f"{var + ':':<16}{os.environ[var]}")

    venv = fallback_venv()
    interpreter = venv / ("Scripts/python.exe" if windows else "bin/python")
    state = "exists" if interpreter.exists() else "absent"
    print(f"fallback venv:  {venv} ({state}); interpreter {interpreter}")
    print(f"docs cache:     {cache_dir()}")

    if uv:
        print("runner:         uv run (preferred)")
    elif interpreter.exists():
        print(f"runner:         {interpreter} (no uv; refresh it with pip install --upgrade 'roboto[analytics]')")
    elif sdk_ok:
        print("runner:         none yet; build the fallback environment (references/sdk-cookbook.md, \"Without uv\") or install uv")
    else:
        print("runner:         none; this Python cannot host the SDK, so install uv or a Python 3.10+ first (references/platforms.md)")
    return 0


def cmd_versions(args: argparse.Namespace) -> int:
    stamp = verified_stamp()
    verified = stamp.get("verified-sdk")
    print(f"references verified against: roboto {verified or 'unknown'} on {stamp.get('verified-on', 'an unrecorded date')}")

    pypi_latest: str | None = None
    newer: list[str] = []
    try:
        data = json.loads(http_get(PYPI_JSON_URL))
        pypi_latest = data["info"]["version"]
        files = data["releases"].get(pypi_latest) or [{}]
        uploaded = str(files[0].get("upload_time", ""))[:10]
        if verified:
            newer = sorted(
                (v for v in data["releases"] if version_key(v) > version_key(verified)),
                key=version_key,
            )
        print(f"PyPI latest:                 roboto {pypi_latest}" + (f" (uploaded {uploaded})" if uploaded else ""))
    except Exception as exc:  # network, JSON shape, or key errors all read the same to the caller
        print(f"PyPI latest:                 unavailable ({exc})")

    try:
        data = json.loads(http_get(GITHUB_LATEST_RELEASE_URL))
        published = str(data.get("published_at", ""))[:10]
        print(f"GitHub latest release:       {data.get('tag_name')}" + (f" (published {published})" if published else ""))
    except Exception as exc:
        print(f"GitHub latest release:       unavailable ({exc})")

    roboto_bin = shutil.which("roboto")
    if roboto_bin:
        try:
            # The CLI writes its own upgrade notice to stderr; only stdout is the version.
            result = subprocess.run([roboto_bin, "--version"], capture_output=True, text=True, timeout=30)
            print(f"installed CLI:               {result.stdout.strip() or 'no output'}")
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"installed CLI:               {roboto_bin} failed to run ({exc})")
    else:
        print("installed CLI:               not on PATH")

    if verified and pypi_latest:
        if newer:
            print(
                f"verdict: {len(newer)} release(s) newer than the verified one: {', '.join(newer)}. "
                "Re-check any signature or flag taken from references/ against source 1 in SKILL.md before using it."
            )
        else:
            print("verdict: references were verified against the latest release.")
    return 0



def load_rest_operations(refresh: bool = False) -> list[tuple[str, str, str, str, str]]:
    """Return (tag, method, path, page path, summary) for every REST API operation.

    Read from the REST API overview page (cached with every other page in
    ``llms-full.txt``), which lists each operation under a
    ``## <tag>`` heading as ``- [`METHOD /path`](link) — Summary.``.
    """
    load_pages(refresh=refresh)
    _, _, _, body = fetch_markdown(RESTAPI_PAGE)
    operations = []
    tag = ""
    for line in body.splitlines():
        heading = HEADING.match(line)
        if heading and len(heading.group(1)) == 2:
            tag = heading.group(2)
            continue
        match = REST_LINE.match(line.strip())
        if match:
            operations.append((tag, match["method"], match["path"], page_path(match["link"]), match["summary"] or ""))
    if not operations:
        raise SystemExit(f"error: found no operations in {page_url(RESTAPI_PAGE)}.md; open it in a browser instead")
    return operations


def openapi_document(raw: str) -> dict | None:
    """The OpenAPI document in ``raw``, or None when it is not one."""
    try:
        document = json.loads(raw)
    except ValueError:
        return None
    return document if isinstance(document, dict) and isinstance(document.get("paths"), dict) else None


def describe_schema(schema: object, components: dict, parents: tuple[str, ...] = ()) -> tuple[str, list[str]]:
    """Render a JSON Schema as (its type on one line, the lines of its fields).

    ``$ref`` entries are followed into ``components``, so enum values and
    nested fields print without a second lookup. ``parents`` holds the refs
    already open: a ref inside itself, or more than three deep, prints as its
    name only.
    """
    if not isinstance(schema, dict):
        return "any", []
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        if name not in components or name in parents or len(parents) >= 3:
            return name, []
        label, fields = describe_schema(components[name], components, (*parents, name))
        return (name if label == "object" else f"{name}: {label}"), fields
    for key, joiner in (("anyOf", " | "), ("oneOf", " | "), ("allOf", " & ")):
        if key in schema:
            parts = [describe_schema(part, components, parents) for part in schema[key]]
            return joiner.join(label for label, _ in parts), [line for _, fields in parts for line in fields]
    if "enum" in schema:
        return f"one of {json.dumps(schema['enum'])}", []
    if "const" in schema:
        return f"always {json.dumps(schema['const'])}", []
    kind = schema.get("type", "any")
    if kind == "array":
        label, fields = describe_schema(schema.get("items"), components, parents)
        return f"array of {label}", fields
    if schema.get("properties"):
        lines = []
        for name, prop in schema["properties"].items():
            label, fields = describe_schema(prop, components, parents)
            lines.append(f"- {name}{field_notes(prop, name in schema.get('required', []), label)}")
            lines.extend("  " + line for line in fields)
        return "object", lines
    if isinstance(schema.get("additionalProperties"), dict):
        label, fields = describe_schema(schema["additionalProperties"], components, parents)
        return f"object with values of {label}", fields
    return kind + (f" ({schema['format']})" if "format" in schema else ""), []


def field_notes(schema: dict, required: bool, label: str) -> str:
    """The rest of a field's or parameter's line: its type, whether it is required, default, description."""
    default = f", default {json.dumps(schema['default'])}" if "default" in schema else ""
    description = " ".join(schema.get("description", "").split())
    return f" ({label}{', required' if required else ''}{default})" + (f": {description}" if description else "")


def operation_schemas(document: dict, method: str, path: str) -> str:
    """The parameters, request body, and success response of one operation, with every field's type."""
    operation = document["paths"].get(path, {}).get(method.lower(), {})
    components = document.get("components", {}).get("schemas", {})
    out: list[str] = []

    def add(title: str, schema: object) -> None:
        label, fields = describe_schema(schema, components)
        out.extend(["", f"{title}: {label}", *fields])

    parameters = operation.get("parameters", [])
    if parameters:
        out.extend(["", "Parameters:"])
        for parameter in parameters:
            schema = {**parameter.get("schema", {}), "description": parameter.get("description", "")}
            label, fields = describe_schema(parameter.get("schema"), components)
            notes = field_notes(schema, parameter.get("required", False), label)
            out.append(f"- {parameter['name']} in {parameter.get('in')}{notes}")
            out.extend("  " + line for line in fields)
    for media, content in operation.get("requestBody", {}).get("content", {}).items():
        add(f"Request body ({media})", content.get("schema"))
    for status, response in operation.get("responses", {}).items():
        if status.startswith("2"):
            for media, content in response.get("content", {}).items():
                add(f"Response {status} ({media})", content.get("schema"))
    return "\n".join(out).strip()


def load_openapi(refresh: bool = False) -> dict | None:
    """The site's OpenAPI document, or None, with a warning, when it cannot be read."""
    try:
        raw = cached_text(
            "rest-openapi.json", OPENAPI_URL, refresh=refresh, timeout=120.0, valid=lambda t: openapi_document(t) is not None
        )
    except SystemExit as exc:
        print(f"warning: {str(exc).removeprefix('error: ')}; schemas are left out", file=sys.stderr)
        return None
    return openapi_document(raw)


def cmd_restapi(args: argparse.Namespace) -> int:
    operations = load_rest_operations(refresh=args.refresh)
    source = page_url(RESTAPI_PAGE)

    if args.path:
        matching = [op for op in operations if op[2] == args.path]
        if not matching:
            raise SystemExit(f"error: no endpoint at {args.path}; run `restapi <term>` to list paths")
        if args.method:
            wanted = args.method.upper()
            chosen = [op for op in matching if op[1] == wanted]
            if not chosen:
                have = ", ".join(op[1] for op in matching)
                raise SystemExit(f"error: {args.path} has no {wanted}; it has {have}")
            matching = chosen
        out = []
        document = load_openapi(refresh=args.refresh)
        for tag, method, path, page, summary in matching:
            _, url, _, body = fetch_markdown(page)
            text = f"# source: {url}\n\n## {method} {path}\ntag: {tag}    page: {page_url(page)}\n{summary}"
            schemas = operation_schemas(document, method, path) if document else ""
            if schemas:
                text += f"\n\n### Schemas (from {OPENAPI_URL})\n\n{schemas}"
            out.append(f"{text}\n\n### Page\n\n{body.strip()}")
        text = "\n\n".join(out)
    else:
        terms = [t.lower() for t in args.terms]
        by_path: dict[str, list[tuple[str, str, str, str, str]]] = {}
        for op in operations:
            by_path.setdefault(op[2], []).append(op)
        rows = []
        for path in sorted(by_path):
            ops = by_path[path]
            haystack = " ".join(f"{tag} {method} {p} {page.rsplit('/', 1)[-1]} {summary}" for tag, method, p, page, summary in ops).lower()
            if all(t in haystack for t in terms):
                methods = ", ".join(op[1] for op in ops)
                names = ", ".join(op[3].rsplit("/", 1)[-1] for op in ops)
                rows.append(f"{methods:<22} {path:<58} {names}")
        if not rows:
            tags = ", ".join(sorted({op[0] for op in operations}))
            raise SystemExit(f"no endpoint matches {' '.join(args.terms)!r}; tags are: {tags}")
        header = f"# source: {source}\n# {len(rows)} of {len(by_path)} paths; use --path <path> for parameters and schemas\n"
        text = header + "\n".join(rows)

    emit(text, args.max_chars)
    return 0


def main(argv: list[str] | None = None) -> int:
    # Agents read this script through a pipe. On Windows a pipe inherits the
    # console code page (cp437, cp1252), and docs pages contain characters
    # outside it, so print UTF-8 and substitute anything unencodable.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    refresh_help = "download the cached files again even if they are less than 24 hours old"
    parser.add_argument("--refresh", action="store_true", help=refresh_help)
    sub = parser.add_subparsers(dest="command", required=True)

    p_search = sub.add_parser("search", help="list pages, sections, SDK symbols, and CLI commands whose name or title contains every term")
    # Accepted after the subcommand as well. SUPPRESS keeps the subparser from
    # overwriting the value the top-level flag set.
    p_search.add_argument("--refresh", action="store_true", default=argparse.SUPPRESS, help=refresh_help)
    p_search.add_argument("terms", nargs="+", help="every term must appear in the entry's name or title")
    p_search.add_argument(
        "--role",
        action="append",
        choices=sorted(ROLES),
        help="keep only entries of this kind; repeatable. " + ". ".join(f"{k}: {v}" for k, v in ROLES.items()),
    )
    p_search.add_argument("--limit", type=int, default=25, help="maximum entries to print (default 25)")
    p_search.set_defaults(func=cmd_search)

    p_fetch = sub.add_parser(
        "fetch",
        help="print a page as Markdown; with a symbol, CLI command, or #anchor, print only that part",
    )
    p_fetch.add_argument(
        "target",
        help=(
            f"page path (learn/sdk), URL under {BASE_URL}, page#anchor, a Python name (roboto.Dataset.from_id), "
            "or a CLI command in quotes ('roboto datasets create')"
        ),
    )
    p_fetch.add_argument("--max-chars", type=int, default=20000, help="truncate output after this many characters (0 = no limit)")
    p_fetch.add_argument("--refresh", action="store_true", default=argparse.SUPPRESS, help=refresh_help)
    p_fetch.set_defaults(func=cmd_fetch)

    p_versions = sub.add_parser(
        "versions",
        help="compare the SDK release the references were checked against with the latest release and the installed CLI",
    )
    p_versions.set_defaults(func=cmd_versions)

    p_env = sub.add_parser(
        "env",
        help="print platform, shell, Python, uv, roboto CLI, credential presence, and the runner to use; prints no secret",
    )
    p_env.set_defaults(func=cmd_env)

    p_restapi = sub.add_parser(
        "restapi",
        help="list REST API endpoints matching every term, or with --path print one endpoint's parameters and schemas",
    )
    p_restapi.add_argument("terms", nargs="*", help="every term must appear in the endpoint's method, path, tag, or summary")
    p_restapi.add_argument("--path", help="print this endpoint in full, for example /v1/layouts/create")
    p_restapi.add_argument("--method", help="with --path, print only this HTTP method")
    p_restapi.add_argument("--max-chars", type=int, default=20000, help="truncate output after this many characters (0 = no limit)")
    p_restapi.add_argument("--refresh", action="store_true", default=argparse.SUPPRESS, help=refresh_help)
    p_restapi.set_defaults(func=cmd_restapi)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

"""Frank: confine ``read_file`` and ``search_files`` to the active profile's own folder.

Frank (a downstream deployment, not upstream Hermes) runs one Hermes profile per campaign role,
``frank-<campaign>-(admin|volunteer)``, all under one Hermes root on one machine, and every
volunteer of a campaign shares one profile. Those profiles get the two read tools and nothing
else from the ``file`` toolset (``file_read`` in ``tools/toolsets.py``). Upstream removed its own
cross-profile guard (profiles are not isolated there by design), so this module is the limit:

* **Inside the folder only.** Every path is expanded (``~``), anchored at the profile folder when
  relative, resolved with ``realpath`` (``..`` and every symlink), and refused unless it lies
  inside ``realpath(get_hermes_home())``: never the Hermes root, a sibling profile or the rest of
  the machine. Literal and resolved forms are both checked.
* **Only the assistant's own material inside it.** An allowlist: ``SOUL.md`` and the folders
  ``workspace/``, ``plans/``, ``skills/`` and ``memories/`` (``READABLE_FILES``, ``READABLE_DIRS``),
  minus ``skills/.curator_backups/`` and ``skills/.hub/`` (``EXCLUDED_DIRS``). Everything else in
  the profile folder (keys, databases, sessions, logs, caches, uploads, runtime state, whatever a
  later Hermes version adds) is refused for reading, listing and search. Secret-shaped names stay
  refused inside the readable folders too (``SECRET_NAMES``). Matching is case-insensitive.
  Hermes's own read denylist still runs as well.
* **Search never touches a refused file.** The candidate files are collected here, filtered, and
  only they are handed to ripgrep by name, so no match, count, "hidden file matches" hint or
  truncation flag can come from a refused file.

It applies when the active profile's name is a frank name (``FRANK_PROFILE_RE``), so no
config key, tool argument or environment setting can turn it off, and it fails closed: when the
folder cannot be determined, file access is not on this host, or ripgrep is missing, the tools
refuse. ``frank_control.profile_policy`` uses the same pattern to pick the profiles it manages.
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from dataclasses import dataclass

from agent.file_safety import get_read_block_error
from hermes_constants import get_hermes_home
from hermes_platform.resolver.core import locate_command
from tools.builtin.files.models import SearchMatch, SearchResult
from tools.builtin.files.search import _bundled_rg

FRANK_PROFILE_RE = re.compile(r"^frank-.+-(admin|volunteer)$")

# Relative to the profile folder, lower-cased. All volunteers of a campaign share one profile, so
# anything not named here may hold another user's chats, uploads or keys.
READABLE_FILES = ("soul.md",)
READABLE_DIRS = ("workspace", "plans", "skills", "memories")
EXCLUDED_DIRS = ("skills/.curator_backups", "skills/.hub")
# Refused in every component of the path, even inside a readable folder.
SECRET_NAMES = (
    ".env*", "config.yaml*", "config.yml*", "profile.yaml*", "auth.*", "*.bak*", "*.db*", "*.sqlite*",
    "*.pem", "*.key", "id_rsa*", "id_ed25519*", "id_ecdsa*", "id_dsa*", "credentials*", "*token*.json",
    ".ssh", "gateway*",
)

_MAX_FILES = 5000
_RG_TIMEOUT_S = 30
_MAX_COLUMNS = 500


class ConfinementError(Exception):
    """A path the active frank profile may not read; the message is safe to show the model."""


def confined_root() -> str | None:
    """``realpath`` of the active profile folder when it is a frank profile, else None.

    Raises when the folder cannot be determined, so a caller that cannot tell fails closed."""
    home = os.fspath(get_hermes_home())
    if not FRANK_PROFILE_RE.match(os.path.basename(os.path.normpath(home))):
        return None
    return os.path.realpath(home)


def _relative(path: str, root: str) -> str | None:
    """*path* relative to *root* in lower case, or None when it is outside."""
    try:
        if os.path.commonpath([path, root]) != root:
            return None
    except ValueError:
        return None
    rel = os.path.relpath(path, root)
    return "" if rel == "." else rel.replace(os.sep, "/").lower()


def _under(rel: str, dirs: tuple[str, ...]) -> bool:
    return any(rel == d or rel.startswith(d + "/") for d in dirs)


def _refused_rel(rel: str) -> bool:
    """Whether a path inside the folder (relative, lower-cased; "" is the folder) is refused."""
    if rel == "":
        return False
    if rel not in READABLE_FILES and not _under(rel, READABLE_DIRS):
        return True
    if _under(rel, EXCLUDED_DIRS):
        return True
    return any(fnmatch.fnmatchcase(part, pat) for part in rel.split("/") if part for pat in SECRET_NAMES)


def resolve(path: str, root: str) -> str:
    """The real path *path* names, or ``ConfinementError`` when it is outside or refused."""
    if not isinstance(path, str) or not path.strip():
        raise ConfinementError("A path is required.")
    try:
        expanded = os.path.expanduser(path)
        literal = os.path.normpath(os.path.join(root, expanded))
        real = os.path.realpath(literal)
    except (OSError, ValueError) as exc:
        raise ConfinementError(f"Cannot resolve '{path}'.") from exc
    for candidate in (literal, real):
        rel = _relative(candidate, root)
        if rel is None:
            raise ConfinementError(f"Access denied: '{path}' is outside this assistant's folder.")
        if _refused_rel(rel):
            raise ConfinementError(f"Access denied: '{path}' holds private data and cannot be read.")
    return real


def allowed(path: str, root: str) -> bool:
    """Whether *path* (an entry found inside the folder) may be shown; any error means no."""
    try:
        resolve(path, root)
    except ConfinementError:
        return False
    return not get_read_block_error(os.path.realpath(path))


# -- search ----------------------------------------------------------------------------------------

@dataclass(frozen=True)
class SearchRequest:
    pattern: str
    target: str
    file_glob: str | None
    limit: int
    offset: int
    output_mode: str
    context: int
    order: str


def _candidate_files(top: str, root: str) -> tuple[list[str], bool]:
    """Readable regular files under *top* (a resolved, allowed path), and whether the cap was hit."""
    if os.path.isfile(top):
        return ([top] if allowed(top, root) else []), False
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames
                             if not os.path.islink(os.path.join(dirpath, d)) and allowed(os.path.join(dirpath, d), root))
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            if allowed(path, root) and os.path.isfile(path):
                found.append(path)
                if len(found) >= _MAX_FILES:
                    return found, True
    return found, False


def _glob_match(path: str, top: str, glob: str) -> bool:
    rel = os.path.relpath(path, top).replace(os.sep, "/")
    glob = glob.lower()
    return fnmatch.fnmatchcase(os.path.basename(path).lower(), glob) or fnmatch.fnmatchcase(rel.lower(), glob)


def _page(items: list, req: SearchRequest) -> tuple[list, bool]:
    return items[req.offset:req.offset + req.limit], len(items) > req.offset + req.limit


def _ripgrep() -> str | None:
    bundled = _bundled_rg()
    if bundled:
        return bundled
    found = locate_command("rg")
    return found.command[0] if found.found else None


def _run_rg(files: list[str], req: SearchRequest) -> tuple[str, str | None]:
    rg = _ripgrep()
    if rg is None:
        return "", "Search is unavailable: ripgrep was not found."
    mode = {"files_only": ["--files-with-matches"], "count": ["--count"]}.get(req.output_mode, [])
    context = ["--context", str(req.context)] if req.output_mode == "content" and req.context > 0 else []
    argv = [rg, "--no-config", "--no-messages", "--color", "never", "--with-filename", "--null",
            "--line-number", "--max-columns", str(_MAX_COLUMNS), "--max-columns-preview",
            *mode, *context, "--regexp", req.pattern, "--", *files]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=_RG_TIMEOUT_S, cwd=os.path.dirname(files[0]), stdin=subprocess.DEVNULL,
                              check=False)
    except subprocess.TimeoutExpired:
        return "", "Search timed out."
    except OSError as exc:
        return "", f"Search failed: {exc.strerror or exc}"
    if proc.returncode not in (0, 1):
        reason = (proc.stderr or "").strip().splitlines()
        return "", f"Search failed: {reason[0] if reason else 'invalid pattern'}"
    return proc.stdout, None


def _parse_rg(stdout: str, req: SearchRequest, wanted: set[str]) -> SearchResult:
    matches: list[SearchMatch] = []
    counts: dict[str, int] = {}
    if req.output_mode == "files_only":  # with --null each path ends in NUL, not a newline
        files = [p for p in dict.fromkeys(stdout.split("\0")) if p in wanted]
        shown, more = _page(files, req)
        return SearchResult(files=shown, total_count=len(files), truncated=more)
    for line in stdout.splitlines():
        path, sep, rest = line.partition("\0")
        if not sep or path not in wanted:
            continue  # only the files handed to rg; anything else is dropped
        if req.output_mode == "count":
            counts[path] = int(rest) if rest.isdigit() else 0
        else:
            number = re.match(r"^(\d+)[:\-](.*)$", rest, re.DOTALL)
            if number:
                matches.append(SearchMatch(path=path, line_number=int(number.group(1)), content=number.group(2)))
    if req.output_mode == "count":
        shown, more = _page(list(counts.items()), req)
        return SearchResult(counts=dict(shown), total_count=sum(counts.values()), truncated=more)
    shown, more = _page(matches, req)
    return SearchResult(matches=shown, total_count=len(matches), truncated=more)


def search(path: str, root: str, req: SearchRequest) -> SearchResult:
    """``search_files`` inside the folder. Raises ``ConfinementError`` for a refused root."""
    top = resolve(path, root)
    if not os.path.exists(top):
        return SearchResult(error=f"Path not found: {path}")
    files, capped = _candidate_files(top, root)
    warning = f"Searched the first {_MAX_FILES} files only." if capped else None
    if req.target == "files":
        hits = [f for f in files if _glob_match(f, top, req.pattern or "*")]
        if req.order == "modified":
            hits.sort(key=lambda f: os.path.getmtime(f), reverse=True)
        shown, more = _page(hits, req)
        return SearchResult(files=shown, total_count=len(hits), truncated=more, warning=warning)
    if req.file_glob:
        files = [f for f in files if _glob_match(f, top, req.file_glob)]
    if not files:
        return SearchResult(total_count=0, warning=warning)
    stdout, error = _run_rg(files, req)
    if error:
        return SearchResult(error=error)
    result = _parse_rg(stdout, req, set(files))
    result.warning = warning
    return result


def listing_filter(root: str):
    """A ``directory_listing`` predicate that keeps only entries this profile may read."""
    return lambda entry_path: allowed(entry_path, root)

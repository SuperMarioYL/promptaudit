"""Per-package text fetcher.

For each resolved package, pulls the corpus the scanner cares about — README,
description/summary, error strings — into a local filesystem cache at
``~/.promptaudit/cache/<ecosystem>/<name>/<version>/``.

Cache layout (per package version)::

    meta.json     # {"name", "version", "ecosystem", "fetched_at", "sources": {...}}
    readme.md     # primary README text (npm/PyPI)
    summary.txt   # short description / summary
    errors.txt    # extracted string-literal candidates from tarball/sdist (best-effort)

Build notes from mvp_plan.md that drive this module:

* npm's ``readme`` field is empty for many popular packages (e.g. express);
  if so, download ``dist.tarball`` and pull README from the tarball root.
* PyPI ``requires_dist`` is handled in resolver.py; here we just consume the
  same JSON endpoint for ``info.description`` / ``info.summary``.
"""

from __future__ import annotations

import io
import json
import re
import sys
import tarfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import requests

from .resolver import (
    HTTP_TIMEOUT,
    MAX_REGISTRY_JSON_BYTES,
    NPM_REGISTRY,
    PYPI_REGISTRY,
    USER_AGENT,
    ResolvedPackage,
)

DEFAULT_CACHE_ROOT = Path.home() / ".promptaudit" / "cache"
MAX_TARBALL_BYTES = 8 * 1024 * 1024  # don't pull >8MB tarballs just to grep a README
MAX_TEXT_FILE_BYTES = 512 * 1024
# Decompression-bomb guard. MAX_TARBALL_BYTES bounds the COMPRESSED download and
# MAX_TEXT_FILE_BYTES bounds a SINGLE member, but neither bounds the TOTAL
# uncompressed bytes across all members: a crafted high-ratio sdist of thousands
# of just-under-512KB highly-compressible members fits under the 8MB compressed
# cap yet expands to ~1GB once each member is fh.read() into memory, OOMing/hanging
# the scanner on a routine `promptaudit scan .` (an attacker-controlled PyPI sdist
# is exactly the supply-chain surface this tool audits). We therefore cap the
# running total of uncompressed bytes read across all members, the number of
# members inspected, and read each member through a bounded reader so a single
# lying-size member can't blow the budget in one read.
MAX_SDIST_UNCOMPRESSED_BYTES = 24 * 1024 * 1024  # total expanded bytes budget
MAX_SDIST_MEMBERS = 2000  # members inspected before we stop walking the archive
README_CANDIDATE_NAMES = (
    "README.md",
    "README.MD",
    "readme.md",
    "README",
    "README.markdown",
    "README.rst",
    "README.txt",
)
# Source files the scanner reads. Defined here so the cache-hit check and the
# scanner agree on what counts as a cached corpus.
CACHE_SOURCE_FILES = ("readme.md", "summary.txt", "errors.txt")
# Match printable string literals long enough to plausibly carry an imperative
# sentence. Used as a best-effort error-string sweep over sdists.
STRING_LITERAL_RE = re.compile(rb'["\']([\x20-\x7e]{40,400})["\']')


class CachePathError(ValueError):
    """A package's cache key is unsafe or resolves outside the cache root."""


class _ReadmeFetchFailed(Exception):
    """The npm tarball README fallback failed (transport / size / archive / cap).

    Distinct from an archive that simply contains no README member (which
    returns ``None`` and stays non-fatal): a failed fallback must surface as an
    unscanned coverage gap, not silently promote a summary-only cache as "ok".
    """


class _VersionNotFound(Exception):
    """The registry returned 404 for a package/version.

    A yanked, unpublished, or wrongly-resolved version — itself a supply-chain
    red flag. Kept distinct from ``requests.RequestException`` (a transient
    transport failure) so ``_fetch_one`` can attribute the coverage gap to a
    missing version rather than a network blip, and so the 404 path is not
    silently promoted to a scanned-clean cache dir.
    """


@dataclass(frozen=True)
class FetchResult:
    """Outcome of fetching a single package."""

    package: ResolvedPackage
    cache_dir: Path
    sources_written: tuple[str, ...]
    status: str  # "ok" | "skipped" | "error"
    message: str = ""


def fetch_all(
    packages: Iterable[ResolvedPackage],
    cache_root: Path | None = None,
    *,
    force: bool = False,
) -> list[FetchResult]:
    """Fetch corpus for every package, returning per-package outcomes."""
    cache_root = (cache_root or DEFAULT_CACHE_ROOT).expanduser()
    cache_root.mkdir(parents=True, exist_ok=True)
    session = _http_session()
    results: list[FetchResult] = []
    for pkg in packages:
        results.append(_fetch_one(pkg, cache_root, session, force=force))
    return results


def cache_dir_for(pkg: ResolvedPackage, cache_root: Path | None = None) -> Path:
    """Resolve where a given package's cache lives (no I/O).

    Validates the package's cache key and enforces that the resolved target
    stays inside ``cache_root`` so a hostile name/version can never create,
    promote, or delete paths outside the cache root.
    """
    root = (cache_root or DEFAULT_CACHE_ROOT).expanduser()
    try:
        key = pkg.cache_key
    except ValueError as exc:
        raise CachePathError(str(exc)) from exc
    target = root / key
    root_resolved = root.resolve()
    target_resolved = target.resolve()
    if target_resolved == root_resolved or not target_resolved.is_relative_to(
        root_resolved
    ):
        raise CachePathError(
            f"cache path escapes cache root: {pkg.name!r}@{pkg.version!r}"
        )
    return target


def _cache_entry_matches(target: Path, pkg: ResolvedPackage) -> bool:
    """True iff ``target`` holds a metadata-verified entry for ``pkg``."""
    try:
        meta = json.loads((target / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict):
        return False
    if (
        meta.get("name") != pkg.name
        or meta.get("version") != pkg.version
        or meta.get("ecosystem") != pkg.ecosystem
    ):
        return False
    return any((target / name).exists() for name in CACHE_SOURCE_FILES)


def _fetch_one(
    pkg: ResolvedPackage,
    cache_root: Path,
    session: requests.Session,
    *,
    force: bool,
) -> FetchResult:
    try:
        target = cache_dir_for(pkg, cache_root)
    except ValueError as exc:
        # An unsafe package name/version is a per-package coverage error, not
        # a crash. No mkdir/rmtree has run yet.
        return FetchResult(pkg, cache_root, (), "error", f"unsafe_cache_key: {exc}")
    meta_path = target / "meta.json"
    if meta_path.exists() and not force:
        if _cache_entry_matches(target, pkg):
            return FetchResult(pkg, target, (), "skipped", "cached")
        # A stale or colliding entry that does not belong to this package must
        # not be treated as a cache hit — and must not survive a failed refetch
        # to be scanned as this package's corpus.
        _rmtree(target)

    if pkg.ecosystem not in ("npm", "pypi"):
        return FetchResult(pkg, target, (), "error", f"unknown ecosystem {pkg.ecosystem}")

    # Fetch into a temp dir first; only promote to the real cache path on
    # success. A failed fetch must NOT leave an empty cache dir behind — the
    # scanner would then treat the package as "scanned, zero findings" and an
    # undownloadable dependency would silently pass the CI gate (false negative
    # on exactly the surface this tool exists to cover). Leaving no dir means a
    # later run retries instead of trusting an empty directory.
    staging = target.parent / f".{target.name}.tmp"
    if staging.exists():
        _rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        if pkg.ecosystem == "npm":
            sources = _fetch_npm(pkg, staging, session)
        else:
            sources = _fetch_pypi(pkg, staging, session)
    except _VersionNotFound as exc:
        # A 404 (yanked / unpublished / wrongly-resolved version) is a coverage
        # failure, not a clean result — and a yanked version is itself a
        # supply-chain red flag. Do NOT promote an empty cache dir: the scanner
        # would otherwise see "dir exists, zero source files" and emit zero
        # findings, silently passing the CI gate (the exact false-negative shape
        # v0.2.0's RequestException fix targeted, but the 404 path slipped past
        # it). Leaving no dir means a later run retries.
        _rmtree(staging)
        return FetchResult(pkg, target, (), "error", f"version_not_found: {exc}")
    except _ReadmeFetchFailed as exc:
        # The canonical readme was empty and the tarball fallback failed; a
        # summary-only cache must not be promoted as fully scanned.
        _rmtree(staging)
        return FetchResult(pkg, target, (), "error", f"readme_fetch_failed: {exc}")
    except requests.RequestException as exc:
        _rmtree(staging)
        return FetchResult(pkg, target, (), "error", f"network: {exc}")
    except Exception as exc:  # pragma: no cover — last-ditch isolation
        _rmtree(staging)
        return FetchResult(pkg, target, (), "error", f"{type(exc).__name__}: {exc}")

    # A fetch that returned zero source files (e.g. a manifest with no readme,
    # description, or extractable error strings) is likewise a coverage failure:
    # the scanner would emit zero findings for an empty cache dir and the dep
    # would silently pass the gate. Don't promote an empty corpus to "ok".
    if not sources:
        _rmtree(staging)
        return FetchResult(
            pkg, target, (), "error", "empty_corpus: no readme/summary/error text"
        )

    meta = {
        "name": pkg.name,
        "version": pkg.version,
        "ecosystem": pkg.ecosystem,
        "via_path": list(pkg.via_path),
        "fetched_at": int(time.time()),
        "sources": sources,
    }
    (staging / "meta.json").write_text(
        json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8"
    )
    # Promote staging → final atomically-ish. Remove a stale target first
    # (e.g. a force-refetch over an existing entry).
    if target.exists():
        _rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging.replace(target)
    return FetchResult(pkg, target, tuple(sources.keys()), "ok")


def _rmtree(path: Path) -> None:
    """Best-effort recursive delete (used to clean up staging / stale cache)."""
    import shutil

    shutil.rmtree(path, ignore_errors=True)


# ---------- npm ----------------------------------------------------------------


def _fetch_npm(
    pkg: ResolvedPackage, target: Path, session: requests.Session
) -> dict[str, str]:
    """Pull README + description for an npm package; fall back to tarball if empty."""
    sources: dict[str, str] = {}
    url = f"{NPM_REGISTRY}/{pkg.name}/{pkg.version}"
    # Streaming + bounded (fix-registry-json-fetch-unbounded): the v0.5.0 path
    # used non-streaming ``session.get()`` + ``.json()`` with no byte cap, so a
    # crafted multi-MB registry doc OOMed the scanner on a routine scan.
    resp = session.get(url, timeout=HTTP_TIMEOUT, stream=True)
    if resp.status_code == 404:
        raise _VersionNotFound(f"{pkg.name}@{pkg.version} not on npm registry")
    resp.raise_for_status()
    manifest = _read_json_bounded(resp, MAX_REGISTRY_JSON_BYTES)
    if not isinstance(manifest, dict):
        # Oversized / unparseable registry doc → empty corpus (coverage gap),
        # not a silent clean scan. We can't reach the tarball URL either
        # (it lives in manifest.dist.tarball), so nothing to fall back to.
        return sources

    # fix-fetcher-nonstring-registry-fields: a crafted/malformed registry doc
    # (the tool's canonical supply-chain surface) with a non-string
    # `readme`/`description` (e.g. 42 / ["a"]) would crash on `.strip()` below
    # and surface the operator-facing fetch reason as the last-ditch
    # "AttributeError: ..." string. Treat a non-string field as empty — the
    # exact path an empty/absent field already takes (the tarball fallback
    # still runs for a non-string readme).
    readme = manifest.get("readme")
    readme = readme.strip() if isinstance(readme, str) else ""
    description = manifest.get("description")
    description = description.strip() if isinstance(description, str) else ""

    if description:
        (target / "summary.txt").write_text(description, encoding="utf-8")
        sources["summary"] = "registry.description"

    if readme and not _looks_like_no_readme(readme):
        (target / "readme.md").write_text(readme, encoding="utf-8")
        sources["readme"] = "registry.readme"
    else:
        # Build note: many popular npm packages (e.g. express) have an empty
        # `readme` field on the version document — fall back to the tarball.
        # fix-v0130: the `or {}` default only applies to a FALSY `dist`, so a
        # truthy non-dict `dist` (e.g. ``"dist": ["x"]``) raised AttributeError
        # here and the last-ditch handler surfaced that internal string as the
        # operator-facing coverage-gap reason. Skip the fallback instead.
        dist = manifest.get("dist")
        tarball_url = dist.get("tarball") if isinstance(dist, dict) else None
        if tarball_url and isinstance(tarball_url, str):
            try:
                extracted = _extract_readme_from_tarball(session, tarball_url)
            except _ReadmeFetchFailed:
                # With other sources already written (e.g. a description), a
                # failed fallback must surface as unscanned. With no sources at
                # all, let the caller's empty-corpus guard report the gap.
                if not sources:
                    return sources
                raise
            if extracted:
                (target / "readme.md").write_text(extracted, encoding="utf-8")
                sources["readme"] = "dist.tarball"

    return sources


def _looks_like_no_readme(text: str) -> bool:
    """npm sometimes stores a sentinel like 'ERROR: No README data found!' verbatim."""
    return text.strip().lower().startswith("error: no readme")


def _extract_readme_from_tarball(
    session: requests.Session, tarball_url: str
) -> str | None:
    """Extract README text from an npm tarball.

    Returns ``None`` only when the archive has no README member. A transport,
    size-cap, invalid-archive, or member-cap failure raises
    ``_ReadmeFetchFailed`` so the caller can surface the coverage gap.
    """
    try:
        resp = session.get(tarball_url, timeout=HTTP_TIMEOUT, stream=True)
        resp.raise_for_status()
        payload = _read_bounded(resp, MAX_TARBALL_BYTES)
    except requests.RequestException as exc:
        raise _ReadmeFetchFailed(f"tarball request failed: {exc}") from exc
    if payload is None:
        raise _ReadmeFetchFailed("tarball exceeds size cap")

    try:
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
            # Iterate LAZILY (``for member in tar`` yields ``tar.next()`` one at
            # a time) and break on the first README candidate. ``tar.getmembers()``
            # is EAGER: it decompresses the whole ``r:gz`` archive and materialises
            # a TarInfo (~500 B) for EVERY member before the find-loop — a
            # DoS/OOM on a crafted high-member-count npm tarball (the tool's
            # canonical supply-chain surface). The v0.4.0 decompression-bomb fix
            # bounded the SDIST string sweep (``_extract_strings_from_sdist``)
            # but this separate extractor was never given the same treatment, so
            # the identical bomb class survived on the README channel.
            members_seen = 0
            for member in tar:
                members_seen += 1
                if members_seen > MAX_SDIST_MEMBERS:
                    # Bound the decompression DoS: if the README isn't in the
                    # first MAX_SDIST_MEMBERS entries, give up rather than
                    # decompress a megabyte-bomb archive. This is a fallback
                    # failure (not a no-README archive).
                    raise _ReadmeFetchFailed(
                        f"tarball member cap exceeded ({MAX_SDIST_MEMBERS})"
                    )
                if not member.isfile():
                    continue
                # npm tarballs root everything at "package/<file>".
                base = member.name.split("/", 1)[-1]
                if base not in README_CANDIDATE_NAMES:
                    continue
                # ``member.size`` is the DECLARED size; ``tarfile.extractfile``
                # already caps ``fh.read()`` at ``member.size``, so the pre-filter
                # below is the real per-member guard. Route the read through the
                # sdist path's bounded reader anyway for defence-in-depth parity
                # with ``_extract_strings_from_sdist`` (a lying-size member that
                # somehow slipped past the pre-filter still can't blow memory).
                if member.size > MAX_TEXT_FILE_BYTES:
                    continue
                fh = tar.extractfile(member)
                if fh is None:
                    continue
                raw, _consumed = _read_member_bounded(fh, MAX_TEXT_FILE_BYTES)
                if not raw:
                    # Member exceeded the per-member cap — keep looking rather
                    # than read a partial / misleading README.
                    continue
                return raw.decode("utf-8", errors="replace")
    except (tarfile.TarError, OSError) as exc:
        raise _ReadmeFetchFailed(f"invalid tarball: {exc}") from exc
    return None


# ---------- PyPI ---------------------------------------------------------------


def _fetch_pypi(
    pkg: ResolvedPackage, target: Path, session: requests.Session
) -> dict[str, str]:
    sources: dict[str, str] = {}
    url = f"{PYPI_REGISTRY}/{pkg.name}/{pkg.version}/json"
    # Streaming + bounded (fix-registry-json-fetch-unbounded): the v0.5.0 path
    # used non-streaming ``session.get()`` + ``.json()`` with no byte cap, so a
    # crafted multi-MB registry doc OOMed the scanner on a routine scan.
    resp = session.get(url, timeout=HTTP_TIMEOUT, stream=True)
    if resp.status_code == 404:
        raise _VersionNotFound(f"{pkg.name}@{pkg.version} not on PyPI")
    resp.raise_for_status()
    payload = _read_json_bounded(resp, MAX_REGISTRY_JSON_BYTES)
    if not isinstance(payload, dict):
        # Oversized / unparseable registry doc → empty corpus (coverage gap).
        return sources
    # fix-fetcher-nonstring-registry-fields: the `or {}` default only applies
    # when `info` is ABSENT or falsy — a truthy non-dict `info` (e.g. ["a"])
    # would crash on `info.get("summary")` below and surface the last-ditch
    # "AttributeError: ..." string as the fetch reason. Treat a non-dict
    # `info` as the empty-info path (no summary/description sources; the sdist
    # peek below still runs).
    info = payload.get("info")
    if not isinstance(info, dict):
        info = {}

    summary = info.get("summary")
    summary = summary.strip() if isinstance(summary, str) else ""
    if summary:
        (target / "summary.txt").write_text(summary, encoding="utf-8")
        sources["summary"] = "info.summary"

    description = info.get("description")
    description = description.strip() if isinstance(description, str) else ""
    if description:
        (target / "readme.md").write_text(description, encoding="utf-8")
        sources["readme"] = "info.description"

    # Best-effort: peek at the sdist for in-code string literals. Errors here
    # are non-fatal — the scanner can still run on README + summary.
    urls = payload.get("urls")
    sdist_url = _pick_sdist_url(urls) if isinstance(urls, list) else None
    if sdist_url:
        candidates = _extract_strings_from_sdist(session, sdist_url)
        if candidates:
            (target / "errors.txt").write_text("\n".join(candidates), encoding="utf-8")
            sources["errors"] = "sdist.strings"

    return sources


def _pick_sdist_url(urls: list[dict]) -> str | None:
    for entry in urls:
        if not isinstance(entry, dict):
            # fix-fetcher-nonstring-registry-fields: a crafted/malformed doc
            # with a non-mapping `urls` entry would crash on entry.get below.
            continue
        if entry.get("packagetype") == "sdist":
            return entry.get("url")
    return None


class _BudgetExceeded(Exception):
    """Raised to abort sdist extraction once a hard budget is hit.

    Either the total uncompressed bytes read, the member count inspected, or the
    500-string early-exit. Caught so the caller returns what it collected so far
    rather than the whole (possibly malicious) archive.
    """


def _read_member_bounded(fh, remaining: int) -> tuple[bytes, int]:
    """Read at most ``remaining`` bytes from a member, ignoring its declared size.

    Returns ``(blob, bytes_consumed)``. A decompression bomb can declare a small
    ``member.size`` yet stream far more on read; reading in capped chunks means
    even a lying member can never push us past the running uncompressed budget in
    a single ``fh.read()`` call.

    ``bytes_consumed`` is the ACTUAL bytes read for a normal member (so a 1KB
    file debits only 1KB of the budget, not the 512KB per-member cap — the
    v0.5.0 ``max(len(blob), MAX_TEXT_FILE_BYTES)`` floor charged every member
    at the full cap, so the 24MB budget exhausted at 48 members and truncated
    legit >48-member sdists). For an oversized member (one exceeding the
    per-member cap) ``bytes_consumed`` is ``cap + 1``: the flood guard so a
    flood of oversized members still drains the budget and terminates the walk,
    but a SINGLE huge file can't exhaust the whole budget on its own.
    """
    cap = max(0, min(remaining, MAX_TEXT_FILE_BYTES))
    if cap == 0:
        raise _BudgetExceeded("uncompressed byte budget exhausted")
    # +1 so we can detect a member that exceeds the per-member cap and skip it
    # without materialising the whole thing.
    data = fh.read(cap + 1)
    if len(data) > cap:
        # Member is larger than we allow — drop it (don't scan a partial,
        # potentially misleading slice) but charge cap+1 against the budget so
        # a flood of oversized members still drains the budget and terminates.
        return b"", cap + 1
    return data, len(data)


def _extract_strings_from_sdist(
    session: requests.Session, sdist_url: str
) -> list[str]:
    try:
        resp = session.get(sdist_url, timeout=HTTP_TIMEOUT, stream=True)
        resp.raise_for_status()
        payload = _read_bounded(resp, MAX_TARBALL_BYTES)
    except requests.RequestException:
        return []
    if payload is None:
        return []

    collected: list[str] = []
    seen: set[str] = set()
    # Mutable accounting shared across members. ``budget`` is the remaining
    # uncompressed-byte allowance; ``members`` counts archive entries inspected.
    budget = {"bytes": MAX_SDIST_UNCOMPRESSED_BYTES, "members": 0}

    def _scan_bytes(blob: bytes) -> None:
        for match in STRING_LITERAL_RE.finditer(blob):
            candidate = match.group(1).decode("ascii", errors="replace").strip()
            if len(candidate) < 40 or candidate in seen:
                continue
            seen.add(candidate)
            collected.append(candidate)
            if len(collected) >= 500:
                raise _BudgetExceeded("string cap reached")

    def _charge_member() -> None:
        """Count one inspected member; abort once the member-count cap is hit."""
        budget["members"] += 1
        if budget["members"] > MAX_SDIST_MEMBERS:
            raise _BudgetExceeded("member count cap reached")

    def _read_and_account(fh) -> bytes:
        """Read a member bounded by the running budget and debit what we read."""
        if budget["bytes"] <= 0:
            raise _BudgetExceeded("uncompressed byte budget exhausted")
        blob, bytes_consumed = _read_member_bounded(fh, budget["bytes"])
        # Debit the ACTUAL bytes consumed (not the per-member cap) so a legit
        # sdist of many small members isn't truncated at 48 — the v0.5.0
        # ``max(len(blob), MAX_TEXT_FILE_BYTES)`` floor charged every member
        # at the 512KB cap, exhausting the 24MB budget at 48 members. The
        # oversized-member flood guard is preserved inside _read_member_bounded
        # (it charges cap+1 for a lying-size member).
        budget["bytes"] -= bytes_consumed
        return blob

    try:
        buf = io.BytesIO(payload)
        if sdist_url.endswith(".zip"):
            try:
                with zipfile.ZipFile(buf) as zf:
                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        if not info.filename.endswith((".py", ".txt", ".md", ".rst")):
                            continue
                        _charge_member()
                        # Honour the declared size as a cheap pre-filter, but the
                        # bounded read below is the real guard against a lying size.
                        if info.file_size > MAX_TEXT_FILE_BYTES:
                            continue
                        with zf.open(info) as fh:
                            _scan_bytes(_read_and_account(fh))
            except zipfile.BadZipFile:
                return collected
        else:
            try:
                with tarfile.open(fileobj=buf, mode="r:*") as tar:
                    for member in tar:
                        if not member.isfile():
                            continue
                        if not member.name.endswith((".py", ".txt", ".md", ".rst")):
                            continue
                        _charge_member()
                        if member.size > MAX_TEXT_FILE_BYTES:
                            continue
                        fh = tar.extractfile(member)
                        if fh is None:
                            continue
                        _scan_bytes(_read_and_account(fh))
            except tarfile.TarError:
                return collected
    except _BudgetExceeded:
        pass

    return collected


# ---------- shared -------------------------------------------------------------


def _read_bounded(resp: requests.Response, max_bytes: int) -> bytes | None:
    """Read at most ``max_bytes`` from a streaming response, else give up."""
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _read_json_bounded(
    resp: requests.Response, max_bytes: int
) -> dict | list | None:
    """Read a streaming response capped at ``max_bytes`` and parse as JSON.

    Returns ``None`` when the body exceeds the cap or fails to parse, so a
    crafted multi-MB registry doc (the npm/PyPI registry GET surface hit on
    every ``promptaudit scan .``) can't OOM the scanner — the v0.5.0 path used
    non-streaming ``session.get()`` + ``.json()`` with no byte cap. Callers
    treat ``None`` as a fetch failure → coverage gap (empty_corpus), not a
    silent clean scan. NB: ``resp.json()`` is NEVER called — the body is parsed
    via ``json.loads`` on the bounded bytes only.
    """
    payload = _read_bounded(resp, max_bytes)
    if payload is None:
        return None
    try:
        return json.loads(payload.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _http_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    return session


def _cli_preview(root: str = ".") -> int:
    """Tiny preview for ``python -m promptaudit.fetcher <path>``."""
    from .resolver import ResolverError, resolve

    try:
        pkgs = resolve(Path(root))
    except ResolverError as exc:
        print(f"resolver error: {exc}", file=sys.stderr)
        return 2

    results = fetch_all(pkgs)
    ok = sum(1 for r in results if r.status == "ok")
    skipped = sum(1 for r in results if r.status == "skipped")
    errored = sum(1 for r in results if r.status == "error")
    for r in results:
        if r.status == "error":
            print(f"[ERR ] {r.package.ecosystem} {r.package.name}@{r.package.version}: {r.message}", file=sys.stderr)
    print(
        f"fetched: ok={ok} skipped={skipped} errors={errored} (cache={DEFAULT_CACHE_ROOT})",
        file=sys.stderr,
    )
    return 0 if errored == 0 else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_cli_preview(*sys.argv[1:2]))

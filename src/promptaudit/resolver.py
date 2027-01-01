"""Transitive dependency resolver for npm and PyPI projects.

Reads the manifest/lockfile under a project root and returns a flat list of
``ResolvedPackage`` entries representing the full transitive dependency tree.
Preference order per ecosystem:

* npm: ``package-lock.json`` (authoritative, fully resolved tree). Falls back
  to ``package.json`` + live npm registry walk.
* PyPI: ``poetry.lock`` (fully pinned). Falls back to ``requirements.txt``
  pinned entries; for any unpinned tail, walks the PyPI JSON API recursively
  honouring PEP 508 markers via ``packaging``.

A null ``requires_dist`` on PyPI means "no runtime deps" (per the build note in
mvp_plan.md) and is treated as an empty list, not as an error.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import requests
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from . import __version__ as _PA_VERSION

NPM_REGISTRY = "https://registry.npmjs.org"
PYPI_REGISTRY = "https://pypi.org/pypi"
HTTP_TIMEOUT = 15
# Cap per registry-JSON GET (npm/PyPI registry docs). The v0.5.0 path used
# non-streaming ``session.get()`` + ``.json()`` with no byte cap, so a crafted
# multi-MB registry doc (the tool's canonical supply-chain surface — a registry
# GET happens on every ``promptaudit scan .``) OOMed the scanner. Routed
# through the fetcher's ``_read_bounded`` (streaming, chunked) at a few MB so
# an oversized doc is abandoned → coverage gap, not a silent OOM.
MAX_REGISTRY_JSON_BYTES = 4 * 1024 * 1024
# Derive the version from the package __version__ so the UA never freezes
# (it was pinned to "0.1" through v0.1-v0.4, lying to every registry hit) and
# point at the canonical repo (the old "supermario-leo" slug was a dead link).
USER_AGENT = f"promptaudit/{_PA_VERSION} (+https://github.com/SuperMarioYL/promptaudit)"

# Strict npm semver shape (X.Y.Z with optional prerelease/build identifiers).
# Used both to recognise an exact version spec and to validate versions before
# they become cache path components: an attacker-influenced dist-tag such as
# ``../../../../outside/Documents`` must never reach the filesystem.
_NPM_SEMVER_RE = re.compile(
    r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


def _is_valid_npm_version(version: object) -> bool:
    """True iff ``version`` is a safe, strict npm semver string."""
    if not isinstance(version, str) or not version:
        return False
    return bool(_NPM_SEMVER_RE.match(version))


def _is_valid_pypi_version(version: object) -> bool:
    """True iff ``version`` is a safe PEP 440 version string."""
    if not isinstance(version, str) or not version:
        return False
    if version in (".", "..") or any(ch in version for ch in ("/", "\\", "\x00")):
        return False
    try:
        Version(version)
    except Exception:
        return False
    return True


def _is_valid_resolved_version(ecosystem: str, version: object) -> bool:
    if ecosystem == "npm":
        return _is_valid_npm_version(version)
    if ecosystem == "pypi":
        return _is_valid_pypi_version(version)
    return (
        isinstance(version, str)
        and bool(version)
        and version not in (".", "..")
        and not any(ch in version for ch in ("/", "\\", "\x00"))
    )


def _encode_cache_name(name: str) -> str:
    """Encode a package name as one injective, filesystem-safe path component.

    The old ``name.replace("/", "__")`` slug was not injective: ``@a/b__c`` and
    ``@a__b/c`` both mapped to ``@a__b__c``, so the second scoped package reused
    the first's cache dir and was reported scanned-clean. Escaping ``_`` as
    ``_u`` before ``/`` becomes ``__`` is uniquely decodable and leaves ordinary
    names (``@babel/core`` -> ``@babel__core``) unchanged.
    """
    return name.replace("_", "_u").replace("/", "__")


def _record_coverage_gap(
    marker_skipped: list["MarkerSkipped"] | None,
    skipped_seen: set[tuple[str, str]],
    *,
    name: str,
    ecosystem: str,
    marker: str,
    via_path: tuple[str, ...],
) -> None:
    """Append a deduplicated ``MarkerSkipped`` when the caller collects gaps."""
    if marker_skipped is None:
        return
    key = (name, marker)
    if key in skipped_seen:
        return
    skipped_seen.add(key)
    marker_skipped.append(
        MarkerSkipped(
            name=name,
            ecosystem=ecosystem,
            marker=marker,
            via_path=tuple(via_path),
        )
    )


@dataclass(frozen=True)
class ResolvedPackage:
    """A single concrete dependency to scan."""

    name: str
    version: str
    ecosystem: str  # "npm" | "pypi"
    via_path: tuple[str, ...] = field(default_factory=tuple)

    @property
    def cache_key(self) -> str:
        # Filesystem-safe, ecosystem-namespaced. PyPI canonicalises name.
        # Validate every component so a malformed/hostile name or version can
        # never escape cache_root (path traversal), and encode the name
        # injectively so distinct scoped npm packages get distinct dirs.
        ecosystem = self.ecosystem
        if (
            not isinstance(ecosystem, str)
            or not ecosystem
            or ecosystem in (".", "..")
            or any(ch in ecosystem for ch in ("/", "\\", "\x00"))
        ):
            raise ValueError(
                f"unsafe cache path component (ecosystem): {ecosystem!r}"
            )
        if not _is_valid_resolved_version(ecosystem, self.version):
            raise ValueError(
                f"unsafe cache path component (version): {self.version!r}"
            )
        name = self.name
        if (
            not isinstance(name, str)
            or not name
            or name.startswith(("/", "\\"))
            or "\\" in name
            or "\x00" in name
            or ".." in name
            or any(part == "" for part in name.split("/"))
        ):
            raise ValueError(f"unsafe cache path component (name): {name!r}")
        norm = _encode_cache_name(name)
        return f"{ecosystem}/{norm}/{self.version}"


@dataclass(frozen=True)
class MarkerSkipped:
    """A transitive dep dropped because its PEP 508 marker did not apply.

    Surfaced so a dep that IS installed on the project's real runtime target —
    but not on the scanner host — does not vanish silently. Without this a Windows
    dep gated by ``sys_platform=="win32"`` (or an old-Python / extras marker)
    evaluates False on a macOS/Linux CI runner and is never fetched or scanned: a
    silent false-negative on the tool's core surface. The CLI turns these into
    ``UnscannedPackage`` (reason ``marker_skipped:<marker>``) so the coverage gap
    is visible in ``--json``.
    """

    name: str
    ecosystem: str
    marker: str
    via_path: tuple[str, ...] = field(default_factory=tuple)


class ResolverError(RuntimeError):
    """Raised when no supported manifest is found or a manifest is malformed."""


class _PinFailed:
    """Sentinel: a ``~=`` pin's max-satisfying lookup FAILED (network blip /
    non-200 / unparseable / body over the registry-JSON cap / no satisfying
    version).

    Distinct from ``None`` (which ``_pin_from_specifier`` returns for a genuine
    LOOSE spec — ``>=``, ``<``, wildcards, bare names — that SHOULD fall
    through to the PyPI walk's latest-resolution path). A ``_PinFailed`` must NOT
    fall through to latest: that would audit a version outside the pin range
    (e.g. registry LATEST ``2.0.0`` for a ``~=1.4.2`` pin), a false-clean on the
    "audit the version you actually install" promise. The caller (``_walk_pypi``)
    surfaces it as a coverage gap (``UnscannedPackage`` via the
    ``marker_skipped`` plumbing) instead of fetching the version-less
    ``/{name}/json`` latest path.

    Previously ``_resolve_pypi_max_satisfying`` returned ``None`` on a network
    blip, indistinguishable from a loose spec's ``None`` — so a transient
    registry outage silently demoted a ``~=1.4.2`` pin to "audit whatever 2.0.0
    the registry happens to advertise", exactly the wrong version.
    """

    __slots__ = ()


class _NpmRangeUnsatisfiable:
    """Sentinel: an npm range spec matched NO published version (the npm-side
    analog of PyPI's ``_PinFailed``).

    ``_resolve_npm_max_satisfying`` returns this — NOT ``dist-tags.latest`` —
    when ``candidates`` is empty, so the no-lockfile walk surfaces the dep as a
    coverage gap (``range_unsatisfiable:<spec>`` via the ``marker_skipped``
    plumbing) instead of fetching + scanning the registry latest, which is
    necessarily OUTSIDE the range (else it would itself be a candidate).
    Auditing that out-of-range latest is the npm analog of v0.6.0's
    ``fix-tilde-pin-lookup-failure-resolves-latest`` on the PyPI ``~=`` side:
    ``npm install`` against such a registry would fail "No matching version",
    so the tool would audit a version the project cannot even install and, if
    clean, false-pass the CI gate. Distinct from ``None`` (which
    ``_resolve_npm_dist_tag`` returns for a 404/unreachable registry doc —
    surfaced as ``npm_doc_not_found``) so the two coverage-gap reasons stay
    distinguishable.
    """

    __slots__ = ()


class _NpmDepsUnavailable:
    """Sentinel: the per-version npm doc fetch for the dependency walk failed.

    ``_fetch_npm_dependencies`` returns ``{}`` for a package that declares no
    dependencies (or whose ``dependencies`` field is non-dict), but a failed
    registry-doc GET (timeout/5xx/non-200/oversized/unparseable) is a coverage
    failure: returning ``{}`` silently truncated the transitive subtree and let
    the CLI exit 0 with ``unscanned=[]``. The caller surfaces this sentinel as
    ``npm_deps_unavailable:<name>@<version>`` through ``marker_skipped``.
    """

    __slots__ = ()


def resolve(
    project_root: Path,
    *,
    target_python: str | None = None,
    target_platform: str | None = None,
    marker_skipped: list[MarkerSkipped] | None = None,
) -> list[ResolvedPackage]:
    """Resolve a project's transitive dependency tree.

    Probes ``project_root`` for known manifests in priority order and returns
    a de-duplicated, stably ordered list across all detected ecosystems.
    Multiple ecosystems may be present (a polyglot repo); we resolve each.

    ``target_python`` / ``target_platform`` override the environment PEP 508
    markers are evaluated against, so a project whose runtime target differs from
    the scanner host (e.g. auditing a Windows install from a Linux CI runner) can
    be resolved correctly instead of dropping host-inapplicable deps. They default
    to the host interpreter/OS. ``marker_skipped``, if supplied, is appended with a
    ``MarkerSkipped`` for every transitive dep dropped by a non-applicable marker,
    so the CLI can surface the coverage gap as an ``UnscannedPackage`` rather than
    letting the dep vanish silently.
    """
    root = project_root.resolve()
    if not root.exists():
        raise ResolverError(f"project root does not exist: {root}")

    target_env = _build_target_environment(target_python, target_platform)
    seen: dict[tuple[str, str, str], ResolvedPackage] = {}
    found_manifest = False

    npm_lock = root / "package-lock.json"
    npm_pkg = root / "package.json"
    poetry_lock = root / "poetry.lock"
    requirements = root / "requirements.txt"
    pyproject = root / "pyproject.toml"

    if npm_lock.exists():
        found_manifest = True
        for pkg in _resolve_npm_lockfile(npm_lock, marker_skipped=marker_skipped):
            seen.setdefault((pkg.ecosystem, pkg.name, pkg.version), pkg)
    elif npm_pkg.exists():
        found_manifest = True
        for pkg in _resolve_npm_package_json(
            npm_pkg, marker_skipped=marker_skipped
        ):
            seen.setdefault((pkg.ecosystem, pkg.name, pkg.version), pkg)

    if poetry_lock.exists():
        found_manifest = True
        for pkg in _resolve_poetry_lock(
            poetry_lock, marker_skipped=marker_skipped
        ):
            seen.setdefault((pkg.ecosystem, pkg.name, pkg.version), pkg)
    elif requirements.exists():
        found_manifest = True
        for pkg in _resolve_requirements_txt(
            requirements, target_env=target_env, marker_skipped=marker_skipped
        ):
            seen.setdefault((pkg.ecosystem, pkg.name, pkg.version), pkg)
    elif pyproject.exists() and _pyproject_has_project_deps(pyproject):
        found_manifest = True
        for pkg in _resolve_pyproject_project_deps(
            pyproject, target_env=target_env, marker_skipped=marker_skipped
        ):
            seen.setdefault((pkg.ecosystem, pkg.name, pkg.version), pkg)

    if not found_manifest:
        raise ResolverError(
            f"no supported manifest found in {root}: expected one of "
            "package-lock.json, package.json, poetry.lock, requirements.txt, pyproject.toml"
        )

    return sorted(seen.values(), key=lambda p: (p.ecosystem, p.name, p.version))


def _build_target_environment(
    target_python: str | None, target_platform: str | None
) -> dict[str, str] | None:
    """Build a PEP 508 marker environment overriding the host where requested.

    Returns ``None`` when no override is asked for (markers evaluate against the
    host, the historical behaviour). Otherwise starts from the host's default
    environment and overrides the keys implied by ``target_platform`` (one of
    ``windows`` / ``linux`` / ``darwin`` / ``win32`` …) and ``target_python``
    (e.g. ``3.8``), so a cross-platform install can be audited.
    """
    if not target_python and not target_platform:
        return None

    from packaging.markers import default_environment

    env = dict(default_environment())

    if target_platform:
        plat = target_platform.strip().lower()
        sys_platform, platform_system = _platform_aliases(plat)
        if sys_platform:
            env["sys_platform"] = sys_platform
        if platform_system:
            env["platform_system"] = platform_system
        env["os_name"] = "nt" if platform_system == "Windows" else "posix"

    if target_python:
        py = target_python.strip()
        env["python_version"] = ".".join(py.split(".")[:2]) if py else env.get(
            "python_version", ""
        )
        env["python_full_version"] = py

    return env


def _platform_aliases(plat: str) -> tuple[str | None, str | None]:
    """Map a friendly platform name to (sys_platform, platform_system) values."""
    table = {
        "windows": ("win32", "Windows"),
        "win32": ("win32", "Windows"),
        "win": ("win32", "Windows"),
        "linux": ("linux", "Linux"),
        "darwin": ("darwin", "Darwin"),
        "macos": ("darwin", "Darwin"),
        "mac": ("darwin", "Darwin"),
        "osx": ("darwin", "Darwin"),
    }
    return table.get(plat, (plat, plat.capitalize() if plat else None))


# ---------- npm ----------------------------------------------------------------


def _resolve_npm_lockfile(
    lockfile: Path, *, marker_skipped: list[MarkerSkipped] | None = None
) -> Iterable[ResolvedPackage]:
    """Walk an npm v1/v2/v3 package-lock.json.

    Lockfile v2/v3 use the top-level ``packages`` map keyed by node_modules
    path; lockfile v1 uses nested ``dependencies``. We handle both.
    """
    data = _load_json(lockfile)
    lockfile_version = data.get("lockfileVersion", 1)
    if not isinstance(lockfile_version, int) or isinstance(lockfile_version, bool):
        # fix-malformed-manifest-shape-crash: a string ``lockfileVersion``
        # (e.g. ``"3"``) would raise ``TypeError`` on the ``>= 2`` comparison
        # below. npm always writes an integer; anything else is corruption →
        # clean error, not a crash.
        raise ResolverError(
            f"malformed JSON in {lockfile}: 'lockfileVersion' must be an integer"
        )
    root_name = data.get("name", "<root>")

    if "packages" in data and lockfile_version >= 2:
        packages = data["packages"]
        if not isinstance(packages, dict):
            raise ResolverError(
                f"malformed JSON in {lockfile}: 'packages' must be an object"
            )
        yield from _walk_lockfile_v2(
            packages, root_name, marker_skipped=marker_skipped
        )
    elif "dependencies" in data:
        deps = data["dependencies"]
        if not isinstance(deps, dict):
            raise ResolverError(
                f"malformed JSON in {lockfile}: 'dependencies' must be an object"
            )
        yield from _walk_lockfile_v1(
            deps, parent_path=(root_name,), marker_skipped=marker_skipped
        )
    # else: empty lockfile, nothing to yield


def _walk_lockfile_v2(
    packages: dict,
    root_name: str,
    *,
    marker_skipped: list[MarkerSkipped] | None = None,
) -> Iterable[ResolvedPackage]:
    skipped_seen: set[tuple[str, str]] = set()
    for path_key, meta in packages.items():
        if path_key == "":
            # The root project itself; not a dependency.
            continue
        if not path_key.startswith("node_modules/"):
            # In an npm v2/v3 lockfile, workspace / local packages are keyed
            # by their RELATIVE directory path (e.g. "apps/web",
            # "packages/foo"), NOT by a "node_modules/..." path. Such entries
            # carry a `version` (from the workspace's package.json) and no
            # dev/peer/optional flag, so they pass every guard below and would
            # be yielded as ResolvedPackage(name="apps/web", ...). The fetcher
            # then GETs registry.npmjs.org/apps/web/<ver> which 404s,
            # surfacing the workspace as a bogus version_not_found
            # UnscannedPackage with a nonsense package name; under
            # --fail-on-fetch-error this false-fails the CI gate on every
            # workspace monorepo (the dominant modern npm layout) and the
            # bogus name corrupts the terminal/JSON report. Workspace/local
            # packages are not registry-fetchable — skip them. (The v1 walker
            # is unaffected: it walks nested `dependencies`, not path keys.)
            continue
        if not isinstance(meta, dict):
            # fix-malformed-manifest-shape-crash: a non-dict entry value
            # (e.g. "node_modules/foo": "1.0.0") would crash on
            # ``meta.get("dev")`` below. A corrupt lockfile is a clean-error
            # condition, not a crash — name the offending entry.
            raise ResolverError(
                f"malformed JSON in package-lock.json: entry '{path_key}' "
                f"must be an object, got {type(meta).__name__}"
            )
        if meta.get("dev") or meta.get("peer") or meta.get("optional"):
            # v0.1 scope: runtime deps only. devDeps are not pulled at install.
            continue
        version = meta.get("version")
        if not version:
            continue
        # path_key is e.g. "node_modules/foo" or "node_modules/foo/node_modules/bar"
        segments = [seg for seg in path_key.split("node_modules/") if seg]
        name = segments[-1].rstrip("/")
        via_path = (root_name, *(seg.rstrip("/") for seg in segments))
        if not _is_valid_npm_version(version):
            # A lockfile version that is not a safe semver (e.g. contains
            # ``..`` or ``/``) must never become a cache path component; surface
            # it as a per-package coverage gap instead of fetching it.
            _record_coverage_gap(
                marker_skipped,
                skipped_seen,
                name=name,
                ecosystem="npm",
                marker=f"invalid_version:{version}",
                via_path=via_path,
            )
            continue
        yield ResolvedPackage(name=name, version=version, ecosystem="npm", via_path=via_path)


def _walk_lockfile_v1(
    deps: dict,
    parent_path: tuple[str, ...],
    *,
    marker_skipped: list[MarkerSkipped] | None = None,
) -> Iterable[ResolvedPackage]:
    skipped_seen: set[tuple[str, str]] = set()
    for name, meta in deps.items():
        if not isinstance(meta, dict):
            # fix-malformed-manifest-shape-crash: a non-dict entry value
            # (e.g. "foo": "1.0.0") would crash on ``meta.get("dev")`` below.
            # A corrupt lockfile is a clean-error condition, not a crash.
            raise ResolverError(
                f"malformed JSON in package-lock.json: entry '{name}' "
                f"must be an object, got {type(meta).__name__}"
            )
        if meta.get("dev") or meta.get("peer") or meta.get("optional"):
            # v0.1 scope: runtime deps only — mirror _walk_lockfile_v2 so v1
            # and v2 lockfiles share runtime-only semantics (don't resolve,
            # fetch, or scan dev/peer/optional deps that aren't installed at
            # runtime, which could otherwise trip a spurious critical exit-1).
            continue
        version = meta.get("version")
        if version:
            via_path = (*parent_path, name)
            if not _is_valid_npm_version(version):
                _record_coverage_gap(
                    marker_skipped,
                    skipped_seen,
                    name=name,
                    ecosystem="npm",
                    marker=f"invalid_version:{version}",
                    via_path=via_path,
                )
            else:
                yield ResolvedPackage(
                    name=name,
                    version=version,
                    ecosystem="npm",
                    via_path=via_path,
                )
        nested = meta.get("dependencies")
        if isinstance(nested, dict):
            yield from _walk_lockfile_v1(
                nested, (*parent_path, name), marker_skipped=marker_skipped
            )


def _resolve_npm_package_json(
    manifest: Path,
    *,
    marker_skipped: list[MarkerSkipped] | None = None,
) -> Iterable[ResolvedPackage]:
    """No lockfile path: take direct deps from package.json and walk npm registry.

    This is the slow path. Recursion depth is capped to keep the network walk
    bounded; users without a lockfile get a best-effort tree.

    ``marker_skipped``, if supplied, is appended with a ``MarkerSkipped`` for
    every dep that cannot be resolved to a fetchable version: a non-registry
    spec (``non_registry_spec:<spec>``), a range spec with NO satisfying
    published version (``range_unsatisfiable:<spec>``), a 404/unreachable
    registry doc (``npm_doc_not_found``), an invalid version string
    (``invalid_version:<version>``), or a failed dependency-walk doc fetch
    (``npm_deps_unavailable:<name>@<version>``) — so the CLI surfaces the
    coverage gap as an ``UnscannedPackage`` instead of vanishing the dep.
    """
    data = _load_json(manifest)
    root_name = data.get("name", "<root>")
    direct = data.get("dependencies", {}) or {}
    if not direct:
        return
    if not isinstance(direct, dict):
        # fix-malformed-manifest-shape-crash: a truthy non-dict
        # `dependencies` (e.g. a list) would crash on ``direct.items()``
        # below. A malformed manifest is a clean-error condition — the user's
        # file needs fixing, and silently scanning nothing would false-clean.
        raise ResolverError(
            f"malformed JSON in {manifest.name}: 'dependencies' must be an object"
        )

    visited: set[tuple[str, str]] = set()
    skipped_seen: set[tuple[str, str]] = set()
    session = _http_session()
    # BFS so via_path stays shallow. We carry the RAW spec (not a pre-stripped
    # hint) so _resolve_npm_dist_tag can tell an exact version from a range/tag
    # and resolve a range to a real published version instead of fetching a
    # non-version like "1.2" or "1.x" (which 404s and leaves the dep unscanned).
    queue: list[tuple[str, str, tuple[str, ...]]] = [
        (name, spec, (root_name,)) for name, spec in direct.items()
    ]
    max_depth = 6  # bounded to avoid runaway network walks without a lockfile
    while queue:
        name, spec, via = queue.pop(0)
        if not isinstance(spec, str):
            # fix-malformed-manifest-shape-crash: a non-string spec value
            # (e.g. "foo": 42 in a hand-malformed package.json, or the same
            # shape in a crafted registry doc's `dependencies` map) would
            # crash on ``(spec or "").strip()`` in _is_non_registry_spec.
            # Skip the malformed entry — one bad dep value is not worth
            # crashing the whole walk over.
            continue
        if len(via) > max_depth:
            continue
        if _is_non_registry_spec(spec):
            # workspace:/npm:/file:/git+/http(s) deps aren't fetchable from the
            # registry by version — skip rather than 404 on a bogus "version",
            # but record the skipped dep as a coverage gap (like the sibling
            # range_unsatisfiable / npm_doc_not_found branches) so it does not
            # vanish from --json `unscanned`, where --fail-on-fetch-error can
            # gate on it.
            _record_coverage_gap(
                marker_skipped,
                skipped_seen,
                name=name,
                ecosystem="npm",
                marker=f"non_registry_spec:{spec}",
                via_path=(*via, name),
            )
            continue
        version = _resolve_npm_dist_tag(session, name, spec)
        if isinstance(version, _NpmRangeUnsatisfiable):
            # Range spec matched NO published version — do NOT fall back to
            # dist-tags.latest (outside the range). Surface as a coverage gap
            # (range_unsatisfiable:<spec>) so the wrong version is not audited.
            if marker_skipped is not None:
                reason = f"range_unsatisfiable:{spec}"
                skip_key = (name, reason)
                if skip_key not in skipped_seen:
                    skipped_seen.add(skip_key)
                    marker_skipped.append(
                        MarkerSkipped(
                            name=name,
                            ecosystem="npm",
                            marker=reason,
                            via_path=(*via, name),
                        )
                    )
            continue
        if not version:
            # 404/unreachable registry doc (or a dist-tag absent from the doc)
            # — a yanked/unpublished package is itself a supply-chain red flag;
            # surface it as a coverage gap (npm_doc_not_found) rather than
            # vanishing the dep. Mirrors PyPI's _walk_pypi handling of a
            # fetch-time 404 (fix-404-empty-corpus-silent-clean) on the
            # resolve-time range/tag path.
            if marker_skipped is not None:
                skip_key = (name, "npm_doc_not_found")
                if skip_key not in skipped_seen:
                    skipped_seen.add(skip_key)
                    marker_skipped.append(
                        MarkerSkipped(
                            name=name,
                            ecosystem="npm",
                            marker="npm_doc_not_found",
                            via_path=(*via, name),
                        )
                    )
            continue
        if not _is_valid_npm_version(version):
            # Validate BEFORE the (name, version) tuple is hashed / used: a
            # dist-tag or crafted field can be an arbitrary value, and a
            # non-safe-semver string (e.g. `../../../../outside/Documents`)
            # must never become a cache path component or be fetched as a
            # version. Surface it as a per-package coverage gap instead.
            _record_coverage_gap(
                marker_skipped,
                skipped_seen,
                name=name,
                ecosystem="npm",
                marker=f"invalid_version:{version}",
                via_path=(*via, name),
            )
            continue
        if (name, version) in visited:
            continue
        visited.add((name, version))
        yield ResolvedPackage(
            name=name, version=version, ecosystem="npm", via_path=(*via, name)
        )
        sub = _fetch_npm_dependencies(session, name, version)
        if isinstance(sub, _NpmDepsUnavailable):
            # The dependency-walk version-doc fetch failed (timeout/5xx/oversize/
            # unparseable): the transitive subtree is unknown, not empty. Record
            # a coverage gap instead of silently treating the package as
            # dependency-free.
            _record_coverage_gap(
                marker_skipped,
                skipped_seen,
                name=name,
                ecosystem="npm",
                marker=f"npm_deps_unavailable:{name}@{version}",
                via_path=(*via, name),
            )
            continue
        for sub_name, sub_spec in sub.items():
            queue.append((sub_name, sub_spec, (*via, name)))


_EXACT_NPM_VERSION_RE = _NPM_SEMVER_RE
_NON_REGISTRY_PREFIXES = (
    "workspace:",
    "npm:",
    "file:",
    "link:",
    "git+",
    "git:",
    "github:",
    "http://",
    "https://",
    "portal:",
)


def _is_non_registry_spec(spec: str) -> bool:
    """True for specs that name a non-registry source (no version to fetch)."""
    s = (spec or "").strip().lower()
    if not s:
        return False
    if s.startswith(_NON_REGISTRY_PREFIXES):
        return True
    # "user/repo" or "user/repo#ref" GitHub shorthand (no @, has a slash, not scoped).
    if "/" in s and not s.startswith("@") and not s[0].isdigit() and "://" not in s:
        head = s.split("/", 1)[0]
        if head and not head[0] == "^" and not head[0] == "~":
            return True
    return False


def _resolve_npm_dist_tag(session: requests.Session, name: str, spec: str) -> str | None:
    """Resolve an npm spec to a concrete published version.

    * An exact ``x.y.z`` (optionally with prerelease/build) is returned as-is.
    * A dist-tag (``latest``, ``next``, …) or empty spec resolves via the
      registry ``dist-tags`` map.
    * A range (``^1.2.3``, ``~1.2``, ``1.x``, ``>=1.0 <2.0``, …) resolves to the
      highest PUBLISHED version satisfying the range — mirroring the PyPI ``~=``
      max-satisfying lookup — instead of being passed through verbatim as a
      bogus "version" that 404s and leaves the dep unscanned.
    """
    spec = _strip_npm_v_prefix((spec or "").strip())
    if _EXACT_NPM_VERSION_RE.match(spec):
        return spec
    if not spec or spec[0].isalpha():
        # Empty spec or a bare dist-tag word (latest/next/...).
        doc = _get_registry_json(
            session, f"{NPM_REGISTRY}/{name}", MAX_REGISTRY_JSON_BYTES
        )
        if doc is None:
            return None
        tags = doc.get("dist-tags")
        if not isinstance(tags, dict):
            # fix-npm-registry-versions-non-dict-crash (sibling site): a
            # crafted packument with a non-dict ``dist-tags`` (list/int/str)
            # would crash on ``tags.get(...)`` below. Treat it as an unusable
            # doc — return ``None`` (surfaced as ``npm_doc_not_found`` by the
            # no-lockfile walk), mirroring the ``doc is None`` path above.
            return None
        return tags.get(spec or "latest")
    # Anything else is a range/version-ish spec — resolve max-satisfying.
    return _resolve_npm_max_satisfying(session, name, spec)


# npm tolerates a leading "v" on a version, in a plain spec (``v1.3.0``) and
# inside a range (``^v1.2.3``): ``semver.valid('v1.3.0')`` is ``'1.3.0'`` and
# ``npm view left-pad@v1.3.0 version`` / ``npm view left-pad@^v1.0.0 version``
# both resolve against the registry. Normalise it once, before the exact /
# dist-tag / range branches, so every branch sees the same spec. Without this,
# ``v1.3.0`` fell into the dist-tag branch (``spec[0].isalpha()``), the packument
# carries no ``v1.3.0`` tag, and the dependency was dropped as
# ``npm_doc_not_found`` without ever being fetched or scanned; ``^v1.2.3`` was
# silently mis-translated to ``>=0.2.3,<0.3.0`` (the "v" parsed as a version
# part) instead of ``>=1.2.3,<2.0.0``. Only a ``v`` directly followed by a digit
# is stripped, so a genuine dist-tag like ``vnext`` is left alone.
_NPM_V_PREFIX_RE = re.compile(r"^([\^~<>=]*)[vV](?=\d)")


def _strip_npm_v_prefix(spec: str) -> str:
    return _NPM_V_PREFIX_RE.sub(r"\1", spec, count=1)


def _resolve_npm_max_satisfying(
    session: requests.Session, name: str, spec: str
) -> str | None:
    """Highest published npm version satisfying ``spec`` (``None`` if none/unreachable)."""
    doc = _get_registry_json(
        session, f"{NPM_REGISTRY}/{name}", MAX_REGISTRY_JSON_BYTES
    )
    if doc is None:
        return None

    versions_raw = doc.get("versions")
    if not isinstance(versions_raw, dict):
        # fix-npm-registry-versions-non-dict-crash: a crafted / malformed npm
        # packument (the tool's canonical supply-chain surface) with a truthy
        # non-dict ``versions`` field (e.g. ``"versions": ["a","b"]`` or
        # ``"versions": 42``) would reach ``.keys()`` below and raise
        # ``AttributeError`` — crashing the CLI on a routine ``scan .``. The
        # v0.8.0 ``if not versions`` guard only catches a falsy / absent
        # ``versions`` (it is False for a non-empty list, so the non-dict
        # sibling slipped past). Treat a non-dict ``versions`` as the
        # empty-versions coverage gap (the same sentinel returned one line
        # below) — never a crash.
        return _NpmRangeUnsatisfiable()
    versions = list(versions_raw.keys())
    if not versions:
        # An empty `versions` block is the same wrong-version / false-clean
        # class as an empty `candidates` list below: dist-tags.latest is
        # necessarily OUTSIDE the requested range (else it would itself be a
        # candidate), so auditing it scans a version the project cannot even
        # install and false-passes the CI gate. Return the
        # _NpmRangeUnsatisfiable sentinel (NOT dist-tags.latest) so the
        # no-lockfile walk surfaces range_unsatisfiable:<spec> as a coverage
        # gap instead of fetching + scanning the out-of-range latest. The
        # v0.7.0 fix-npm-range-no-match-resolves-latest closed only the
        # empty-candidates path; this empty-versions sibling was missed.
        return _NpmRangeUnsatisfiable()

    matcher = _npm_range_matcher(spec)
    candidates: list[Version] = []
    for ver_str in versions:
        try:
            ver = Version(ver_str)
        except Exception:
            continue
        if ver.is_prerelease:
            # npm excludes prereleases from range resolution unless the range
            # itself pins one; we keep the common (non-prerelease) behaviour.
            continue
        if matcher(ver):
            candidates.append(ver)
    if candidates:
        return str(max(candidates))
    # No published version matched the range — do NOT fall back to
    # dist-tags.latest: that version is necessarily OUTSIDE the range (else it
    # would itself be a candidate), so auditing it would scan a version the
    # project cannot even install and false-pass the CI gate. Return the
    # _NpmRangeUnsatisfiable sentinel (npm analog of PyPI's _PinFailed) so the
    # no-lockfile walk surfaces the dep as a coverage gap
    # (range_unsatisfiable:<spec>) instead of fetching + scanning the wrong
    # version.
    return _NpmRangeUnsatisfiable()


def _npm_range_matcher(spec: str):
    """Compile an npm range spec into a predicate over ``packaging.Version``.

    Supports the common npm range syntax: caret (``^``), tilde (``~``), x-ranges
    (``1.x`` / ``1.2.*``), comparator sets (``>=1.0.0 <2.0.0``), the ``||`` OR of
    several ranges, ``*``/``""`` (any), and exact versions. Translates each into a
    ``packaging.SpecifierSet`` and ORs the alternatives. Falls back to "match
    anything" on an unparseable spec so a weird range never silently drops the dep.
    """
    spec = (spec or "").strip()
    if spec in ("", "*", "x", "X", "latest"):
        return lambda v: True

    alternatives = [alt.strip() for alt in spec.split("||")]
    specifier_sets: list[SpecifierSet] = []
    matched_any = False
    for alt in alternatives:
        try:
            specifier_sets.append(_npm_alt_to_specifierset(alt))
            matched_any = True
        except Exception:
            continue
    if not matched_any:
        return lambda v: True

    def _match(v: Version) -> bool:
        return any(v in ss for ss in specifier_sets)

    return _match


def _npm_alt_to_specifierset(alt: str) -> SpecifierSet:
    """Translate ONE npm range alternative into a packaging SpecifierSet."""
    alt = alt.strip()
    if alt in ("", "*", "x", "X"):
        return SpecifierSet("")

    # Caret: ^1.2.3 -> >=1.2.3,<2.0.0 ; ^0.2.3 -> >=0.2.3,<0.3.0 ;
    # ^0.0.3 -> >=0.0.3,<0.0.4. The upper bound depends on the left-most
    # SPECIFIED component (node-semver's rule): when the patch is missing or a
    # wildcard, ``^0.0`` / ``^0.0.x`` mean ``<0.1.0`` and ``^0.x`` means
    # ``<1.0.0`` — not the ``<0.0.1`` that the explicit-patch rule would give,
    # a band nothing above 0.0.0 satisfies (so the dep was reported as
    # range_unsatisfiable while ``npm install`` picks 0.0.5).
    if alt.startswith("^"):
        body = alt[1:]
        major, minor, patch = _npm_version_parts(body)
        segs = [s for s in body.replace("-", ".").split(".") if s != ""]
        minor_known = len(segs) >= 2 and segs[1].isdigit()
        patch_known = len(segs) >= 3 and segs[2].isdigit()
        lower = f"{major}.{minor}.{patch}"
        if major > 0:
            upper = f"{major + 1}.0.0"
        elif not minor_known:
            upper = "1.0.0"
        elif not patch_known:
            upper = "0.1.0" if minor == 0 else f"0.{minor + 1}.0"
        elif minor > 0:
            upper = f"0.{minor + 1}.0"
        else:
            upper = f"0.0.{patch + 1}"
        return SpecifierSet(f">={lower},<{upper}")

    # Tilde: ~1.2.3 -> >=1.2.3,<1.3.0 ; ~1.2 -> >=1.2.0,<1.3.0 ; ~1 -> >=1.0.0,<2.0.0
    if alt.startswith("~"):
        body = alt[1:]
        major, minor, patch = _npm_version_parts(body)
        explicit = [p for p in body.replace("-", ".").split(".") if p != ""]
        lower = f"{major}.{minor}.{patch}"
        if len(explicit) >= 2:
            upper = f"{major}.{minor + 1}.0"
        else:
            upper = f"{major + 1}.0.0"
        return SpecifierSet(f">={lower},<{upper}")

    # Comparator set: ">=1.0.0 <2.0.0" (space-separated AND).
    if any(op in alt for op in (">", "<", "=")):
        parts = [p for p in alt.split() if p]
        translated = []
        for p in parts:
            p = p.strip()
            if p.startswith(("<=", ">=", "<", ">", "==", "=")):
                if p.startswith("="):
                    p = "==" + p.lstrip("=")
                translated.append(p)
        if translated:
            return SpecifierSet(",".join(translated))

    # X-range: 1.x / 1.2.x / 1.* / 1.2.* — translate to a >=,< band.
    if "x" in alt.lower() or "*" in alt:
        norm = alt.lower().replace("*", "x")
        segs = norm.split(".")
        if segs and segs[0] not in ("x", ""):
            major = int(segs[0])
            if len(segs) >= 2 and segs[1] not in ("x", ""):
                minor = int(segs[1])
                return SpecifierSet(f">={major}.{minor}.0,<{major}.{minor + 1}.0")
            return SpecifierSet(f">={major}.0.0,<{major + 1}.0.0")
        return SpecifierSet("")  # leading x -> any

    # Bare partial version: "1" -> >=1.0.0,<2.0.0 ; "1.2" -> >=1.2.0,<1.3.0.
    segs = [s for s in alt.replace("-", ".").split(".") if s != ""]
    if segs and all(s.isdigit() for s in segs[:3]):
        major, minor, patch = _npm_version_parts(alt)
        if len(segs) == 1:
            return SpecifierSet(f">={major}.0.0,<{major + 1}.0.0")
        if len(segs) == 2:
            return SpecifierSet(f">={major}.{minor}.0,<{major}.{minor + 1}.0")
        return SpecifierSet(f"=={major}.{minor}.{patch}")

    # Unknown shape — let packaging try, else raise to the OR-fallback.
    return SpecifierSet(f"=={alt}")


def _npm_version_parts(body: str) -> tuple[int, int, int]:
    """Parse the leading major.minor.patch ints from a (partial) version body."""
    core = body.split("+", 1)[0].split("-", 1)[0]
    nums = core.split(".")
    major = int(nums[0]) if len(nums) >= 1 and nums[0].isdigit() else 0
    minor = int(nums[1]) if len(nums) >= 2 and nums[1].isdigit() else 0
    patch = int(nums[2]) if len(nums) >= 3 and nums[2].isdigit() else 0
    return major, minor, patch


def _fetch_npm_dependencies(
    session: requests.Session, name: str, version: str
) -> "dict[str, str] | _NpmDepsUnavailable":
    doc = _get_registry_json(
        session, f"{NPM_REGISTRY}/{name}/{version}", MAX_REGISTRY_JSON_BYTES
    )
    if doc is None:
        # The doc is unavailable (timeout/5xx/oversize/unparseable), NOT a
        # package with no dependencies: signal the caller so it records an
        # ``npm_deps_unavailable:<name>@<version>`` coverage gap instead of
        # silently dropping the transitive subtree.
        return _NpmDepsUnavailable()
    deps = doc.get("dependencies")
    if not isinstance(deps, dict):
        # fix-registry-nondict-dependencies-and-info (sibling site): a crafted /
        # malformed npm packument (the tool's canonical supply-chain surface)
        # with a truthy non-dict `dependencies` (list/int/str) would reach
        # `.items()` in the caller `_resolve_npm_package_json` and raise
        # AttributeError, crashing the CLI on a routine `scan .` of a no-lockfile
        # npm project. The v0.9.0 fix-npm-registry-versions-non-dict-crash
        # guarded `versions`/`dist-tags`/`releases` but missed this site. Treat a
        # non-dict `dependencies` as "no transitive deps" (the same empty path the
        # falsy guard above returns) — never a crash.
        return {}
    return deps


# ---------- PyPI ---------------------------------------------------------------


def _resolve_poetry_lock(
    lockfile: Path, *, marker_skipped: list[MarkerSkipped] | None = None
) -> Iterable[ResolvedPackage]:
    """Parse poetry.lock (TOML, stdlib tomllib in 3.11+)."""
    import tomllib  # stdlib in 3.11+

    skipped_seen: set[tuple[str, str]] = set()

    try:
        with lockfile.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        # fix-manifest-read-decode-parse-crash: an invalid-TOML poetry.lock
        # (corrupt file, bad merge) must hit the clean-error contract, not
        # crash the CLI with a raw TOMLDecodeError traceback.
        raise ResolverError(f"malformed TOML in {lockfile.name}: {exc}") from exc
    except OSError as exc:
        raise ResolverError(f"unreadable {lockfile.name}: {exc}") from exc
    packages = data.get("package", [])
    if not isinstance(packages, list):
        # fix-malformed-manifest-shape-crash: a non-list `package` value would
        # crash on ``entry.get(...)`` below (iterating a string yields its
        # characters). Clean error, not a crash.
        raise ResolverError(
            f"malformed TOML in {lockfile.name}: 'package' must be a list"
        )
    for entry in packages:
        if not isinstance(entry, dict):
            raise ResolverError(
                f"malformed TOML in {lockfile.name}: 'package' entries must "
                f"be tables, got {type(entry).__name__}"
            )
        if entry.get("category") == "dev":
            # poetry < 1.5 marked dev deps with category; newer uses groups.
            continue
        groups = entry.get("groups") or []
        if not isinstance(groups, list):
            # fix-poetry-lock-entry-shape-crash: the ``or []`` guard only catches
            # a falsy value, so a truthy non-list ``groups`` (e.g. ``groups = 42``)
            # reached the membership test below and raised
            # ``TypeError: argument of type 'int' is not iterable``. A corrupt
            # lockfile is a clean-error condition, not a crash.
            raise ResolverError(
                f"malformed TOML in {lockfile.name}: 'groups' for package "
                f"{entry.get('name')!r} must be a list, got {type(groups).__name__}"
            )
        if "dev" in groups:
            continue
        name = entry.get("name")
        version = entry.get("version")
        if not name or not version:
            continue
        if not isinstance(name, str):
            # fix-poetry-lock-entry-shape-crash: the truthiness check above only
            # rejects a falsy name, so a truthy non-string ``name`` (e.g.
            # ``name = ["requests"]``) reached ``canonicalize_name`` and raised
            # ``AttributeError: 'list' object has no attribute 'lower'``.
            raise ResolverError(
                f"malformed TOML in {lockfile.name}: 'name' must be a string, "
                f"got {type(name).__name__}"
            )
        canonical = canonicalize_name(name)
        if not _is_valid_pypi_version(version):
            _record_coverage_gap(
                marker_skipped,
                skipped_seen,
                name=canonical,
                ecosystem="pypi",
                marker=f"invalid_version:{version}",
                via_path=("<root>", canonical),
            )
            continue
        yield ResolvedPackage(
            name=canonical,
            version=str(version),
            ecosystem="pypi",
            via_path=("<root>", canonical),
        )


_REQUIREMENTS_INCLUDE_OPTS = {
    "-r": "requirements",
    "--requirement": "requirements",
    "--requirements": "requirements",
    "-c": "constraints",
    "--constraint": "constraints",
    "--constraints": "constraints",
}


def _requirements_include_path(
    line: str, base_dir: Path
) -> tuple[Path, str] | None:
    """If ``line`` is a ``-r``/``--requirements`` (or ``-c``/``--constraints``)
    include directive, return ``(resolved_path, kind)``; else ``None``.

    ``kind`` is ``"requirements"`` (a real dep include — pip installs the
    listed deps, so we recurse and scan them) or ``"constraints"`` (pip does
    NOT install constraint files as deps — they only bound versions, so
    recursing them would scan packages the project does not depend on; we
    surface them as a coverage marker instead). Supports both the
    ``-r base.txt`` (space) and ``--requirements=base.txt`` (equals) forms;
    the path resolves relative to ``base_dir`` (the current file's directory)
    the way pip resolves includes.
    """
    tokens = line.split()
    if not tokens:
        return None
    head = tokens[0]
    # Equals form: ``--requirements=base.txt``.
    if "=" in head:
        key, _, val = head.partition("=")
        kind = _REQUIREMENTS_INCLUDE_OPTS.get(key)
        if kind and val:
            return (base_dir / val).resolve(), kind
        return None
    kind = _REQUIREMENTS_INCLUDE_OPTS.get(head)
    if not kind:
        # Attached short-option form: pip's getopt-style short options take the
        # value glued to the flag (``-rbase.txt`` / ``-cbase.txt``). Without
        # this, the helper returned None, the include was then skipped as a
        # ``-`` directive below, and every dep in the included file vanished
        # from packages/missing/marker_skipped — a silent partial-tree clean.
        if head[:2] in ("-r", "-c") and len(head) > 2:
            return (base_dir / head[2:]).resolve(), _REQUIREMENTS_INCLUDE_OPTS[head[:2]]
        return None
    # Space form: ``-r base.txt`` (the path is the next token).
    if len(tokens) >= 2 and tokens[1]:
        return (base_dir / tokens[1]).resolve(), kind
    return None


def _collect_requirements_deps(
    req_file: Path,
    session: requests.Session,
    *,
    direct: list[tuple[str, "str | None | _PinFailed"]],
    marker_skipped: list[MarkerSkipped] | None,
    visited: set[Path],
    skipped_seen: set[tuple[str, str]],
    target_env: dict[str, str] | None = None,
) -> None:
    """Parse pinned entries from ``req_file`` into ``direct``, recursing into
    ``-r``/``--requirements`` include files so the included deps are scanned.

    fix-requirements-r-include-silent-drop: the v0.8.0 parse loop skipped
    every line starting with ``-``, so a hand-maintained ``requirements.txt``
    doing ``-r base.txt`` (the common pip-tools / multi-env pattern) silently
    dropped every dep listed in ``base.txt`` from ``packages``,
    ``packages_with_coverage``'s ``missing``, and ``marker_skipped`` — a
    silent partial-tree false-clean (exit 0 if the top-level deps happen to
    be clean). ``-r``/``--requirements`` targets are recursed (pip installs
    them as real deps); ``visited`` (resolved paths) bounds include cycles
    (``-r a.txt`` inside ``a.txt``). ``-c``/``--constraints`` includes and any
    missing ``-r`` target are surfaced as a coverage marker
    (``<kind>_include_not_resolved:<file>``) rather than recursed: pip does
    not install constraints as deps (recursing them would scan non-deps), and a
    missing include can't be scanned. Joining backslash-continued lines and
    stripping inline ``--hash`` options happens BEFORE ``Requirement(line)``
    parses the PEP 508 name@spec (the v0.7.0 fix-requirements-hashes-silent-drop
    plumbing), so the canonical pip-compile / ``--require-hashes`` pinned
    format still parses.

    fix-requirements-direct-marker-ignored: each parsed requirement's PEP 508
    marker is evaluated against ``target_env`` (the host by default) and a
    non-applicable direct dep is recorded as a coverage gap instead of being
    resolved — pip does not install it, so auditing it would report on a package
    the project never installs (and would make ``--target-platform`` a no-op for
    direct deps).
    """
    real = req_file.resolve()
    if real in visited:
        return
    visited.add(real)
    base_dir = real.parent
    try:
        # ``utf-8-sig`` strips a leading UTF-8 BOM the way pip's auto_decode
        # does; plain ``utf-8`` left the BOM glued to the first line, so the
        # first pinned dep failed ``Requirement()`` and was silently dropped.
        raw_text = req_file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        # fix-manifest-read-decode-parse-crash: an unreadable (permissions) or
        # undecodable (binary bytes) requirements file must hit the clean-error
        # contract, not crash the CLI with a raw PermissionError /
        # UnicodeDecodeError traceback.
        raise ResolverError(
            f"malformed requirements file {req_file}: unreadable or not valid "
            f"UTF-8: {exc}"
        ) from exc
    for raw in _join_continued_lines(raw_text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        inc = _requirements_include_path(line, base_dir)
        if inc is not None:
            inc_path, kind = inc
            if kind == "requirements" and inc_path.exists():
                _collect_requirements_deps(
                    inc_path,
                    session,
                    direct=direct,
                    marker_skipped=marker_skipped,
                    visited=visited,
                    skipped_seen=skipped_seen,
                    target_env=target_env,
                )
            elif marker_skipped is not None:
                # A constraints include (not a dep — recursing would scan
                # packages the project does not depend on) OR a missing
                # ``-r`` target (nothing to recurse into). Surface it as a
                # coverage gap instead of silently dropping the directive.
                reason = (
                    "constraints_include_not_resolved"
                    if kind == "constraints"
                    else "requirements_include_not_resolved"
                )
                marker = f"{reason}:{inc_path.name}"
                key = (inc_path.name, marker)
                if key not in skipped_seen:
                    skipped_seen.add(key)
                    marker_skipped.append(
                        MarkerSkipped(
                            name=inc_path.name,
                            ecosystem="pypi",
                            marker=marker,
                            via_path=("<root>",),
                        )
                    )
            continue
        if line.startswith("-"):
            # Other ``--`` config directives (``--index-url``) and editable /
            # local specs (``-e .``) are not fetchable from PyPI by version.
            continue
        # Strip inline comments and environment markers handled by Requirement.
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        # Strip per-requirement pip options (``--no-binary :all:``,
        # ``--only-binary=...``, ``--prefer-binary``, ``--pre``,
        # ``--require-hashes``, ``--hash``, ``--global-option``,
        # ``--config-settings``) so the PEP 508 name@spec parses. These tokens
        # are valid pip requirement-file options but not PEP 508, so leaving
        # them made ``Requirement(line)`` raise and the whole line vanish.
        line = _strip_pip_options(line)
        if not line:
            continue
        first_token = line.split()[0]
        if _is_non_registry_requirement(line):
            # A bare direct URL or local wheel/sdist path is a valid pip
            # requirement but not a registry name@version — record it as a
            # coverage gap instead of silently dropping the line.
            _record_coverage_gap(
                marker_skipped,
                skipped_seen,
                name=first_token,
                ecosystem="pypi",
                marker=f"requirement_non_registry:{line}",
                via_path=("<root>", first_token),
            )
            continue
        try:
            req = Requirement(line)
        except Exception:
            # An unparseable non-directive line is a coverage gap, not a silent
            # drop: a requirements.txt containing only malformed lines must not
            # exit 0 with "no dependencies resolved — nothing to scan".
            _record_coverage_gap(
                marker_skipped,
                skipped_seen,
                name=first_token,
                ecosystem="pypi",
                marker=f"requirement_unparsed:{line}",
                via_path=("<root>", first_token),
            )
            continue
        if req.url:
            # PEP 508 direct reference (``name @ https://.../foo.whl``) names a
            # non-registry source; auditing the registry latest instead would
            # scan a package the project never installs. Surface as a gap.
            _record_coverage_gap(
                marker_skipped,
                skipped_seen,
                name=first_token,
                ecosystem="pypi",
                marker=f"requirement_non_registry:{line}",
                via_path=("<root>", first_token),
            )
            continue
        dep_name = canonicalize_name(req.name)
        if req.marker and not _marker_applies(req.marker, target_env):
            # fix-requirements-direct-marker-ignored: pip does NOT install a
            # requirement whose PEP 508 marker does not match the environment
            # (verified: `pip install --dry-run -r req.txt` prints "Ignoring
            # <name>: markers '...' don't match your environment"), so resolving
            # and fetching it audits a version the project never installs — a
            # false-positive surface (a critical hit there would false-fail CI)
            # and a no-op ``--target-platform`` for direct deps. Record it as a
            # coverage gap, mirroring the transitive marker gate in _walk_pypi.
            if marker_skipped is not None:
                skip_key = (dep_name, str(req.marker))
                if skip_key not in skipped_seen:
                    skipped_seen.add(skip_key)
                    marker_skipped.append(
                        MarkerSkipped(
                            name=dep_name,
                            ecosystem="pypi",
                            marker=str(req.marker),
                            via_path=("<root>", dep_name),
                        )
                    )
            continue
        direct.append((dep_name, _pin_from_specifier(req, session)))


def _resolve_requirements_txt(
    req_file: Path,
    *,
    target_env: dict[str, str] | None = None,
    marker_skipped: list[MarkerSkipped] | None = None,
) -> Iterable[ResolvedPackage]:
    """Parse pinned ``requirements.txt`` entries and walk PyPI transitively.

    ``name==version`` and ``name===version`` are exact pins (returned as-is).
    ``name~=version`` is a compatible-release pin resolved to the highest PyPI
    release satisfying the full specifier (so we audit the version a real
    install picks, not the registry latest). Anything looser (``>=``, ``<``,
    ranges, wildcards, bare names) is left unpinned and sent through the PyPI
    walk to resolve to the latest release.

    ``-r``/``--requirements`` include directives are recursed (with a cycle
    guard) so an included file's deps are scanned, not silently dropped — see
    ``_collect_requirements_deps`` (fix-requirements-r-include-silent-drop).
    """
    session = _http_session()
    direct: list[tuple[str, "str | None | _PinFailed"]] = []
    _collect_requirements_deps(
        req_file,
        session,
        direct=direct,
        marker_skipped=marker_skipped,
        visited=set(),
        skipped_seen=set(),
        target_env=target_env,
    )
    yield from _walk_pypi(
        direct,
        root_name="<root>",
        session=session,
        target_env=target_env,
        marker_skipped=marker_skipped,
    )


def _join_continued_lines(text: str) -> str:
    """Join physical lines ending in a trailing ``\\`` into one logical line.

    pip splits a requirements file this way: a line whose last non-space
    character is ``\\`` continues onto the next physical line. ``pip-compile``
    / ``pip install --generate-hashes`` emits one requirement per logical
    line with its ``--hash`` options spread across several continued physical
    lines; without reassembly the first physical line (``name==1.0.0 \\``)
    still carries the dangling ``\\`` and breaks ``Requirement(line)``.
    """
    out: list[str] = []
    buf = ""
    for ln in text.splitlines():
        stripped = ln.rstrip()
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
        else:
            buf += ln
            out.append(buf)
            buf = ""
    if buf:
        out.append(buf)
    return "\n".join(out)


_REQUIREMENT_VALUE_OPTS = frozenset(
    {
        "--hash",
        "--no-binary",
        "--only-binary",
        "--global-option",
        "--config-settings",
    }
)
_REQUIREMENT_FLAG_OPTS = frozenset(
    {"--prefer-binary", "--pre", "--require-hashes"}
)
_NON_REGISTRY_REQUIREMENT_PREFIXES = (
    "http://",
    "https://",
    "file://",
    "git+",
    "hg+",
    "svn+",
    "bzr+",
)
_ARCHIVE_SUFFIXES = (".whl", ".tar.gz", ".zip", ".tar.bz2", ".tar.xz", ".tgz")


def _strip_pip_options(line: str) -> str:
    """Remove pip per-requirement options from a requirements line.

    Handles the value-taking options (``--hash``, ``--no-binary``,
    ``--only-binary``, ``--global-option``, ``--config-settings``) in both
    ``--opt=value`` and ``--opt value`` forms plus the boolean flags
    (``--prefer-binary``, ``--pre``, ``--require-hashes``). None of these are
    valid PEP 508, so leaving them made ``Requirement(line)`` raise
    ``InvalidRequirement`` and the dep vanished silently.
    """
    out: list[str] = []
    skip_next = False
    for tok in line.split():
        if skip_next:
            skip_next = False
            continue
        if tok in _REQUIREMENT_VALUE_OPTS:
            # Space form: the NEXT token is the option's value.
            skip_next = True
            continue
        if tok in _REQUIREMENT_FLAG_OPTS:
            continue
        opt_name, sep, _ = tok.partition("=")
        if sep and (opt_name in _REQUIREMENT_VALUE_OPTS or opt_name in _REQUIREMENT_FLAG_OPTS):
            # Equals form: the value is on the same token.
            continue
        out.append(tok)
    return " ".join(out)


def _is_non_registry_requirement(line: str) -> bool:
    """True for a bare direct URL or local wheel/sdist path requirement line."""
    stripped = line.strip()
    if not stripped:
        return False
    if stripped.lower().startswith(_NON_REGISTRY_REQUIREMENT_PREFIXES):
        return True
    first = stripped.split()[0]
    if first.startswith(("./", "../", "/", "~", "\\")) or "\\" in first:
        return True
    if first.lower().endswith(_ARCHIVE_SUFFIXES):
        return True
    return False


def _pyproject_has_project_deps(pyproject: Path) -> bool:
    import tomllib

    try:
        with pyproject.open("rb") as fh:
            data = tomllib.load(fh)
    except Exception:
        return False
    project = data.get("project")
    if not isinstance(project, dict):
        # fix-malformed-manifest-shape-crash: a non-dict [project] table would
        # crash on ``.get("dependencies")`` below; a pyproject without a valid
        # [project] table simply has no project deps to probe.
        return False
    return bool(project.get("dependencies"))


def _resolve_pyproject_project_deps(
    pyproject: Path,
    *,
    target_env: dict[str, str] | None = None,
    marker_skipped: list[MarkerSkipped] | None = None,
) -> Iterable[ResolvedPackage]:
    import tomllib

    with pyproject.open("rb") as fh:
        data = tomllib.load(fh)
    project = data.get("project")
    if not isinstance(project, dict):
        # Unreachable via resolve() (the _pyproject_has_project_deps probe
        # rejects a non-dict [project] first) — kept as a defensive guard.
        project = {}
    deps = project.get("dependencies") or []
    if not isinstance(deps, list):
        # fix-nonlist-dep-collection-per-char-explosion: a string-valued
        # `[project] dependencies` (e.g. `dependencies = "requests"`) would be
        # iterated CHARACTER BY CHARACTER below — every letter parses as a
        # valid PEP 508 bare-name requirement, so each character became a
        # bogus dep that was resolved, fetched, and scanned. A malformed LOCAL
        # manifest is a loud clean-error condition, not a silent wrong tree.
        raise ResolverError(
            f"malformed TOML in {pyproject.name}: [project] dependencies must "
            f"be a list, got {type(deps).__name__}"
        )
    session = _http_session()
    direct: list[tuple[str, "str | None | _PinFailed"]] = []
    skipped_seen: set[tuple[str, str]] = set()
    for raw in deps:
        try:
            req = Requirement(raw)
        except Exception:
            continue
        dep_name = canonicalize_name(req.name)
        if req.marker and not _marker_applies(req.marker, target_env):
            # fix-requirements-direct-marker-ignored: the pyproject sibling of
            # the requirements.txt site above — a direct dep whose marker does
            # not match the target environment is not installed by pip, so it is
            # surfaced as a coverage gap instead of being resolved and scanned.
            if marker_skipped is not None:
                skip_key = (dep_name, str(req.marker))
                if skip_key not in skipped_seen:
                    skipped_seen.add(skip_key)
                    marker_skipped.append(
                        MarkerSkipped(
                            name=dep_name,
                            ecosystem="pypi",
                            marker=str(req.marker),
                            via_path=("<root>", dep_name),
                        )
                    )
            continue
        direct.append((dep_name, _pin_from_specifier(req, session)))
    yield from _walk_pypi(
        direct,
        root_name="<root>",
        session=session,
        target_env=target_env,
        marker_skipped=marker_skipped,
    )


def _pin_from_specifier(
    req: Requirement, session: requests.Session | None = None
) -> "str | None | _PinFailed":
    """Return a concrete version for an exact (``==``/``===``) or compatible-
    release (``~=``) pin; ``None`` for anything looser; ``_PinFailed`` if a
    ``~=`` pin's max-satisfying lookup failed.

    For ``==``/``===`` the specifier already names the version. For ``~=`` (e.g.
    ``~=1.4.2`` means ``>=1.4.2, ==1.4.*``) we resolve the highest version from
    the PyPI releases list that satisfies the FULL specifier — so we audit the
    version a real ``pip install`` would resolve to, not the registry latest,
    which may fall outside the compatible range (e.g. ``2.0.0`` for ``~=1.4.2``).
    Looser specifiers (``>=``, ``<``, ranges, wildcards, bare names) return
    ``None`` and fall through to the PyPI walk's latest-resolution path. A
    ``~=`` pin whose lookup failed returns ``_PinFailed`` so ``_walk_pypi``
    surfaces it as a coverage gap instead of falling through to latest.
    """
    has_tilde = False
    has_prefix_match = False
    for spec in req.specifier:
        if spec.operator in ("==", "==="):
            if "*" in spec.version:
                # PEP 440 prefix match (``==1.2.*``) is a RANGE, not a version.
                # Returning the literal "1.2.*" made the walk GET
                # ``/pypi/<name>/1.2.*/json``, which 404s, so a legal pin became
                # a ``pypi_release_not_found`` coverage gap and the version pip
                # would actually install was never audited.
                has_prefix_match = True
                continue
            return spec.version
        if spec.operator == "~=":
            has_tilde = True
    if (has_tilde or has_prefix_match) and session is not None:
        return _resolve_pypi_max_satisfying(session, req.name, req.specifier)
    return None


def _resolve_pypi_max_satisfying(
    session: requests.Session, name: str, specifier: SpecifierSet
) -> "str | _PinFailed":
    """Highest PyPI release version satisfying ``specifier``; ``_PinFailed`` on
    failure (fetch error / over-cap / no satisfying version).

    Mirrors what ``pip install`` picks for a ``~=`` / range specifier: the newest
    non-prerelease release inside the constraint. Used so the scanner audits the
    version a real install resolves to, instead of the registry latest (which
    may violate the specifier — the core "audit the version you actually
    install" promise).

    Returns ``_PinFailed`` (NOT ``None``) when the lookup fails — a network blip
    / non-200 / over-cap body / no satisfying version. Previously these all
    returned ``None``, indistinguishable from a loose spec's ``None``, so a
    ``~=1.4.2`` pin on a transient registry outage silently demoted to "audit
    the registry LATEST 2.0.0" (outside the ``~=1.4.2`` range). The
    ``_PinFailed`` sentinel lets ``_walk_pypi`` surface the dep as a coverage
    gap (UnscannedPackage) instead of falling through to the latest path.
    """
    doc = _get_registry_json(
        session, f"{PYPI_REGISTRY}/{name}/json", MAX_REGISTRY_JSON_BYTES
    )
    if doc is None:
        return _PinFailed()

    releases = doc.get("releases")
    if not isinstance(releases, dict):
        # fix-npm-registry-versions-non-dict-crash (sibling site): a crafted
        # PyPI doc with a non-dict ``releases`` (e.g. ``"releases": 42``) would
        # crash on ``for ver_str in releases`` (non-iterable) below, or
        # mis-resolve a list/str as version tags. Treat it as the
        # ``_PinFailed`` coverage gap (mirrors the ``doc is None`` path above).
        return _PinFailed()
    candidates: list[Version] = []
    for ver_str in releases:
        try:
            ver = Version(ver_str)
        except Exception:  # invalid / non-pep440 release tag
            continue
        # SpecifierSet.__contains__ excludes prereleases unless the specifier
        # itself references one — matching pip's default resolution.
        if ver in specifier:
            candidates.append(ver)
    if not candidates:
        # The ~= pin is unresolvable against the published releases — a coverage
        # gap (the pin names a version range nothing satisfies), NOT a licence
        # to audit the registry latest outside the range.
        return _PinFailed()
    return str(max(candidates))


def _walk_pypi(
    direct: list[tuple[str, "str | None | _PinFailed"]],
    root_name: str,
    *,
    session: requests.Session | None = None,
    target_env: dict[str, str] | None = None,
    marker_skipped: list[MarkerSkipped] | None = None,
) -> Iterable[ResolvedPackage]:
    if session is None:
        session = _http_session()
    visited: set[tuple[str, str]] = set()
    skipped_seen: set[tuple[str, str]] = set()
    queue: list[tuple[str, "str | None | _PinFailed", tuple[str, ...]]] = [
        (name, version, (root_name,)) for name, version in direct
    ]
    max_depth = 8
    while queue:
        name, version, via = queue.pop(0)
        if len(via) > max_depth:
            continue
        # fix-tilde-pin-lookup-failure-resolves-latest: a ``~=`` pin whose
        # max-satisfying lookup FAILED (``_PinFailed``) must NOT fall through
        # to the version-less ``/{name}/json`` latest path — that would audit
        # the registry LATEST (e.g. 2.0.0), a version outside the ``~=1.4.2``
        # range, a false-clean on the "audit the version you actually install"
        # promise. Surface it as a coverage gap (UnscannedPackage via the
        # marker_skipped plumbing) instead. Genuine ``None`` (loose spec)
        # still falls through to the latest path below — preserved.
        if isinstance(version, _PinFailed):
            if marker_skipped is not None:
                skip_key = (name, "pin_failed")
                if skip_key not in skipped_seen:
                    skipped_seen.add(skip_key)
                    marker_skipped.append(
                        MarkerSkipped(
                            name=name,
                            ecosystem="pypi",
                            marker="pin_failed",
                            via_path=(*via, name),
                        )
                    )
            continue
        info = _fetch_pypi_release(session, name, version)
        resolved_version = (info.get("version") or version) if info is not None else None
        if info is None or not resolved_version:
            # fix-pypi-walk-404-silent-drop: a 404 / over-cap / unparseable
            # release-doc fetch (info is None) — or a reachable but malformed
            # doc with no ``version`` field (not resolved_version) — must NOT
            # vanish from BOTH ``packages`` and ``marker_skipped`` before the
            # ``yield`` below. A directly-pinned (``foo==1.0.0``) or
            # transitively-required PyPI dep whose version was yanked /
            # unpublished / hit a transient registry blip is itself a
            # supply-chain red flag, and silently dropping it (the v0.8.0
            # ``if info is None: continue``) leaves zero findings AND zero
            # unscanned signal — exit 0 clean. This is the PyPI-side analog
            # of v0.7.0's ``fix-npm-no-lockfile-404-silent-drop`` (which
            # closed the npm no-lockfile resolve-time 404 path but missed
            # this sibling): the npm walk yields the parent BEFORE its
            # dependency fetch, so a 404 there is caught downstream, whereas
            # the PyPI walk 404-checks and ``continue``s BEFORE yielding, so
            # nothing downstream catches it. Surface it as a coverage gap
            # (``pypi_release_not_found`` via the existing marker_skipped /
            # skipped_seen plumbing) so the CLI reports an UnscannedPackage
            # instead of exiting 0 clean — mirrors the ``_PinFailed`` handling
            # above. The ``not resolved_version`` branch is covered by the same
            # marker (a malformed doc with no ``version``).
            if marker_skipped is not None:
                skip_key = (name, "pypi_release_not_found")
                if skip_key not in skipped_seen:
                    skipped_seen.add(skip_key)
                    marker_skipped.append(
                        MarkerSkipped(
                            name=name,
                            ecosystem="pypi",
                            marker="pypi_release_not_found",
                            via_path=(*via, name),
                        )
                    )
            continue
        if not _is_valid_pypi_version(resolved_version):
            # A malformed release doc's ``version`` (e.g. containing ``/`` or
            # ``..``) must never become a cache path component; surface it as a
            # per-package coverage gap instead of fetching it.
            _record_coverage_gap(
                marker_skipped,
                skipped_seen,
                name=name,
                ecosystem="pypi",
                marker=f"invalid_version:{resolved_version}",
                via_path=(*via, name),
            )
            continue
        key = (name, resolved_version)
        if key in visited:
            continue
        visited.add(key)
        yield ResolvedPackage(
            name=name,
            version=resolved_version,
            ecosystem="pypi",
            via_path=(*via, name),
        )
        # PEP 508: requires_dist is null when the package declares no deps —
        # this is "no deps", not an error (build_notes).
        requires_dist = info.get("requires_dist") or []
        if not isinstance(requires_dist, list):
            # fix-nonlist-dep-collection-per-char-explosion: a crafted/
            # malformed release doc whose `requires_dist` is a STRING (e.g.
            # "requests") would be iterated CHARACTER BY CHARACTER below —
            # every letter parses as a valid PEP 508 bare-name requirement,
            # so each character became a bogus dep that was resolved, fetched,
            # and scanned (a registry GET per character, garbage report rows).
            # Degrade to "no transitive children" — the same treatment v0.10.0
            # gives a non-dict npm `dependencies`; the parent stays resolved
            # and scanned.
            requires_dist = []
        for raw in requires_dist:
            try:
                req = Requirement(raw)
            except Exception:
                continue
            sub_name = canonicalize_name(req.name)
            if req.marker and not _marker_applies(req.marker, target_env):
                # The dep is skipped on this (host or target) environment, but it
                # IS installed on some real environment. Record it as a coverage
                # gap so the CLI can surface it instead of dropping it silently.
                if marker_skipped is not None:
                    skip_key = (sub_name, str(req.marker))
                    if skip_key not in skipped_seen:
                        skipped_seen.add(skip_key)
                        marker_skipped.append(
                            MarkerSkipped(
                                name=sub_name,
                                ecosystem="pypi",
                                marker=str(req.marker),
                                via_path=(*via, name, sub_name),
                            )
                        )
                continue
            sub_version = _pin_from_specifier(req, session)
            queue.append((sub_name, sub_version, (*via, name)))


def _fetch_pypi_release(
    session: requests.Session, name: str, version: str | None
) -> dict | None:
    url = (
        f"{PYPI_REGISTRY}/{name}/{version}/json"
        if version
        else f"{PYPI_REGISTRY}/{name}/json"
    )
    doc = _get_registry_json(session, url, MAX_REGISTRY_JSON_BYTES)
    if doc is None:
        return None
    info = doc.get("info")
    if not isinstance(info, dict):
        # fix-registry-nondict-dependencies-and-info (sibling site): a crafted /
        # malformed PyPI release doc with a truthy non-dict `info` (list/int)
        # would reach `info.get("version")` in `_walk_pypi` and raise
        # AttributeError (the `info is not None` check is True for a truthy
        # non-dict, so it does NOT take the safe `else None` branch), crashing the
        # CLI on a routine `scan .`. The v0.9.0 fix-npm-registry-versions-non-dict-crash
        # guarded `versions`/`dist-tags`/`releases` but missed this site. Treat a
        # non-dict `info` as the same coverage gap `doc is None` returns above
        # (surfaced as `pypi_release_not_found` by the v0.9.0
        # fix-pypi-walk-404-silent-drop plumbing) — never a crash.
        return None
    return info


def _marker_applies(
    marker: Marker, target_env: dict[str, str] | None = None
) -> bool:
    """Evaluate a PEP 508 marker against the target (or host) environment.

    ``target_env`` overrides the host environment so a cross-platform install can
    be audited (e.g. resolve win32-gated deps from a Linux runner). When a marker
    references an extra we cannot evaluate without an extras context; we retry once
    supplying ``extra=""`` so a pure host/OS/python marker still resolves, and only
    then fall back to ``False`` (the caller records these as a coverage gap).
    """
    try:
        return bool(marker.evaluate(target_env) if target_env else marker.evaluate())
    except Exception:
        # Likely an ``extra == "..."`` marker with no extras context. Retry with
        # an empty extra so the host/OS/python half of a compound marker can still
        # be evaluated; if that also fails, drop the branch (the caller records it
        # as marker_skipped so the gap is visible, not silent).
        try:
            env = dict(target_env or {})
            env.setdefault("extra", "")
            return bool(marker.evaluate(env))
        except Exception:
            return False


# ---------- shared -------------------------------------------------------------


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ResolverError(f"malformed JSON in {path}: {exc}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        # fix-manifest-read-decode-parse-crash: a binary / unreadable manifest
        # (truncated download, editor droppings, wrong permissions) must hit
        # the same clean-error contract as a syntactically-broken one — only
        # JSONDecodeError was caught before, so UnicodeDecodeError/OSError
        # crashed the CLI with a raw traceback.
        raise ResolverError(
            f"malformed JSON in {path}: unreadable or not valid UTF-8: {exc}"
        ) from exc
    if not isinstance(data, dict):
        # fix-malformed-manifest-shape-crash: a parsed-but-wrong-shaped root
        # (e.g. package-lock.json containing `[]`) would crash on
        # ``data.get(...)`` below. Route it through the same clean-error
        # contract instead.
        raise ResolverError(
            f"malformed JSON in {path}: root must be a JSON object, "
            f"got {type(data).__name__}"
        )
    return data


def _get_registry_json(
    session: requests.Session, url: str, max_bytes: int
) -> dict | None:
    """GET ``url`` with a byte cap and parse as JSON; ``None`` on any failure.

    Mirrors the "unreachable" semantic callers already handle: transport
    error, non-200, a body exceeding ``max_bytes`` (crafted multi-MB registry
    doc DoS), or unparseable JSON all collapse to ``None`` so the dep is left
    unscanned rather than the scanner OOMing on a crafted registry doc — the
    v0.5.0 path used non-streaming ``session.get()`` + ``.json()`` with no cap.

    Uses a function-local import of the fetcher's ``_read_bounded`` to avoid a
    circular import: ``fetcher`` imports ``resolver`` at module top, so a
    top-level ``resolver`` → ``fetcher`` import would deadlock at load time.
    """
    from .fetcher import _read_bounded  # function-local: avoids circular import

    try:
        resp = session.get(url, timeout=HTTP_TIMEOUT, stream=True)
        if resp.status_code != 200:
            return None
        body = _read_bounded(resp, max_bytes)
    except requests.RequestException:
        return None
    if body is None:
        return None
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict):
        # A 200 whose JSON ROOT is not an object (list/scalar from a misbehaving
        # registry proxy or a crafted endpoint) reached ``.get(...)`` at every
        # caller and raised AttributeError out of resolve(), which the CLI does
        # not catch — a raw traceback whose exit 1 collides with scan's
        # EXIT_CRITICAL_FOUND. Treat it as the same unusable-doc sentinel the
        # transport/parse failures return, so the dep becomes a coverage gap.
        return None
    return parsed


def _http_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    return session


def _cli_preview(root: str = ".") -> int:
    """Tiny preview for ``python -m promptaudit.resolver <path>``."""
    try:
        pkgs = resolve(Path(root))
    except ResolverError as exc:
        print(f"resolver error: {exc}", file=sys.stderr)
        return 2
    for pkg in pkgs:
        via = " -> ".join(pkg.via_path)
        print(f"{pkg.ecosystem}\t{pkg.name}@{pkg.version}\t{via}")
    print(f"\nresolved {len(pkgs)} packages", file=sys.stderr)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_cli_preview(*sys.argv[1:2]))

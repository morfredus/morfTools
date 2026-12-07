#!/usr/bin/env python3
"""package-all: build every project's deliverable for THIS machine, in one command.

Deliberately OUTSIDE morf.py: packaging is its own job, and morfTools stays the
conductor -- it holds no packaging recipe. Each project declares, in
morfproject.json, its type and its targets; this script reads those declarations,
keeps only the targets NATIVE to the current OS+architecture (no cross-compilation
is assumed unless ``--with-arm64-cross`` opts in, see below), and hands each to the
right producer:

  - packaging.provider morfdeploy -> the project's `service.py package`, which
    builds a provenance-checked binary and produces the .deb / .zip;
  - packaging.provider project    -> the project's own package script, declared on
    the target (a .deb, an AppImage, a Windows .zip...);
  - a firmware target (build.tool platformio) -> a PlatformIO build, its
    firmware.bin renamed with project and version, when the toolchain is present;
  - packaging.provider none, or no native target -> reported and skipped.

The deliverables land in one shared distribution directory. ``--sync`` first
retrieves every already-indexed asset (Linux .deb and Windows .zip alike). This
machine then builds only its native targets. Publication sends **all** sidecars
present in ``dist`` for that version, so a Windows run still mirrors Linux
packages already in morfPackages, and a Pi run still mirrors Windows zips
already indexed.


    python3 package-all.py [--sync] [--dry-run] [--force] [--out DIR] [--only NAME ...]
                           [--with-arm64-cross] [--no-ci] [--no-wait]

CI artifacts (per target). A target whose ``package.ci`` block names a GitHub Actions
workflow and an artifact is NEVER compiled here: its file is downloaded from the
SUCCESSFUL run of that workflow for the exact commit being released, into the shared
dist, renamed to the public packaging name and given a provenance sidecar (with the
run id). The run is waited for (also while it has not appeared yet, up to 90 s after a
push or a tag); no successful run for the commit is a failure, never a silent local
build. ``--no-ci`` is the explicit opt-out: build everything locally. A project without
any ``ci`` block is untouched.

    "package": { "format": "deb", "architecture": "arm64",
                 "ci": { "workflow": "packages.yml",
                         "artifact": "componenthub-deb-arm64",
                         "file": "componenthub_{version}_arm64.deb" } }

``--no-wait`` only looks at runs that are already finished instead of waiting for the
run of the commit. The workflow is never started here: pushing the branch, merging into
main or pushing the tag starts it (a tag only runs when its commit has no successful
run yet), or run it by hand (Actions > Packages > Run workflow).

``--with-arm64-cross`` additionally cross-builds each project's Linux arm64 target
from an x86_64 Linux host (WSL): it widens the selection, and the project's own
service.py package routes the named non-native arm64 target to the linux-arm64-cross
CMake preset. It needs a prepared sysroot (MORF_SYSROOT); on any other host it is a
declared no-op, so the same publication-chain invocation is safe everywhere.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import re
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "lib"))

from morftools import morfproject  # noqa: E402
from morftools.workspace import Workspace, WorkspaceError  # noqa: E402


def current_platform() -> tuple:
    """(os, arch) of THIS machine, in the same names a target's platform uses."""
    system = platform.system()
    if system == "Windows":
        return "windows", "x86_64"
    machine = platform.machine().lower()
    if machine in ("aarch64", "arm64"):
        arch = "arm64"
    elif machine in ("x86_64", "amd64"):
        arch = "x86_64"
    else:
        arch = machine or "unknown"
    plat = "linux" if system == "Linux" else system.lower()
    return plat, arch


# Le preset de compilation croisee arm64, par convention du parc. Un projet qui
# sait produire un binaire aarch64 depuis un hote x86_64 le declare (sysroot Debian
# + qemu pour les outils Qt) ; les autres ne l'ont pas et ne sont simplement pas
# cross-compilables, comme un projet est ignore pour une cible qu'il ne vise pas.
CROSS_ARM64_PRESET = "linux-arm64-cross"


def _host_can_cross_arm64() -> bool:
    """Vrai sur un hote x86_64 Linux (WSL inclus) avec un sysroot prepare.

    Ailleurs -- Windows, ou un vrai hote arm64, ou sans MORF_SYSROOT -- la
    cross-compilation n'a pas lieu, donc le drapeau --with-arm64-cross reste un
    no-op sans risque.
    """
    cur_os, cur_arch = current_platform()
    return (cur_os == "linux" and cur_arch == "x86_64"
            and bool(os.environ.get("MORF_SYSROOT")))


def _is_project_cross_target(target) -> bool:
    """Une cible projet linux/arm64 batie sur un hote x86_64 = build croise.

    Le preset natif `linux-arm64` produirait un binaire x86_64 dans build-arm64/ ;
    c'est le preset `linux-arm64-cross` (toolchain aarch64 + sysroot) qu'il faut,
    et son binaire atterrit dans build-arm64-cross/ ou package-deb.sh le trouve.
    """
    return (target.os == "linux" and target.arch == "arm64"
            and _host_can_cross_arm64())


def _cross_targets(project, declared) -> list:
    """The arm64 targets to cross-build from an x86_64 Linux host, when it can.

    Opt-in only (the caller gates on --with-arm64-cross) and real only on an x86_64
    Linux host with a prepared sysroot (MORF_SYSROOT). Two kinds are eligible:

      - a morfdeploy target: its own `service.py package` routes the arm64 build to
        the linux-arm64-cross preset and resolves Depends from the sysroot;
      - a project-script target that declares a linux-arm64-cross preset: package-all
        builds it here with that preset, and the project's package-deb.sh -- finding
        an aarch64 binary on an x86_64 host -- labels the .deb arm64 and reads its
        Depends from the sysroot (via the vendored morfdeploy cross_depends).

    A project without the linux-arm64-cross preset is not cross-compilable and is
    left out, exactly as it is skipped by a native build it does not target.
    """
    if not _host_can_cross_arm64():
        return []
    presets = set(project.presets())
    eligible = []
    for t in declared.targets.values():
        if t.os != "linux" or t.arch != "arm64":
            continue
        if t.provider == "morfdeploy":
            eligible.append(t)
        elif t.provider == "project" and CROSS_ARM64_PRESET in presets:
            eligible.append(t)
    return eligible


def _read_first_line(path: Path) -> str | None:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        return lines[0].strip() if lines else None
    except OSError:
        return None


def _service_name(project_path: Path) -> str | None:
    """The service_name declared in service.json (a .deb/.zip is named after it)."""
    import json
    try:
        data = json.loads((project_path / "service.json").read_text(encoding="utf-8-sig"))
        return data.get("service_name")
    except (OSError, ValueError):
        return None


def _expected_name(project, target, svc: str | None, version: str) -> str | None:
    """The deliverable morfdeploy would produce, for the idempotency check.

    Only predictable for morfdeploy services (a stable naming); project scripts
    own their output name, so their idempotency is left to the script (and, later,
    to morfPackages' checksum/provenance check).
    """
    if target.provider != "morfdeploy" or not svc:
        return None
    fmt = target.package.get("format")
    if fmt == "deb":
        arch = target.package.get("architecture") or target.arch
        return f"{svc}-{version}-linux-{arch}.deb"
    if fmt == "zip":
        return f"{svc}-{version}-windows-x86_64.zip"
    return None


def _script_artifact_name(project, target, version: str) -> str:
    """Canonical shared-dist name for an artifact made by a project script."""
    fmt = target.package.get("format")
    arch = target.package.get("architecture") or target.arch
    if fmt == "appimage":
        # Convention AppImage (depots AppImage compris) : Nom-version-arch.AppImage,
        # sans l'OS (un « -linux- » fait refuser le fichier) et avec la casse du nom.
        return f"{project.name}-{version}-{arch}.AppImage"
    return f"{project.name.lower()}-{version}-{target.os}-{arch}.{fmt}"


def _public_name(project, target, version: str) -> str:
    """Name of a target's deliverable in the shared dist, whoever produced it.

    One rule for a local build and for a package taken from CI, so both land under the
    same name: morfdeploy services (service-version-os-arch), PlatformIO firmware
    (project-version-target.bin), source bundles, and project scripts.
    """
    if target.package.get("format") == "source-bundle":
        return _source_bundle_name(project, version)
    if target.build.get("tool") == "platformio":
        return f"{project.name.lower()}-{version}-{target.name}.bin"
    if target.provider == "morfdeploy":
        name = _expected_name(project, target, _service_name(project.path), version)
        if name:
            return name
    return _script_artifact_name(project, target, version)


def _source_bundle_name(project, version: str) -> str:
    """Canonical name of a source-bundle deliverable (projet non compilé).

    Un seul artefact, indépendant de l'architecture binaire : archive des
    fichiers applicatifs distribuables. L'extension .tar.gz diffère du `format`
    ("source-bundle"), d'où un nom explicite fourni tel quel à _new_artifact.
    """
    return f"{project.name.lower()}-{version}-source-bundle.tar.gz"


def _run(cmd: list, cwd: Path | None = None) -> int:
    print(f"    $ {' '.join(str(c) for c in cmd)}")
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=False).returncode


def _sync_published(project, version: str, out: Path, dry: bool) -> str:
    """Retrieve this release's existing assets before adding local output.

    The sibling's name is derived from this tools directory, so the same source
    works in both workspaces without embedding a workspace-specific suffix.
    """
    packages = HERE.parent / HERE.name.replace("Tools", "Packages")
    script = packages / "scripts" / "release.py"
    if not script.is_file():
        return f"morfPackages script missing: {script}"
    cmd = [sys.executable, str(script), "sync", "--project", project.name,
           "--version", version, "--out", str(out)]
    if dry:
        print(f"    would sync: {' '.join(str(c) for c in cmd)}")
        return "planned"
    return "synced" if _run(cmd, packages) == 0 else "FAILED (sync)"


def _packages_script() -> Path:
    """Resolve the sibling through the tools name, never a fixed workspace path."""
    return HERE.parent / HERE.name.replace("Tools", "Packages") / "scripts" / "release.py"


def _release_preflight(dry: bool) -> str:
    """Fetch and fast-forward morfPackages before producing any new asset."""
    script = _packages_script()
    if not script.is_file():
        return f"morfPackages script missing: {script}"
    cmd = [sys.executable, str(script), "preflight"]
    if dry:
        print(f"  would preflight: {' '.join(str(c) for c in cmd)}")
        return "planned"
    return "ready" if _run(cmd, script.parent.parent) == 0 else "FAILED (preflight)"


def _publish_release(project, version: str, sidecars: list[Path], notes: str | None,
                     dry: bool) -> str:
    """Upload every sidecar of this version in one morfPackages publish."""
    script = _packages_script()
    if not sidecars:
        return "nothing to publish"
    cmd = [sys.executable, str(script), "publish", "--project", project.name,
           "--version", version]
    for sidecar in sidecars:
        cmd += ["--metadata", str(sidecar)]
    if notes:
        cmd += ["--notes", notes]
    if dry:
        print(f"    would publish: {' '.join(str(c) for c in cmd)}")
        return "planned"
    return "published" if _run(cmd, script.parent.parent) == 0 else "FAILED (publish)"


def _sidecars_in_dist(out: Path, project, version: str) -> list[Path]:
    """Provenance files already in the shared dist for this project version."""
    found = []
    if not out.is_dir():
        return found
    for path in sorted(out.glob("*.metadata.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("project") == project.name and data.get("version") == version:
            found.append(path)
    return found


def _latest_changelog_summary(project_path: Path, version: str) -> str | None:
    """Return at most three useful items from this version's changelog section.

    A GitHub release should point to the changes without becoming a second copy
    of CHANGELOG.md.  The parser deliberately understands only the common
    Markdown structure used by the projects: a level-two version heading and
    bullet items under it.  If a project writes prose instead, its first two
    meaningful lines remain a concise fallback.
    """
    changelog = project_path / "CHANGELOG.md"
    try:
        lines = changelog.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return None

    heading = re.compile(rf"^##\s+\[?{re.escape(version)}\]?(?:\s|$)")
    start = next((index for index, line in enumerate(lines) if heading.match(line)), None)
    if start is None:
        return None
    section = []
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        section.append(line.rstrip())

    bullets = []
    current = None
    for line in section:
        stripped = line.strip()
        if stripped.startswith(("- ", "* ")):
            if current:
                bullets.append(current)
            current = stripped[2:].strip()
        elif current and stripped and not stripped.startswith("#"):
            current = f"{current} {stripped}"
    if current:
        bullets.append(current)
    if bullets:
        return "\n".join(f"- {item}" for item in bullets[:3])

    prose = [line.strip() for line in section
             if line.strip() and not line.lstrip().startswith("#")]
    return "\n".join(prose[:2]) or None


def _project_release_notes(project, version: str, global_notes: str | None) -> str:
    """Build the first-release text, with a project note taking priority.

    RELEASE-NOTES.md is intentionally tiny and human-owned.  Its optional
    {{changelog_summary}} marker places the generated highlights exactly where
    the author wants them.  Without the marker they are appended, so every
    automatic release still points at the current changelog rather than copying
    it in full.  The existing command-line option remains an explicit global
    override for a one-off release campaign.
    """
    if global_notes:
        return global_notes.replace("{project}", project.name).replace("{version}", version)

    summary = _latest_changelog_summary(project.path, version)
    default = (f"## {project.name} {version}\n\n{summary}" if summary
               else f"## {project.name} {version}\n\nRelease package for this version.")
    notes_file = project.path / "RELEASE-NOTES.md"
    if not notes_file.is_file():
        return default
    try:
        custom = notes_file.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return default
    custom = custom.replace("{project}", project.name).replace("{version}", version)
    marker = "{{changelog_summary}}"
    if marker in custom:
        return custom.replace(marker, summary or "No changelog summary is available.")
    return f"{custom}\n\n{summary}" if custom and summary else (custom or default)


def _release_metadata(project, target, artifact: Path, version: str) -> str | None:
    """Write the immutable provenance sidecar consumed by morfPackages.

    This is deliberately a read-only Git check. Packaging must never turn a
    dirty or unprovable source tree into something publishable later.
    """
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=project.path,
                            text=True, capture_output=True, check=False)
    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=project.path,
                           text=True, capture_output=True, check=False)
    if commit.returncode or dirty.returncode:
        return "Git provenance cannot be read"
    if dirty.stdout.strip():
        return "source tree is dirty; provenance sidecar refused"

    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    metadata = {
        "project": project.name,
        "version": version,
        "name": artifact.name,
        "sha256": digest,
        "commit": commit.stdout.strip(),
        "dirty": False,
        "target": target.name,
        # Firmware targets describe their MCU with the OS field only.  It is
        # still a complete platform identity: use that value for the missing
        # architecture rather than emitting metadata which publishing rejects.
        "platform": {"os": target.os, "arch": target.arch or target.os},
        "format": target.package.get("format"),
        "built_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if target.package.get("_ci_run"):
        metadata["ci"] = target.package["_ci_run"]
    sidecar = artifact.with_name(f"{artifact.name}.metadata.json")
    sidecar.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(f"    provenance: {sidecar.name}")
    return None


def _sidecar_matches_target(path: Path, target) -> bool:
    """Whether an existing sidecar can safely be reused for this target.

    Earlier firmware runs wrote an empty architecture. Treat such a sidecar as
    stale locally: the artifact is rebuilt and given fresh provenance before it
    reaches the publisher, rather than repeatedly sending known-invalid JSON.
    """
    try:
        metadata = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    platform_data = metadata.get("platform")
    expected_arch = target.arch or target.os
    return (isinstance(platform_data, dict)
            and platform_data.get("os") == target.os
            and platform_data.get("arch") == expected_arch)


def _new_artifact(out: Path, target, before: set[Path], expected: str | None) -> Path | None:
    """Find exactly the deliverable created for this target, never guess."""
    if expected:
        candidate = out / expected
        return candidate if candidate.is_file() else None
    extension = target.package.get("format")
    candidates = [path for path in out.glob(f"*.{extension}")
                  if path.is_file() and path not in before]
    return candidates[0] if len(candidates) == 1 else None


def _package_service(project, target, out: Path, dry: bool) -> str:
    """Delegate to the project's service.py package (morfdeploy does the work)."""
    entry = project.path / "service.py"
    if not entry.is_file():
        return "no service.py"
    cmd = [sys.executable, str(entry), "package", "--target", target.name,
           "--out", str(out)]
    if dry:
        print(f"    would run: {' '.join(str(c) for c in cmd)}")
        return "planned"
    return "built" if _run(cmd, project.path) == 0 else "FAILED"


def _package_project_script(project, target, out: Path, version: str, dry: bool) -> str:
    """Run a project-owned script and collect its one current deliverable.

    Older project scripts deliberately own their local ``dist`` directory.
    Keeping that convention is useful for direct use, while this conductor
    copies the matching, current-version artifact into its shared directory.
    The copy is renamed to the public packaging contract before provenance is
    written, so both paths remain useful without releasing an ambiguous file.
    """
    script = target.package.get("script")
    if not script:
        return "no package script declared"
    script_path = project.path / script
    if not script_path.is_file():
        return f"declared script missing: {script}"
    # Cross arm64 : forcer le preset croise (le natif linux-arm64 sortirait un
    # binaire x86_64) et pointer package-deb.sh sur build-arm64-cross/, sans quoi il
    # trouverait d'abord le binaire x86_64 natif de build/ et etiquetterait amd64.
    cross = _is_project_cross_target(target)
    preset = CROSS_ARM64_PRESET if cross else target.build.get("preset")
    if not preset:
        return "no CMake preset declared for project packaging"
    cmake = shutil.which("cmake")
    if cmake is None:
        return "CMake not on this machine"
    if script.endswith(".ps1"):
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if shell is None:
            return "PowerShell not on this machine"
        launcher = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(script_path)]
    else:
        launcher = ["bash", str(script_path)]
    if cross:
        launcher += ["--build", str(project.path / "build-arm64-cross")]
    if dry:
        print(f"    would run: {cmake} --preset {preset}; {cmake} --build --preset {preset}; "
              f"{' '.join(launcher)} then collect its deliverable")
        return "planned"
    if _run([cmake, "--preset", preset], project.path) != 0:
        return "FAILED (configure)"
    if _run([cmake, "--build", "--preset", preset], project.path) != 0:
        return "FAILED (build)"
    if _run(launcher, project.path) != 0:
        return "FAILED"

    fmt = target.package.get("format")
    # Un .deb declare son architecture ; filtrer dessus, car un run WSL peut produire
    # deux .deb pour la meme version (amd64 natif + arm64 croise) et « exactement un »
    # deviendrait faux. package-deb.sh nomme <cmd>_<version>_<arch>.deb.
    arch = target.package.get("architecture")
    local_dist = project.path / "dist"
    candidates = sorted(
        (path for path in local_dist.iterdir()
         if path.is_file() and path.suffix.lstrip(".").lower() == fmt.lower()
         and version in path.name
         and (arch is None or f"_{arch}." in path.name)),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    ) if local_dist.is_dir() else []
    if len(candidates) != 1:
        return "FAILED (project script did not produce one current deliverable)"
    out.mkdir(parents=True, exist_ok=True)
    artifact = out / _script_artifact_name(project, target, version)
    shutil.copy2(candidates[0], artifact)
    print(f"    collected: {artifact.name}")
    return "built"


_CI_DOWNLOADS: dict = {}
CI_GRACE_SECONDS = 90   # how long the wait for a run to APPEAR for the commit


def _git_head(project_path: Path) -> str | None:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=project_path,
                            text=True, capture_output=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def _gh(args: list, cwd: Path) -> str | None:
    """Stdout of a gh call, or None on any failure (gh absent, not logged in, offline)."""
    gh = shutil.which("gh")
    if gh is None:
        return None
    result = subprocess.run([gh, *args], cwd=cwd, text=True, capture_output=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def _ci_run_for_commit(project, workflow: str, sha: str, wait: bool) -> tuple:
    """(repo, run id, note) of the successful run of `workflow` for `sha`.

    run id is None when there is none; `note` says why, in plain words.
    """
    repo = _gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
               project.path)
    if not repo:
        return None, None, "gh unavailable or repository unknown"

    def listing():
        raw = _gh(["run", "list", "--repo", repo, "--workflow", workflow, "--commit", sha,
                   "--json", "databaseId,status,conclusion", "--limit", "20"],
                  project.path)
        try:
            return json.loads(raw) if raw else []
        except json.JSONDecodeError:
            return []

    def has_artifacts(run_id) -> bool:
        # Le run d'un tag dont le commit a deja un run reussi est "gate" : ses jobs sont
        # skipped, sa conclusion est success, mais il ne produit aucun artefact. Le prendre
        # pour le run source ferait echouer le telechargement (artifact missing).
        raw = _gh(["api", f"repos/{repo}/actions/runs/{run_id}/artifacts",
                   "--jq", ".total_count"], project.path)
        return bool(raw) and raw.strip().isdigit() and int(raw) > 0

    def success(found):
        for r in found:
            if r.get("conclusion") == "success" and has_artifacts(r["databaseId"]):
                return r["databaseId"]
        return None

    runs = listing()
    # A finished successful run wins at once, whatever else is running for the commit
    # (for example the run of the tag, which only repeats the run of the branch push).
    if success(runs) is not None:
        return repo, success(runs), ""
    if not runs and wait:
        # A run started seconds ago (push, tag) may not be listed yet.
        import time
        for _ in range(CI_GRACE_SECONDS // 10):
            time.sleep(10)
            runs = listing()
            if runs:
                break
    pending = [r for r in runs if r.get("status") != "completed"]
    if pending and wait:
        run_id = pending[0]["databaseId"]
        print(f"    CI run {run_id} in progress for {sha[:8]}: waiting")
        subprocess.run([shutil.which("gh") or "gh", "run", "watch", str(run_id),
                        "--repo", repo, "--exit-status"],
                       cwd=project.path, capture_output=True, check=False)
        runs = listing()
    if success(runs) is not None:
        return repo, success(runs), ""
    if any(r.get("status") != "completed" for r in runs):
        return repo, None, "a CI run is still in progress (do not pass --no-wait)"
    return repo, None, f"no successful {workflow} run for {sha[:8]}"


def _fetch_ci_package(project, target, out: Path, version: str, dry: bool,
                      wait: bool) -> tuple:
    """Take the deliverable of a target from a CI run instead of compiling it.

    Returns (status, artifact): status is "built" when the file is in `out` under its
    public name (provenance not yet written), "planned" in a dry run, otherwise
    "unavailable: <why>". The run must belong to the very commit checked out here,
    which `_release_metadata` then records, so a package built from another commit
    can never be released.
    """
    ci = target.package.get("ci") or {}
    workflow, artifact_name, pattern = ci.get("workflow"), ci.get("artifact"), ci.get("file")
    if not (workflow and artifact_name and pattern):
        return "unavailable: incomplete ci block (workflow, artifact, file)", None
    sha = _git_head(project.path)
    if not sha:
        return "unavailable: Git commit cannot be read", None
    repo, run_id, note = _ci_run_for_commit(project, workflow, sha, wait)
    if run_id is None:
        return f"unavailable: {note}", None
    if dry:
        print(f"    would download artifact {artifact_name} of run {run_id} ({repo})")
        return "planned", None
    key = (repo, run_id, artifact_name)
    folder = _CI_DOWNLOADS.get(key)
    if folder is None:
        import tempfile
        folder = Path(tempfile.mkdtemp(prefix="morf-ci-"))
        if _gh(["run", "download", str(run_id), "--repo", repo, "-n", artifact_name,
                "-D", str(folder)], project.path) is None:
            shutil.rmtree(folder, ignore_errors=True)
            return (f"unavailable: artifact {artifact_name} missing or expired "
                    f"in run {run_id}"), None
        _CI_DOWNLOADS[key] = folder
    wanted = pattern.replace("{version}", version)
    found = [path for path in folder.rglob("*") if path.is_file() and path.match(wanted)]
    if len(found) != 1:
        return f"unavailable: expected one file {wanted} in the artifact, found {len(found)}", None
    out.mkdir(parents=True, exist_ok=True)
    artifact = out / _public_name(project, target, version)
    shutil.copy2(found[0], artifact)
    print(f"    downloaded from CI run {run_id}: {artifact.name}")
    target.package["_ci_run"] = {"repo": repo, "run_id": run_id, "workflow": workflow}
    return "built", artifact


def _package_firmware(project, target, out: Path, version: str, dry: bool) -> str:
    """Build the firmware and rename its .bin, when PlatformIO is available."""
    if shutil.which("pio") is None and shutil.which("platformio") is None:
        return "skipped (PlatformIO not on this machine)"
    env = target.build.get("env")
    if not env:
        return "no platformio env declared"
    pio = shutil.which("pio") or shutil.which("platformio")
    if dry:
        print(f"    would run: {pio} run -e {env}  then rename firmware.bin")
        return "planned"
    if _run([pio, "run", "-e", env], project.path) != 0:
        return "FAILED (build)"
    src = project.path / ".pio" / "build" / env / "firmware.bin"
    if not src.is_file():
        return "FAILED (firmware.bin not found)"
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"{project.name.lower()}-{version}-{target.name}.bin"
    shutil.copy2(src, dest)
    print(f"    built: {dest}")
    return "built"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build this machine's deliverables "
                                     "for every declared project.")
    parser.add_argument("--dry-run", action="store_true",
                        help="show the plan without building anything")
    parser.add_argument("--force", action="store_true",
                        help="build even a deliverable already present in --out")
    parser.add_argument("--sync", action="store_true",
                        help="download already published assets before local packaging")
    parser.add_argument("--no-publish", action="store_true",
                        help="build locally and write metadata without publishing assets")
    parser.add_argument("--release-notes",
                        help="text for a newly created morfPackages release")
    parser.add_argument("--out", type=Path, default=HERE.parent / "dist",
                        help="shared distribution directory (default: <workspace>/dist)")
    parser.add_argument("--only", nargs="*", default=None, metavar="NAME",
                        help="restrict to these project names")
    parser.add_argument("--no-ci", action="store_true",
                        help="never take a package from a GitHub Actions run: build locally")
    parser.add_argument("--no-wait", action="store_true",
                        help="do not wait for the CI run of the commit, use finished runs only")
    parser.add_argument("--wait-ci", action="store_true", help=argparse.SUPPRESS)  # obsolete: now the default
    parser.add_argument("--with-arm64-cross", action="store_true",
                        help="ALSO cross-build each project's Linux arm64 target from "
                             "an x86_64 Linux host (WSL). Needs a prepared sysroot "
                             "(MORF_SYSROOT); a no-op on any other host.")
    args = parser.parse_args(argv)

    if args.sync and args.no_publish:
        parser.error("--sync cannot be combined with --no-publish")

    try:
        ws = Workspace(HERE)
    except WorkspaceError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    cur_os, cur_arch = current_platform()
    out = args.out.resolve()
    print(f"Platform: {cur_os}-{cur_arch}   Output: {out}"
          + ("   [dry-run]" if args.dry_run else ""))

    # ARM64 cross-build is opt-in and only real on an x86_64 Linux host with a
    # sysroot. Say plainly, once, why it is on or off, so the switch is never
    # silently ignored on the wrong machine.
    if args.with_arm64_cross:
        if cur_os == "linux" and cur_arch == "x86_64":
            sysroot = os.environ.get("MORF_SYSROOT")
            if sysroot:
                print(f"ARM64 cross-build: enabled (sysroot {sysroot}).")
            else:
                print("ARM64 cross-build requested but MORF_SYSROOT is unset: skipped. "
                      "Build the sysroot once "
                      "(morfDeploy/scripts/build-arm64-sysroot.sh), then export it.")
        else:
            print(f"ARM64 cross-build requested but this host is {cur_os}-{cur_arch}, "
                  "not x86_64 Linux (WSL): skipped.")

    if args.no_publish:
        print("morfPackages preflight -> deferred (build-only mode)")
    else:
        preflight = _release_preflight(args.dry_run)
        print(f"morfPackages preflight -> {preflight}")
        if preflight.startswith("FAILED") or preflight.startswith("morfPackages script missing"):
            return 2

    produced, skipped, failed = 0, 0, 0
    # Les extras (depots compagnons, cf. ecosystem.json) sont publies COMME les
    # projets : ils ont leur propre morfproject.json et leur repo GitHub. Ils
    # restent hors de `projects`, donc invisibles a 'morf doctor', mais participent
    # bien aux releases. Un extra sans morfproject.json est simplement ignore plus
    # bas (morfproject.load renvoie None).
    for project in [*ws.projects(), *ws.extras()]:
        if args.only and project.name not in args.only:
            continue
        if not project.exists:
            continue
        try:
            declared = morfproject.load(project.path)
        except morfproject.MorfProjectError as exc:
            print(f"\n== {project.name} ==\n  [WARN] {exc}")
            continue
        if declared is None:
            continue   # not onboarded onto the contract yet

        print(f"\n== {project.name} ({declared.type}, provider {declared.provider}) ==")
        if declared.provider == "none":
            print("  not packaged (provider none).")
            continue

        # A native binary target is selected when its os+arch is this machine's;
        # a firmware target (built by PlatformIO, which cross-builds to the MCU)
        # is selected on any host that has the toolchain, regardless of os/arch.
        def buildable_here(t) -> bool:
            if t.build.get("tool") == "platformio":
                return bool(shutil.which("pio") or shutil.which("platformio"))
            return t.os == cur_os and t.arch == cur_arch

        native = [t for t in declared.targets.values() if buildable_here(t)]
        # Opt-in : add the arm64 cross target(s), never duplicating a native one
        # (on a real arm64 host it is already native). Empty unless the host can cross.
        cross = _cross_targets(project, declared) if args.with_arm64_cross else []
        cross = [t for t in cross if t not in native]
        # Targets this machine cannot build but a CI run can supply (declared `ci` block).
        ci_only = [] if args.no_ci else [
            t for t in declared.targets.values()
            if t.package.get("ci") and t not in native and t not in cross]
        to_build = native + cross + ci_only
        svc = _service_name(project.path)
        version = _read_first_line(project.path / "VERSION") or "0.0.0"
        notes = _project_release_notes(project, version, args.release_notes)

        if args.sync:
            result = _sync_published(project, version, out, args.dry_run)
            print(f"  release sync -> {result}")
            if result.startswith("FAILED") or result.startswith("morfPackages script missing"):
                failed += 1
                continue

        if not to_build:
            others = ", ".join(sorted(declared.target_names())) or "(none)"
            if declared.type == "firmware":
                print(f"  firmware targets need PlatformIO (absent here). "
                      f"Declared: {others}")
            else:
                print(f"  no target native to {cur_os}-{cur_arch}. Declared: {others}")
            if not args.sync:
                continue

        for target in to_build:
            expected = _expected_name(project, target, svc, version)
            if target.package.get("format") == "source-bundle":
                expected = _source_bundle_name(project, version)
            elif declared.type == "firmware":
                expected = f"{project.name.lower()}-{version}-{target.name}.bin"
            elif target.provider == "project":
                expected = _script_artifact_name(project, target, version)
            if expected and (out / expected).exists() and not args.force:
                artifact = out / expected
                sidecar = artifact.with_name(f"{artifact.name}.metadata.json")
                if sidecar.is_file() and _sidecar_matches_target(sidecar, target):
                    print(f"  {target.name}: already present ({expected})")
                    skipped += 1
                    continue
                if sidecar.is_file():
                    print(f"  {target.name}: existing provenance is stale or incomplete; "
                          "rebuilding it")
                else:
                    print(f"  {target.name}: already present ({expected}) without provenance; "
                          "rebuilding it")

            print(f"  {target.name} -> provider {target.provider}, "
                  f"format {target.package.get('format')}")
            if target.package.get("ci") and not args.no_ci:
                # A target that a CI run supplies is never compiled here, native or not.
                ci_status, ci_artifact = _fetch_ci_package(
                    project, target, out, version, args.dry_run, not args.no_wait)
                if ci_status in ("built", "planned"):
                    ci_result = ci_status
                    if ci_status == "built":
                        error = _release_metadata(project, target, ci_artifact, version)
                        ci_result = (f"FAILED ({error})" if error
                                     else "ready from CI (publication deferred)")
                    print(f"    -> {ci_result}")
                    if ci_result == "ready from CI (publication deferred)":
                        produced += 1
                    elif ci_result.startswith("FAILED"):
                        failed += 1
                    continue
                print(f"    CI: {ci_status}")
                print("    -> FAILED (no CI package for this commit: push the branch, merge, "
                      "push the tag or run the Packages workflow, then retry; --no-ci builds "
                      "locally)" if not args.dry_run else "    -> no CI package yet (dry-run)")
                if not args.dry_run:
                    failed += 1
                continue
            before = set(out.glob(f"*.{target.package.get('format')}")) if out.exists() else set()
            if target.package.get("format") == "source-bundle":
                # Projet non compilé : c'est le service.py du projet qui sait
                # quels fichiers sont distribuables et produit l'archive.
                result = _package_service(project, target, out, args.dry_run)
            elif target.provider == "morfdeploy":
                result = _package_service(project, target, out, args.dry_run)
            elif declared.type == "firmware":
                result = _package_firmware(project, target, out, version, args.dry_run)
            elif target.provider == "project":
                result = _package_project_script(project, target, out, version, args.dry_run)
            else:
                result = f"no producer for provider '{target.provider}'"
            if result == "built":
                artifact = _new_artifact(out, target, before, expected)
                if artifact is None:
                    result = "FAILED (deliverable ambiguous; provenance not written)"
                else:
                    error = _release_metadata(project, target, artifact, version)
                    if error:
                        result = f"FAILED ({error})"
                    else:
                        result = "built locally (publication deferred)"
            print(f"    -> {result}")
            if result in ("built locally (publication deferred)",):
                produced += 1
            elif result.startswith("FAILED"):
                failed += 1
            elif result in ("planned",):
                pass

        if args.no_publish:
            continue
        sidecars = _sidecars_in_dist(out, project, version)
        if not sidecars:
            if to_build:
                print("  nothing to publish (no provenance sidecar in dist)")
            continue
        print(f"  publishing {len(sidecars)} sidecar(s) for {project.name} {version}")
        result = _publish_release(project, version, sidecars, notes, args.dry_run)
        print(f"    -> {result}")
        if result.startswith("FAILED"):
            failed += 1

    print(f"\n{produced} built, {skipped} already present, {failed} failed"
          + ("  (dry-run: nothing was built)" if args.dry_run else "")
          + f".\nDeliverables in {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

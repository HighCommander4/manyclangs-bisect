#!/usr/bin/env python3
"""Bridge between `git bisect run` and manyclangs pre-built clang binaries.

Intended usage, from inside an `llvm-project` checkout:

    $ git bisect start --no-checkout <bad> <good>
    $ git bisect run run-with-manyclangs.py user-script.sh

This script only needs the commit id, not its source, so `--no-checkout` is
recommended: git then just moves the BISECT_HEAD ref each step instead of
materializing the whole source tree, avoiding needless working-copy churn. It
also works under a plain (checking-out) bisect, reading HEAD instead.

For whatever commit `git bisect` is testing (BISECT_HEAD, or HEAD under a plain
bisect), this script:

  1. Determines the revision under test and its (year, month).
  2. Downloads the manyclangs monthly `elfshaker` pack for that month
     (cached, so it is downloaded at most once per month).
  3. Finds and extracts the elfshaker snapshot for that exact revision.
  4. Inside the `manyclangs-qemu-aarch64` Docker image, runs the extracted
     `link.sh` to populate `./bin/` and then runs the user's script, which
     tests the binaries under `./bin/` and exits nonzero if the behaviour
     of interest is present.
  5. Forwards the user script's exit code back to `git bisect`.

The pre-built binaries are aarch64, so all execution happens under emulation
inside the Docker container.

Environment variables:
  MANYCLANGS_CACHE          Working/cache directory. Default: ~/.cache/manyclangs
  MANYCLANGS_TOOLS          Space/comma-separated list of tools to link
                            (e.g. "clang" or "clang clangd"). Defaults to
                            "clang" if unset, since most bisections only need it
                            and linking all tools is much slower. Set to "all"
                            to link every tool.
  MANYCLANGS_EXTRACT_RESET  If truthy (1/true/yes/on), pass `--reset` to
                            `elfshaker extract` for a full extraction instead of
                            the default (faster) incremental one. Use this if a
                            cache left inconsistent (e.g. by an interrupted run)
                            is producing bad results.

Exit codes follow `git bisect run` conventions:
  0            "good"  (user script exited 0)
  1..127 (!=125) "bad" (user script exited nonzero)
  125          "skip" (this commit cannot be tested: no matching snapshot,
                       download/extract failed, or Docker image missing)

Note: a user script that itself exits exactly 125 will be interpreted by
git bisect as "skip".
"""

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

MANYCLANGS_RELEASE_TAG = "v0.9.0"
PACK_PREFIX = "aarch64-ubuntu2004-manyclangs"
RELEASE_BASE_URL = (
    f"https://github.com/elfshaker/manyclangs/releases/download/{MANYCLANGS_RELEASE_TAG}"
)
DOCKER_IMAGE = "manyclangs-qemu-aarch64"
DEFAULT_CACHE = Path.home() / ".cache" / "manyclangs"
CONTAINER_MOUNT = "/elfshaker"

EXIT_SKIP = 125


def log(msg):
    """Emit a diagnostic to stderr; stdout is kept clean for git bisect."""
    print(f"[run-with-manyclangs] {msg}", file=sys.stderr, flush=True)


class SkipCommit(Exception):
    """Raised when the current commit cannot be tested; maps to EXIT_SKIP."""


def run(cmd, **kwargs):
    """Run a command, logging it first. Returns the CompletedProcess."""
    log("$ " + shlex.join(str(c) for c in cmd))
    return subprocess.run(cmd, **kwargs)


def check_tool(name):
    """Ensure an external executable is on PATH, else skip."""
    if shutil.which(name) is None:
        raise SkipCommit(f"required tool {name!r} not found on PATH")


def resolve_cache_dir():
    env = os.environ.get("MANYCLANGS_CACHE")
    cache = Path(env).expanduser() if env else DEFAULT_CACHE
    (cache / "elfshaker_data" / "packs").mkdir(parents=True, exist_ok=True)
    return cache


def bisect_ref():
    """Git ref naming the commit under test.

    `git bisect start --no-checkout` updates the special BISECT_HEAD ref instead
    of checking out the working tree each step, which is what we want: this
    script only needs the commit id, not its source. Prefer BISECT_HEAD when it
    exists; otherwise fall back to HEAD so the script also works under a plain
    (checking-out) bisect.
    """
    res = run(
        ["git", "rev-parse", "--verify", "--quiet", "BISECT_HEAD"],
        capture_output=True,
        text=True,
    )
    return "BISECT_HEAD" if res.returncode == 0 and res.stdout.strip() else "HEAD"


def git_head_rev(ref):
    """Return the full and 12-char-short SHAs of the commit under test."""
    res = run(
        ["git", "rev-parse", ref],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise SkipCommit(f"git rev-parse {ref} failed: {res.stderr.strip()}")
    full = res.stdout.strip()
    return full, full[:12]


def git_head_yyyymm(ref):
    """Return the commit date of the commit under test as a 'YYYYMM' string."""
    res = run(
        [
            "git",
            "show",
            "-s",
            "--format=%cd",
            "--date=format:%Y%m",
            ref,
        ],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise SkipCommit(f"git show for commit date failed: {res.stderr.strip()}")
    yyyymm = res.stdout.strip()
    if not re.fullmatch(r"\d{6}", yyyymm):
        raise SkipCommit(f"unexpected commit date format: {yyyymm!r}")
    return yyyymm


def ensure_pack(cache, yyyymm):
    """Download the monthly pack (.pack + .pack.idx) if not already present.

    Returns the pack basename (without extension), e.g.
    'aarch64-ubuntu2004-manyclangs-202109'.
    """
    packs_dir = cache / "elfshaker_data" / "packs"
    basename = f"{PACK_PREFIX}-{yyyymm}"
    pack = packs_dir / f"{basename}.pack"
    idx = packs_dir / f"{basename}.pack.idx"

    if pack.exists() and idx.exists():
        log(f"pack for {yyyymm} already cached")
        return basename

    for target in (pack, idx):
        if target.exists():
            continue
        url = f"{RELEASE_BASE_URL}/{target.name}"
        tmp = target.with_suffix(target.suffix + ".part")
        if tmp.exists():
            tmp.unlink()
        res = run(
            ["wget", "--no-verbose", "-O", str(tmp), url],
        )
        if res.returncode != 0 or not tmp.exists():
            if tmp.exists():
                tmp.unlink()
            raise SkipCommit(f"failed to download {url}")
        tmp.rename(target)

    return basename


# Snapshot tags look like: YYYYMMDD-NNNNNT<time>-<hash-prefix>, where the
# trailing hash is a prefix of the full commit SHA (observed ~15 hex chars,
# not the full 40 and not a fixed 12). Capture that prefix for matching.
SNAPSHOT_RE = re.compile(r"^\d{8}-\d+T\d+-([0-9a-f]+)$")


def find_snapshot(cache, full_sha):
    """Return the snapshot tag for the given revision, or None if not present.

    `elfshaker find ''` prints one snapshot per line as `<tag> <pack>`. Match
    by testing whether the full commit SHA starts with the tag's hash prefix,
    which is robust to however many hex chars the tag happens to carry.
    """
    res = run(
        ["elfshaker", "find", ""],
        cwd=cache,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise SkipCommit(f"elfshaker find failed: {res.stderr.strip()}")

    for line in res.stdout.splitlines():
        for token in line.split():
            m = SNAPSHOT_RE.match(token)
            if m and full_sha.startswith(m.group(1)):
                return token
    return None


def env_flag(name):
    """Return True if the named env var is set to a truthy value."""
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def extract_snapshot(cache, snapshot):
    """Extract the given snapshot into the cache dir (populates objects + link.sh).

    `elfshaker extract` takes the snapshot tag alone and locates it across all
    packs in the repository index. `--verify` SHA-1-checks the extracted files.

    By default we extract incrementally (elfshaker applies only the delta from
    the previously extracted snapshot), which is much faster, especially towards
    the end of a bisection where consecutive snapshots are very similar. Setting
    MANYCLANGS_EXTRACT_RESET adds `--reset`, which ignores the current HEAD and
    extracts the full snapshot: slower, but robust against a cache left in an
    inconsistent state (e.g. by an interrupted extraction).
    """
    cmd = ["elfshaker", "extract", "--verify", snapshot]
    if env_flag("MANYCLANGS_EXTRACT_RESET"):
        cmd.insert(2, "--reset")
    res = run(cmd, cwd=cache)
    if res.returncode != 0:
        raise SkipCommit(f"elfshaker extract failed for {snapshot}")


def check_docker_image():
    check_tool("docker")
    res = run(
        ["docker", "image", "inspect", DOCKER_IMAGE],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise SkipCommit(
            f"Docker image {DOCKER_IMAGE!r} not found. Build it first "
            "(see https://github.com/elfshaker/manyclangs#x86-64)."
        )


def wanted_tools():
    """Parse MANYCLANGS_TOOLS into a list of tool names.

    Unset/empty defaults to ["clang"]: most bisections only need clang, and
    linking it alone is much faster than linking the full toolset. The special
    value "all" links every tool (returns [], which link.sh treats as "link
    everything").
    """
    raw = os.environ.get("MANYCLANGS_TOOLS", "").strip()
    if not raw:
        return ["clang"]
    tools = [t for t in re.split(r"[\s,]+", raw) if t]
    if "all" in tools:
        return []
    return tools


def run_in_container(cache, user_script, extra_args, tools):
    """Link binaries and run the user's script inside the aarch64 container.

    Returns the exit code of the user's script (forwarded verbatim).
    """
    # Stage the user's script inside the mounted cache dir so it runs with a
    # cwd where `./bin/<tool>` and any helper files placed alongside it resolve.
    # Users are expected to keep the script (and its helpers) in the cache dir,
    # so the source may already be the staged file — skip the copy in that case.
    staged_name = user_script.name
    staged = cache / staged_name
    if not (staged.exists() and staged.samefile(user_script)):
        shutil.copyfile(user_script, staged)

    # Ensure the staged script is world-readable and executable.
    staged.chmod(0o755)

    def shquote(s):
        return "'" + str(s).replace("'", "'\\''") + "'"

    link_cmd = "bash ./link.sh " + " ".join(shquote(t) for t in tools)
    run_cmd = "bash ./" + staged_name
    if extra_args:
        run_cmd += " " + " ".join(shquote(a) for a in extra_args)
    inner = f"set -e; {link_cmd}; {run_cmd}"

    res = run(
        [
            "docker",
            "run",
            "--rm",
            "--mount",
            f"type=bind,source={cache},target={CONTAINER_MOUNT}",
            "-w",
            CONTAINER_MOUNT,
            DOCKER_IMAGE,
            "bash",
            "-c",
            inner,
        ],
    )
    return res.returncode


def main(argv):
    parser = argparse.ArgumentParser(
        prog="run-with-manyclangs.py",
        description=(
            "Fetch manyclangs binaries for the llvm-project revision under "
            "test and run a user test script against them, for use with "
            "`git bisect run` (ideally `git bisect start --no-checkout`)."
        ),
        epilog=(
            "Environment: MANYCLANGS_CACHE (cache dir), "
            "MANYCLANGS_TOOLS (tools to link, e.g. 'clang clangd'). "
            "Exit 125 means the commit was skipped."
        ),
    )
    parser.add_argument("user_script", help="Path to the user's test script.")
    parser.add_argument(
        "script_args",
        nargs=argparse.REMAINDER,
        help="Extra arguments forwarded to the user script.",
    )
    args = parser.parse_args(argv)

    user_script = Path(args.user_script).expanduser().resolve()
    if not user_script.is_file():
        raise SkipCommit(f"user script not found: {user_script}")

    for tool in ("git", "elfshaker", "wget"):
        check_tool(tool)
    check_docker_image()

    cache = resolve_cache_dir()
    ref = bisect_ref()
    full_sha, short_sha = git_head_rev(ref)
    yyyymm = git_head_yyyymm(ref)
    log(f"{ref}={full_sha} month={yyyymm} cache={cache}")

    pack = ensure_pack(cache, yyyymm)

    snapshot = find_snapshot(cache, full_sha)
    if snapshot is None:
        raise SkipCommit(
            f"no manyclangs snapshot found for revision {short_sha} in {pack}"
        )
    log(f"using snapshot {snapshot}")

    extract_snapshot(cache, snapshot)

    tools = wanted_tools()
    log(f"linking tools: {tools or 'ALL'}")

    code = run_in_container(cache, user_script, args.script_args, tools)
    log(f"user script exited with code {code}")
    return code


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SkipCommit as e:
        log(f"skipping commit: {e}")
        sys.exit(EXIT_SKIP)
    except KeyboardInterrupt:
        # Exit >=128 so `git bisect run` aborts the whole bisect rather than
        # treating the interrupt as a verdict. A bare KeyboardInterrupt would
        # exit 1, which git reads as "bad" -- silently mismarking this commit.
        # 130 is the conventional 128 + SIGINT(2).
        sys.exit(130)

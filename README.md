# manyclangs-bisect

`run-with-manyclangs.py` bridges [`git bisect`](https://git-scm.com/docs/git-bisect)
and [`manyclangs`](https://github.com/elfshaker/manyclangs) so you can bisect a
regression in `llvm-project` **without building clang** at each step. manyclangs
publishes pre-built `clang` (and related tools) for every commit as monthly
`elfshaker` archives; this script fetches, extracts, and runs the right ones for
whichever commit `git bisect` has checked out.

## Usage

First, **place `user-script.sh` (and any helper files it needs) into the cache
dir** — `~/.cache/manyclangs` by default (see [Configuration](#configuration-environment-variables)).
The script runs with that directory as its working directory, which is also
where the extracted `./bin/` lives, so both `./bin/clang` and any helper files
you put there resolve as simple relative paths.

Then, from inside an `llvm-project` checkout:

```bash
git bisect start --no-checkout <bad-rev> <good-rev>
git bisect run /path/to/run-with-manyclangs.py ~/.cache/manyclangs/user-script.sh
```

`--no-checkout` is recommended: this script only needs the commit id, not its
source, so there's no reason to pay for checking out the full source tree at
each step. With it, git just moves the `BISECT_HEAD` ref each step and leaves
the working tree untouched (`git bisect reset` restores it afterwards as usual).
The script also works under a plain `git bisect start` (reading `HEAD`), just
with the extra working-copy churn.

`user-script.sh` is yours. It runs against the extracted binaries at `./bin/`
(e.g. `./bin/clang`, `./bin/clangd`) and must **exit nonzero when the behaviour
of interest is present** ("bad") and zero otherwise ("good"). Example — with
`repro.cpp` also placed in the cache dir alongside the script:

```bash
#!/bin/bash
# Fail (exit nonzero) if clang crashes on the reduced test case.
./bin/clang -c repro.cpp
```

## How it works

For the revision `git bisect` is testing (`BISECT_HEAD` under `--no-checkout`,
otherwise `HEAD`), the script:

1. Reads the revision and its commit month.
2. Downloads the manyclangs monthly pack for that month (cached; downloaded at
   most once per month).
3. Finds and extracts the `elfshaker` snapshot for that exact revision.
4. Inside the `manyclangs-qemu-aarch64` Docker image, runs the extracted
   `link.sh` to populate `./bin/`, then runs `user-script.sh`.
5. Forwards the user script's exit code back to `git bisect`.

The published binaries are aarch64, so all execution happens under emulation
inside Docker.

## Prerequisites

- `git`, `elfshaker`, `wget`, `docker` on `PATH`.
- The `manyclangs-qemu-aarch64` Docker image, built beforehand per the
  [manyclangs x86-64 instructions](https://github.com/elfshaker/manyclangs#x86-64)
  (`binfmt-support` + `qemu-user-static` for emulation).

## Configuration (environment variables)

| Variable           | Default              | Purpose                                                                 |
| ------------------ | -------------------- | ----------------------------------------------------------------------- |
| `MANYCLANGS_CACHE` | `~/.cache/manyclangs` | Working/cache dir for downloaded packs and extracted binaries.          |
| `MANYCLANGS_TOOLS` | `clang`              | Space/comma-separated tools to link, e.g. `clang` or `clang clangd`. Defaults to just `clang` (what most bisections need); linking more is much slower. Set to `all` to link every tool. |
| `MANYCLANGS_EXTRACT_RESET` | *(unset → incremental)* | If truthy (`1`/`true`/`yes`/`on`), extract snapshots with `--reset` (full extraction) instead of the default incremental one. Incremental is much faster, especially late in a bisection; use `--reset` only if an inconsistent cache (e.g. from an interrupted run) is giving bad results. |

## Exit codes

Follows `git bisect run` conventions:

- `0` — good (user script exited 0)
- `1`–`127` except `125` — bad (user script exited nonzero)
- `125` — skip: this commit can't be tested (no matching snapshot, download or
  extract failed, or the Docker image is missing). git bisect picks a nearby
  commit instead.

> A user script that itself exits exactly `125` will be read by git bisect as
> "skip".

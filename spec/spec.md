# manyclangs-bisect

## Abstract

A tool to help efficiently find which commit in the `llvm-project` repository
introduced a regression or other behaviour change of interest, building on
top of `git bisect` and `manyclangs`.

## Description

This tool acts as a brigde between two existing tools:

 * `git bisect`
 * `manyclangs`, which is an archive of binary builds of `clang` and
    related tools from every commit of the `llvm-project` repository

The tool takes the form of a script called `run-with-manyclangs.py`,
which is meant to be invoked as follows in a checkout of `llvm-project`:

```
$ git bisect run run-with-manyclangs.py user-script.sh
```

where `run-with-manyclangs.py` is a python script provided by this
tool, and `user-script.sh` is a script provided by the user.

`user-script.sh` will assume that binaries of `clang` and related tools
(such as `clangd`) can be found at the relative path `./bin/`
(for example `./bin/clang`), make one or more invocations of these tools
to determine whether or not they exhibit the behaviour of interest, and
exit with a nonzero exit code if it does, or a zero exit code if it does
not.

`run-with-manyclangs.py` will do the following:

 * Determine the currently checked out revision of `llvm-project`

 * Determine the date of the current revision. Manyclangs builds are
   archived in monthly batches, so we are particularly interested in
   the month and year, to determine which batch will contain the
   binaries for the current revision.

 * Download the archive of manyclangs builds for that month, if it's
   not already downloaded.

 * Extract the binaries for the current revision using `elfshaker extract`.
   This will make the binaries available in `./bin`.

 * Invoke `user-script.sh` and forward its exit code to the caller.
   Note that the invocation happens inside a `docker` container because
   the archived binaries are ARM binaries but this tool is meant to be
   used in an x86_64 environment.

The relevant commands for downloading an archive of manyclangs builds
for a given month, and for extracting the binaries for a specific revision,
are documented at https://github.com/elfshaker/manyclangs#x86-64.

The implementation language of `run-with-manyclangs.py` is python.

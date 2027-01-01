# GitIgnoreCheck

**Understand exactly why Git ignores a file, without changing your repository.**

GitIgnoreCheck is a small, read-only Python CLI for developer workflows. It invokes the installed Git's real `check-ignore` engine to explain explicitly supplied paths, rather than reimplementing `.gitignore` pattern matching.

## Install

Requires Python 3.10+ and Git on PATH, with support for `git check-ignore --verbose --non-matching --stdin -z` (tested locally with Git 2.56.1). No third-party Python runtime dependencies.

```sh
python -m pip install git+https://github.com/borayeim-blip/gitignorecheck.git
gitignorecheck --version
```

From a local checkout: `python -m pip install .`.

## Usage

Run inside a Git working tree or pass a local repository directory with `--repo`:

```sh
gitignorecheck build/app.js README.md
gitignorecheck --repo /path/to/project --format json dist/bundle.js docs/guide.md
gitignorecheck --no-index tracked.log
gitignorecheck -- 'file with spaces.log' -dash.log
```

Paths always resolve relative to the Git **working-tree root**, even when launched from a subdirectory. Use forward slash `/` separators on every OS; quote paths that contain spaces or shell wildcard characters. Use `--` before a leading-hyphen path. An optional leading `./` is normalized; a trailing slash may indicate a directory. Paths are sent as literal, NUL-delimited stdin records to Git with a safe `./` prefix. No shell interpolation and no glob expansion by this CLI.

Example text report:

```text
IGNORED "build/app.js": ".gitignore":1 "build/"
NOT IGNORED "README.md": no ignore rule reported (or tracked path)
Checked: 2 | Ignored: 1 | Not ignored: 1
```

The report includes the last matching rule source, line, pattern, and decision (`ignored_rule`, `negated_rule`, or `no_rule_reported`). Global excludes outside the working tree are labeled `[external excludes file]` rather than exposing absolute source paths. Use `--format json` for `gitignorecheck/v1` output. The tool writes only stdout and safe error diagnostics to stderr; if you redirect output in your shell, that's your own explicit write.

### Interpretation

- A positive matched ignore pattern yields `ignored: true`.
- A negated pattern `!keep.log` yields `ignored: false` and `negated_rule`.
- No rule reported is not the same as proving a path is tracked or untracked: tracked paths are normally not subject to ignore rules. `--no-index` asks Git to evaluate patterns even for tracked paths. `git ls-files` separately identifies tracked paths.
- Git itself handles precedence, nested `.gitignore` rules, directory patterns, global excludes, `.git/info/exclude`, and parent-directory negation limitations. Paths do not have to exist.
- This checks only explicitly supplied paths. It does not enumerate files, modify Git history/index/config, or use network commands.

Exit codes:

- `0`: none of the supplied paths are ignored.
- `1`: one or more supplied paths are ignored (report still generated).
- `2`: invalid paths, missing Git, non-working-tree repository, Git failure, timeout, output-limit violation, or malformed Git protocol output.

## Safety and limits

Only explicitly selected local, trusted working trees are supported. Absolute input paths, drive/UNC paths, empty/dot/parent components, backslashes and ASCII control characters are rejected. Windows-ambiguous device names, invalid characters and trailing periods/spaces are rejected when running on Windows. Git may reject a path behind a symlink; errors are reported without copying raw Git stderr. The tool does not read arbitrary file contents; Git checks its index and ignore sources, including the configured global excludes file and config includes. The tool does not change existing Git config; it disables optional locks, caller-provided `GIT_*` overrides and fsmonitor invocation for the child process. Standard Git config still applies, except that fsmonitor is explicitly disabled for these read-only commands. Avoid untrusted repository configurations and network-mounted filesystems. Normal Git discovery may inspect repository metadata. There is no access to a remote service.

Limits: 1–1,000 supplied paths, 4,096 filesystem-encoded bytes per path, 1 MiB combined input, 2 MiB stdout, 64 KiB stderr, and 10 seconds per Git invocation. Limit failures return exit 2, not a partial success report. Paths and matched patterns may themselves contain sensitive names; inspect output before sharing. Non-UTF-8 filesystem names are safely escaped in JSON/text where the local OS permits them; valid Unicode is supported.

## Development

```sh
python -m venv .venv
# Activate the environment for your OS, then:
python -m pip install .
python -m unittest discover -s tests -v
```

CI runs installed CLI tests with Git on Linux, macOS, Windows and Python 3.10/3.12. MIT license, YEIM BORA.

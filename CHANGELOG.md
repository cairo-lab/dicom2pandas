# Changelog

This project follows [semantic versioning](https://semver.org). Before 1.0.0,
a minor version may change options or output layout.

## Unreleased

- Added `-q` / `--quiet`, which turns off progress updates. Warnings and errors
  are still shown.
- Added `--no-warn`, which turns off warnings. Errors are still shown.
- Symlinked directories inside an `INPUT_DIR` are now followed. Each real directory is read
  once per `INPUT_DIR`, so links that loop or repeat a directory do not duplicate files.

## 0.1.0

First public release.

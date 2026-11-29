# Changelog

## 0.6.1

- Prepare AppImage, deb, rpm, and tar.gz Linux binaries from one Nix closure.
- Add a personal/non-commercial binary EULA, third-party notices, runtime
  license inventory, installation guidance, and security documentation.
- Remove internal workflows, process documents, operator defaults, and CI.
- Compare daemon tokens in constant time; skip PyGObject-dependent hardening
  checks when PyGObject is unavailable.
- Install user service units using command paths independent of a checkout.

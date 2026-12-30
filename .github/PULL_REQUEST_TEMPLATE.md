## Summary

<!-- Briefly describe what this PR does and why. -->

## Changes

- <!-- Key code, config, or documentation changes -->

## Verification

- [ ] `ruff check src tests` passes
- [ ] `pytest -v` passes
- [ ] `xvfb-run -a env PYTHONPATH=src /usr/bin/python3 -m pytest tests/test_ui.py -v` passes (if UI code changed)
- [ ] Metadata validators pass (if `data/` changed):
  - `desktop-file-validate data/applications/io.github._0xcodsnet.Vitrine.desktop`
  - `appstreamcli validate --no-net data/metainfo/io.github._0xcodsnet.Vitrine.metainfo.xml`
- [ ] Zero third-party pip runtime dependencies (`pyproject.toml` keeps `dependencies = []`; stdlib + `gi.repository` only)

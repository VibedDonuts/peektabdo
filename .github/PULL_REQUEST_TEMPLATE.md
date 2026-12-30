## Summary
-

## Target Branch
- [ ] `dev` (features, fixes, refactors)
- [ ] `main` (release promotion from `dev`)

## Checklist
- [ ] `python3 -m compileall -q peektabdo` passes
- [ ] `python3 -m pytest -v` passes
- [ ] `bash -n install.sh` passes (if `install.sh` changed)
- [ ] GTK4 CSS parse check passes (if `style.css` changed)
- [ ] No secrets, databases, personal paths, or unrelated files included
- [ ] User-facing strings are wrapped in `_()` / `ngettext()` (English)

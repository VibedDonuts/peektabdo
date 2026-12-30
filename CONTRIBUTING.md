# Contributing to PeekTabDo

Thank you for your interest in contributing to **PeekTabDo**!

## Branch Workflow

- **`main`**: Stable release branch. Direct pushes should be avoided once the project is published.
- **`dev`**: Active development branch. Branch off `dev` for new features or fixes and open Pull Requests targeting `dev`.
- Releases are promoted by merging `dev` into `main` via Pull Request after CI passes.

## Local Setup

Install system dependencies on Linux Mint / Ubuntu / Debian (with `nala`):

```bash
sudo nala install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 libgtk4-layer-shell0 python3-dateutil python3-icalendar python3-aiohttp
```

Install the package in editable mode with development dependencies:

```bash
python3 -m pip install -e ".[dev]"
```

## Running Checks Before Opening a PR

```bash
python3 -m compileall -q peektabdo
python3 -m pytest -v
bash -n install.sh
```

If you modified `peektabdo/ui/style.css`, verify it parses cleanly under GTK 4:

```bash
python3 -c "import gi; gi.require_version('Gtk', '4.0'); from gi.repository import Gtk; p=Gtk.CssProvider(); errs=[]; p.connect('parsing-error', lambda _p, _s, e: errs.append(e.message)); p.load_from_path('peektabdo/ui/style.css'); assert not errs, errs; print('CSS OK')"
```

## Localization (i18n)

Wrap all user-facing strings in `_()` or `ngettext()` from `peektabdo.i18n`. Do not hardcode non-English strings in source files.

To regenerate the translation template:

```bash
xgettext --from-code=UTF-8 --language=Python \
  --keyword=_ --keyword=ngettext:1,2 \
  --package-name=PeekTabDo --package-version=0.1.0 \
  --copyright-holder=AtomicDonuts \
  -o po/peektabdo.pot $(find peektabdo -name '*.py' | sort)
```

## Code & Security Guidelines

- Keep author attribution as `AtomicDonuts` in project metadata and LICENSE.
- Never commit personal tokens, databases (`*.db`), sockets (`*.sock`), or local configuration files.
- Keep GTK 4 `Adw.PreferencesGroup` and `Adw.ActionRow` titles/subtitles escaped with `GLib.markup_escape_text()` when they may contain `&`, `<`, or `>`.
- Preserve restrictive permissions (`0700` directories, `0600` files) on user data and exported files.

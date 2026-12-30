"""Gettext-based internationalization helpers."""

from __future__ import annotations

import gettext
import locale
import os
from pathlib import Path
from typing import Optional

from .app_meta import GETTEXT_DOMAIN

_translation: gettext.NullTranslations = gettext.NullTranslations()


def _candidate_locale_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_dir = os.environ.get("PEEKTABDO_LOCALE_DIR")
    if env_dir:
        dirs.append(Path(env_dir))
    repo_po = Path(__file__).resolve().parent.parent / "po" / "locale"
    dirs.append(repo_po)
    xdg_data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    dirs.append(xdg_data_home / "locale")
    dirs.append(Path("/usr/share/locale"))
    return dirs


def setup_i18n(languages: Optional[list[str]] = None) -> gettext.NullTranslations:
    """Configure gettext translation catalog and return the active translator."""
    global _translation
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass

    for loc_dir in _candidate_locale_dirs():
        if not loc_dir.is_dir():
            continue
        try:
            trans = gettext.translation(
                GETTEXT_DOMAIN,
                localedir=str(loc_dir),
                languages=languages,
                fallback=False,
            )
            _translation = trans
            return _translation
        except FileNotFoundError:
            continue

    _translation = gettext.NullTranslations()
    return _translation


def _(message: str) -> str:
    """Translate a singular UI/CLI string."""
    return _translation.gettext(message)


def ngettext(singular: str, plural: str, n: int) -> str:
    """Translate a pluralizable UI/CLI string."""
    return _translation.ngettext(singular, plural, n)


setup_i18n()

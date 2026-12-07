"""The notes shown by Help → About, kept free of Qt so they can be tested."""
from __future__ import annotations

from .config import APP_AUTHOR, APP_INSPIRATION, APP_TITLE, APP_VERSION


def about_html() -> str:
    """Return the About box's rich text, including credits and inspiration."""
    return (
        f"<h3>{APP_TITLE} {APP_VERSION}</h3>"
        f"<p>A native Qt download manager for Linux with {APP_INSPIRATION}'s "
        "Download list and LinkGrabber.</p>"
        "<p>Multi-connection resumable HTTP downloads, yt-dlp for media sites, "
        "archive extraction, accounts, scheduler, clipboard grabbing and a tray "
        "icon. Built with PyQt6 / Qt Widgets.</p>"
        f"<p><b>Created by {APP_AUTHOR}.</b><br>"
        f"Inspired by {APP_INSPIRATION}.</p>"
        "<p>Config: <code>~/.config/jdlite</code></p>"
    )


__all__ = ["about_html"]

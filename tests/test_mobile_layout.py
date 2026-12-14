"""Small screens: the sidebar is a drawer opened from a top bar, and context
menus open where the pointer or finger is. The layout itself is checked in a
browser (no browser in this suite); these pin the pieces it relies on."""

import hashlib
import re
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "src" / "sandia" / "static"


def test_sidebar_is_a_drawer_on_small_screens(admin_client):
    html = admin_client.get("/").text
    nav = re.search(r'<nav id="sidebar" class="([^"]+)"', html).group(1).split()
    assert {"max-md:fixed", "max-md:-translate-x-full"} <= set(nav)
    assert 'id="nav-open"' in html and 'onclick="toggleNav(true)"' in html
    assert 'id="nav-backdrop"' in html
    assert "p-4 md:p-8" in html


def test_context_menu_uses_viewport_coordinates_and_long_press(admin_client):
    html = admin_client.get("/").text
    # The menu is position: fixed; pageX/pageY put it off screen on a scrolled page.
    assert "evt.pageX" not in html and "evt.pageY" not in html
    assert "evt.clientX" in html
    assert "touchstart" in html and "new MouseEvent('contextmenu'" in html


def test_stylesheet_url_changes_with_its_content(admin_client):
    html = admin_client.get("/").text
    digest = hashlib.sha256((STATIC / "app.css").read_bytes()).hexdigest()[:12]
    assert f"/static/app.css?v={digest}" in html

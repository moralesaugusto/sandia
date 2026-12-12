"""static/app.css is built ahead of time (scripts/build-css.sh); a class added
to a template without rebuilding would silently render unstyled."""

import re
from pathlib import Path

import sandia

ROOT = Path(sandia.__file__).parent
# Not Tailwind classes: hooks for scripts and the light-theme switch.
OWN_CLASSES = {"device-checkbox", "reservation-checkbox", "light"}
# Opacity on a color defined as var(--...) is something Tailwind cannot
# generate (it never did with the CDN either), so these classes have no effect.
VAR_COLOR_WITH_OPACITY = re.compile(r"(slate|pink|emerald|amber|red|sky)-\d+/\d+$")


def _css_classes() -> set[str]:
    css = (ROOT / "static" / "app.css").read_text()
    names = re.findall(r"\.((?:\\[0-9a-fA-F]{1,6} ?|\\.|[\w-])+)", css)
    unescape = lambda name: re.sub(r"\\(.)", r"\1", re.sub(r"\\([0-9a-fA-F]{1,6}) ?", lambda m: chr(int(m[1], 16)), name))
    return {unescape(name) for name in names}


def _template_classes() -> dict[str, str]:
    found = {}
    for path in (ROOT / "templates").rglob("*.html"):
        text = path.read_text()
        values = re.findall(r'class="([^"]*)"', text)
        values += re.findall(r"className\s*=\s*'([^']*)'", text)
        values += re.findall(r"classList\.(?:add|remove|toggle)\('([^']*)'", text)
        # icon(name, "w-4 h-4 ..."), unless the string is joined with more (~ ...)
        values += [m[1] for m in re.findall(r"icon\([^,()]+,\s*(['\"])([^'\"]*)\1\s*\)", text)]
        for value in values:
            # A class written next to a template expression is built at render time.
            value = re.sub(r"\{\{.*?\}\}|\{%.*?%\}", "\0", value)
            for name in value.split():
                if "\0" not in name and "{" not in name:
                    found.setdefault(name, path.name)
    return found


def test_every_class_in_the_templates_is_in_the_built_css():
    built = _css_classes()
    missing = {
        name: where
        for name, where in _template_classes().items()
        if name not in built and name not in OWN_CLASSES and not VAR_COLOR_WITH_OPACITY.search(name)
    }
    assert not missing, f"run scripts/build-css.sh; not in static/app.css: {missing}"

import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def _version() -> str:
    # In a source checkout the installed metadata is only refreshed by `uv sync`,
    # so after a `git pull` it lags behind the code. pyproject.toml is current.
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if pyproject.is_file():
        project = tomllib.loads(pyproject.read_text()).get("project", {})
        if project.get("name") == "sandia":
            return project["version"]
    try:
        return version("sandia")
    except PackageNotFoundError:
        return "0.0.0+unknown"


__version__ = _version()

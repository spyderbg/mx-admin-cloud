"""Unit tests for ``config get-strategy`` and ``config set-strategy``."""

import io
import json

import pytest
import requests
import typer
from typer.testing import CliRunner

from kiddo_cli import output
from kiddo_cli.commands import config_commands

_BASE_URL = "http://backend.invalid"
_STRATEGY_URL = f"{_BASE_URL}/internal/configurations/toy_service/strategy"
_HEADERS = {"Accept": "application/json", "Authorization": "Bearer fake-token"}


def _response(status: int, body: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.reason = "OK" if status == 200 else "Bad Request"
    response.url = _STRATEGY_URL
    response._content = json.dumps(body).encode()  # pylint: disable=protected-access
    return response


@pytest.fixture(name="backend")
def fixture_backend(monkeypatch):
    """Replace the HTTP calls: record each request and answer with ``backend["response"]``."""
    state = {"sent": [], "response": _response(200, {"strategy": "toy_strategy"})}

    def fake(method):
        def _call(url, **kwargs):
            state["sent"].append({"method": method, "url": url, **kwargs})
            return state["response"]

        return _call

    monkeypatch.setattr(requests, "get", fake("GET"))
    monkeypatch.setattr(requests, "put", fake("PUT"))
    # Set rather than delete, so a value written by --url is restored after the test.
    monkeypatch.setenv("BACKEND_URL", _BASE_URL)
    monkeypatch.delenv("KIDDO_TOKEN", raising=False)
    return state


@pytest.fixture(name="app")
def fixture_app():
    app = typer.Typer()
    config_commands.register(app)
    return app


def test_get_strategy_prints_response(app, backend):
    result = CliRunner().invoke(app, ["get-strategy", "toy_service", "--token", "fake-token"])

    assert result.exit_code == 0, result.output
    assert backend["sent"] == [
        {"method": "GET", "url": _STRATEGY_URL, "headers": _HEADERS, "params": None, "timeout": 30}
    ]
    assert json.loads(result.output) == {"strategy": "toy_strategy"}


def test_set_strategy_sends_value_unchanged(app, backend):
    backend["response"] = _response(200, {"strategy": "Made-Up Strategy"})

    result = CliRunner().invoke(
        app, ["set-strategy", "toy_service", "Made-Up Strategy", "--token", "fake-token"]
    )

    assert result.exit_code == 0, result.output
    assert backend["sent"] == [
        {
            "method": "PUT",
            "url": _STRATEGY_URL,
            "headers": _HEADERS,
            "json": {"strategy": "Made-Up Strategy"},
            "timeout": 30,
        }
    ]
    assert json.loads(result.output) == {"strategy": "Made-Up Strategy"}


@pytest.mark.parametrize(
    "args", [["get-strategy", "toy_service"], ["set-strategy", "toy_service", "toy_strategy"]]
)
def test_url_option_selects_backend(app, backend, args):
    result = CliRunner().invoke(
        app, [*args, "--url", "http://other.invalid", "--token", "fake-token"]
    )

    assert result.exit_code == 0, result.output
    assert backend["sent"][0]["url"] == (
        "http://other.invalid/internal/configurations/toy_service/strategy"
    )


def test_set_strategy_shows_backend_error(app, backend, monkeypatch):
    # The error box writes to the stderr bound at import time, which CliRunner does not capture.
    errors = io.StringIO()
    monkeypatch.setattr(output._box, "__defaults__", (errors,))  # pylint: disable=protected-access
    backend["response"] = _response(400, {"detail": "Unknown strategy: bogus"})

    result = CliRunner().invoke(
        app, ["set-strategy", "toy_service", "bogus", "--token", "fake-token"]
    )

    assert result.exit_code == 1
    assert "Request failed" in errors.getvalue()
    assert "400 Bad Request" in errors.getvalue()
    assert "Unknown strategy: bogus" in errors.getvalue()
    assert backend["sent"][0]["json"] == {"strategy": "bogus"}

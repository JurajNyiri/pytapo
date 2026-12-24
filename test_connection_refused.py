"""Offline tests: the camera refusing connections after dropping a session."""

import socket
from unittest import mock

import pytest
import requests

from pytapo.transport.pytapo.pytapo import pyTapo


def refused_error():
    """A real requests error from a port nobody listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    try:
        requests.get(f"http://127.0.0.1:{port}", timeout=2)
    except requests.ConnectionError as err:
        return err


def run(outcomes, connected=True):
    tapo = pyTapo("camera", 443, "user", "password", None, reuseSession=True)
    tapo._hasConnected = connected
    session = mock.Mock()
    session.request.side_effect = outcomes
    with mock.patch("requests.session", return_value=session), mock.patch(
        "time.sleep"
    ) as sleep:
        try:
            result = tapo._request("POST", "https://camera", data="{}")
        except requests.ConnectionError as err:
            result = err
    return result, [c.args[0] for c in sleep.call_args_list]


OK = mock.Mock(status_code=200, text="{}")


def test_waits_out_the_refusal_window():
    result, waits = run([refused_error()] * 4 + [OK])
    assert result is OK and waits == [1, 2, 4, 8]


def test_reset_followed_by_refusals():
    reset = requests.ConnectionError("Connection reset by peer")
    result, waits = run([reset] + [refused_error()] * 3 + [OK])
    assert result is OK and waits == [1, 1, 2, 4]


def test_gives_up_eventually():
    err = refused_error()
    result, waits = run([err] * 5)
    assert result is err and waits == [1, 2, 4, 8]


def test_fails_fast_if_never_connected():
    err = refused_error()
    result, waits = run([err], connected=False)
    assert result is err and waits == []

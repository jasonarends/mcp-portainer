"""Tests for the Portainer HTTP client."""

import struct

import httpx
import pytest
import respx

from mcp_portainer.client import PortainerClient, PortainerError, parse_docker_stream
from tests.conftest import API_KEY, PORTAINER_URL


# ---------------------------------------------------------------------------
# parse_docker_stream
# ---------------------------------------------------------------------------


def _make_frame(stream_type: int, payload: bytes) -> bytes:
    header = bytes([stream_type, 0, 0, 0]) + struct.pack(">I", len(payload))
    return header + payload


def test_parse_docker_stream_stdout():
    frame = _make_frame(1, b"hello stdout\n")
    assert parse_docker_stream(frame) == "hello stdout\n"


def test_parse_docker_stream_stderr():
    frame = _make_frame(2, b"error line\n")
    assert parse_docker_stream(frame) == "error line\n"


def test_parse_docker_stream_skips_stdin():
    frame = _make_frame(0, b"ignored\n")
    assert parse_docker_stream(frame) == ""


def test_parse_docker_stream_multiple_frames():
    data = _make_frame(1, b"line1\n") + _make_frame(2, b"line2\n")
    assert parse_docker_stream(data) == "line1\nline2\n"


def test_parse_docker_stream_truncated_header():
    assert parse_docker_stream(b"\x01\x00\x00") == ""


# ---------------------------------------------------------------------------
# PortainerClient — authentication
# ---------------------------------------------------------------------------


@respx.mock
@pytest.mark.asyncio
async def test_api_key_sent_in_header():
    client = PortainerClient(url=PORTAINER_URL, api_key=API_KEY)
    respx.get(f"{PORTAINER_URL}/api/status").mock(
        return_value=httpx.Response(200, json={"Version": "2.20.0"})
    )
    result = await client.get("/status")
    assert result["Version"] == "2.20.0"
    assert respx.calls.last.request.headers["x-api-key"] == API_KEY
    await client.aclose()


@respx.mock
@pytest.mark.asyncio
async def test_jwt_auth():
    client = PortainerClient(url=PORTAINER_URL, username="admin", password="secret")
    respx.post(f"{PORTAINER_URL}/api/auth").mock(
        return_value=httpx.Response(200, json={"jwt": "test.jwt.token"})
    )
    await client.authenticate()
    assert client._jwt == "test.jwt.token"

    respx.get(f"{PORTAINER_URL}/api/endpoints").mock(
        return_value=httpx.Response(200, json=[])
    )
    await client.get("/endpoints")
    assert respx.calls.last.request.headers["authorization"] == "Bearer test.jwt.token"
    await client.aclose()


@respx.mock
@pytest.mark.asyncio
async def test_auth_failure_raises():
    client = PortainerClient(url=PORTAINER_URL, username="admin", password="wrong")
    respx.post(f"{PORTAINER_URL}/api/auth").mock(
        return_value=httpx.Response(401, json={"message": "Invalid credentials"})
    )
    with pytest.raises(PortainerError) as exc:
        await client.authenticate()
    assert exc.value.status_code == 401
    await client.aclose()


# ---------------------------------------------------------------------------
# PortainerClient — HTTP methods
# ---------------------------------------------------------------------------


@respx.mock
@pytest.mark.asyncio
async def test_get_returns_json():
    client = PortainerClient(url=PORTAINER_URL, api_key=API_KEY)
    respx.get(f"{PORTAINER_URL}/api/endpoints").mock(
        return_value=httpx.Response(200, json=[{"Id": 1, "Name": "local"}])
    )
    result = await client.get("/endpoints")
    assert isinstance(result, list)
    assert result[0]["Id"] == 1
    await client.aclose()


@respx.mock
@pytest.mark.asyncio
async def test_post_returns_json():
    client = PortainerClient(url=PORTAINER_URL, api_key=API_KEY)
    respx.post(f"{PORTAINER_URL}/api/stacks/create/standalone/string").mock(
        return_value=httpx.Response(200, json={"Id": 42, "Name": "mystack"})
    )
    result = await client.post(
        "/stacks/create/standalone/string",
        params={"endpointId": 1},
        json={"name": "mystack", "stackFileContent": "version: '3'"},
    )
    assert result["Id"] == 42
    await client.aclose()


@respx.mock
@pytest.mark.asyncio
async def test_delete_404_raises():
    client = PortainerClient(url=PORTAINER_URL, api_key=API_KEY)
    respx.delete(f"{PORTAINER_URL}/api/stacks/99").mock(
        return_value=httpx.Response(404, json={"message": "not found"})
    )
    with pytest.raises(PortainerError) as exc:
        await client.delete("/stacks/99", params={"endpointId": 1})
    assert exc.value.status_code == 404
    await client.aclose()


@respx.mock
@pytest.mark.asyncio
async def test_get_bytes():
    client = PortainerClient(url=PORTAINER_URL, api_key=API_KEY)
    frame = _make_frame(1, b"log line\n")
    respx.get(f"{PORTAINER_URL}/api/endpoints/1/docker/containers/abc/logs").mock(
        return_value=httpx.Response(200, content=frame)
    )
    raw = await client.get_bytes("/endpoints/1/docker/containers/abc/logs")
    assert parse_docker_stream(raw) == "log line\n"
    await client.aclose()

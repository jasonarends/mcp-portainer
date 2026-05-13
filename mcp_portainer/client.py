import struct
from typing import Any

import httpx


class PortainerError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        super().__init__(f"Portainer API error {status_code}: {message}")


def parse_docker_stream(data: bytes) -> str:
    """Parse Docker's multiplexed stream format (8-byte header + payload per frame)."""
    output: list[str] = []
    offset = 0
    while offset + 8 <= len(data):
        header = data[offset : offset + 8]
        stream_type = header[0]  # 1=stdout, 2=stderr
        size = struct.unpack(">I", header[4:8])[0]
        offset += 8
        payload = data[offset : offset + size]
        offset += size
        if stream_type in (1, 2):
            output.append(payload.decode("utf-8", errors="replace"))
    return "".join(output)


class PortainerClient:
    def __init__(
        self,
        url: str,
        api_key: str = "",
        username: str = "",
        password: str = "",
        verify_ssl: bool = True,
        timeout: int = 30,
    ) -> None:
        self._url = url.rstrip("/")
        self._api_key = api_key
        self._username = username
        self._password = password
        self._jwt: str | None = None
        self._http = httpx.AsyncClient(
            base_url=f"{self._url}/api",
            verify=verify_ssl,
            timeout=timeout,
        )

    def _auth_headers(self) -> dict[str, str]:
        if self._api_key:
            return {"X-API-Key": self._api_key}
        if self._jwt:
            return {"Authorization": f"Bearer {self._jwt}"}
        return {}

    async def authenticate(self) -> None:
        """Exchange username/password for a JWT token."""
        resp = await self._http.post(
            "/auth",
            json={"username": self._username, "password": self._password},
        )
        if resp.status_code != 200:
            raise PortainerError(resp.status_code, resp.text)
        self._jwt = resp.json()["jwt"]

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {**self._auth_headers(), **kwargs.pop("headers", {})}
        resp = await self._http.request(method, path, headers=headers, **kwargs)
        if resp.status_code >= 400:
            raise PortainerError(resp.status_code, resp.text)
        return resp

    async def get(self, path: str, **kwargs: Any) -> Any:
        resp = await self._request("GET", path, **kwargs)
        return resp.json() if resp.content else None

    async def post(self, path: str, **kwargs: Any) -> Any:
        resp = await self._request("POST", path, **kwargs)
        return resp.json() if resp.content else None

    async def put(self, path: str, **kwargs: Any) -> Any:
        resp = await self._request("PUT", path, **kwargs)
        return resp.json() if resp.content else None

    async def delete(self, path: str, **kwargs: Any) -> Any:
        resp = await self._request("DELETE", path, **kwargs)
        return resp.json() if resp.content else None

    async def get_bytes(self, path: str, **kwargs: Any) -> bytes:
        resp = await self._request("GET", path, **kwargs)
        return resp.content

    async def post_bytes(self, path: str, **kwargs: Any) -> bytes:
        resp = await self._request("POST", path, **kwargs)
        return resp.content

    async def aclose(self) -> None:
        await self._http.aclose()

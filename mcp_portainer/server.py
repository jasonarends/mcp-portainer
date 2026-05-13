"""MCP server exposing Portainer API as tools for AI clients and IDEs."""

from contextlib import asynccontextmanager

from fastmcp import Context, FastMCP

from .client import PortainerClient, PortainerError, parse_docker_stream
from .config import settings

_client: PortainerClient | None = None


def _get_client() -> PortainerClient:
    if _client is None:
        raise RuntimeError("Portainer client is not initialized. Ensure PORTAINER_URL is set.")
    return _client


def _env_list(env_vars: dict[str, str] | None) -> list[dict[str, str]]:
    """Convert a plain dict to Portainer's [{name, value}] env format."""
    if not env_vars:
        return []
    return [{"name": k, "value": v} for k, v in env_vars.items()]


@asynccontextmanager
async def _lifespan(server: FastMCP):
    global _client
    if not settings.url:
        raise ValueError("PORTAINER_URL environment variable is required.")
    if not settings.has_credentials():
        raise ValueError(
            "Authentication required: set PORTAINER_API_KEY or PORTAINER_USERNAME + PORTAINER_PASSWORD."
        )
    _client = PortainerClient(
        url=settings.url,
        api_key=settings.api_key,
        username=settings.username,
        password=settings.password,
        verify_ssl=settings.verify_ssl,
        timeout=settings.timeout,
    )
    if not settings.api_key:
        await _client.authenticate()
    try:
        yield
    finally:
        await _client.aclose()
        _client = None


mcp = FastMCP(
    name="Portainer",
    instructions="""
Manage Docker environments, stacks, and containers via Portainer.

Typical workflow:
1. Call `portainer_status` to verify connectivity and check the Portainer version.
2. Call `list_environments` to discover available Docker environments and their IDs.
3. Use the `environment_id` from step 2 in all container/image/network/volume calls.
4. Stack operations only need a `stack_id` (from `list_stacks`); the environment is embedded.

All destructive operations (delete, remove, stop) require explicit parameters — there is no
undo, so confirm with the user before calling them.
""",
    lifespan=_lifespan,
)


# ---------------------------------------------------------------------------
# System
# ---------------------------------------------------------------------------


@mcp.tool()
async def portainer_status() -> dict:
    """Get Portainer instance status, version, and instance ID."""
    client = _get_client()
    try:
        status = await client.get("/system/status")
        version = await client.get("/system/version")
        return {**status, **version}
    except PortainerError:
        # Older Portainer versions use /status
        status = await client.get("/status")
        return status


@mcp.tool()
async def portainer_settings() -> dict:
    """Get current Portainer settings (admin only)."""
    return await _get_client().get("/settings")


# ---------------------------------------------------------------------------
# Environments (Docker endpoints)
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_environments() -> list[dict]:
    """List all Docker environments registered in Portainer."""
    envs = await _get_client().get("/endpoints")
    return [
        {
            "id": e["Id"],
            "name": e["Name"],
            "type": e.get("Type"),
            "status": e.get("Status"),
            "url": e.get("URL", ""),
            "group_id": e.get("GroupId"),
            "public_url": e.get("PublicURL", ""),
        }
        for e in (envs or [])
    ]


@mcp.tool()
async def get_environment(environment_id: int) -> dict:
    """Get detailed information about a specific Docker environment."""
    e = await _get_client().get(f"/endpoints/{environment_id}")
    return {
        "id": e["Id"],
        "name": e["Name"],
        "type": e.get("Type"),
        "status": e.get("Status"),
        "url": e.get("URL", ""),
        "public_url": e.get("PublicURL", ""),
        "tls": e.get("TLSConfig", {}),
        "agent_version": e.get("Agent", {}).get("Version", ""),
        "snapshots": e.get("Snapshots", []),
    }


# ---------------------------------------------------------------------------
# Stacks
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_stacks(environment_id: int | None = None) -> list[dict]:
    """
    List all Portainer stacks. Optionally filter by environment_id.
    Returns name, status, creation date, and environment for each stack.
    """
    params = {}
    if environment_id is not None:
        params["filters"] = f'{{"EndpointID":{environment_id}}}'
    stacks = await _get_client().get("/stacks", params=params)
    return [
        {
            "id": s["Id"],
            "name": s["Name"],
            "status": s.get("Status"),  # 1=active, 2=inactive
            "environment_id": s.get("EndpointId"),
            "type": s.get("Type"),
            "creation_date": s.get("CreationDate"),
            "update_date": s.get("UpdateDate"),
            "created_by": s.get("CreatedBy", ""),
        }
        for s in (stacks or [])
    ]


@mcp.tool()
async def get_stack(stack_id: int) -> dict:
    """Get detailed information about a stack, including its compose file content."""
    client = _get_client()
    stack = await client.get(f"/stacks/{stack_id}")
    file_resp = await client.get(f"/stacks/{stack_id}/file")
    return {
        "id": stack["Id"],
        "name": stack["Name"],
        "status": stack.get("Status"),
        "environment_id": stack.get("EndpointId"),
        "env": stack.get("Env", []),
        "compose_content": file_resp.get("StackFileContent", "") if file_resp else "",
    }


@mcp.tool()
async def create_stack(
    environment_id: int,
    name: str,
    compose_content: str,
    env_vars: dict[str, str] | None = None,
) -> dict:
    """
    Create a new stack from a Docker Compose file string.

    Args:
        environment_id: Target Docker environment ID.
        name: Unique stack name.
        compose_content: Full docker-compose.yml content as a string.
        env_vars: Optional environment variables for the stack (key/value dict).
    """
    result = await _get_client().post(
        "/stacks/create/standalone/string",
        params={"endpointId": environment_id},
        json={
            "name": name,
            "stackFileContent": compose_content,
            "env": _env_list(env_vars),
        },
    )
    return {"id": result["Id"], "name": result["Name"], "status": result.get("Status")}


@mcp.tool()
async def create_stack_from_git(
    environment_id: int,
    name: str,
    repo_url: str,
    compose_path: str = "docker-compose.yml",
    branch: str = "main",
    env_vars: dict[str, str] | None = None,
) -> dict:
    """
    Create a new stack from a Git repository.

    Args:
        environment_id: Target Docker environment ID.
        name: Unique stack name.
        repo_url: Git repository URL (e.g. https://github.com/org/repo).
        compose_path: Path to the compose file within the repo.
        branch: Git branch to use.
        env_vars: Optional environment variables for the stack (key/value dict).
    """
    result = await _get_client().post(
        "/stacks/create/standalone/repository",
        params={"endpointId": environment_id},
        json={
            "name": name,
            "repositoryURL": repo_url,
            "repositoryReferenceName": f"refs/heads/{branch}",
            "composeFile": compose_path,
            "env": _env_list(env_vars),
        },
    )
    return {"id": result["Id"], "name": result["Name"], "status": result.get("Status")}


@mcp.tool()
async def update_stack(
    stack_id: int,
    environment_id: int,
    compose_content: str,
    env_vars: dict[str, str] | None = None,
    prune: bool = False,
    pull_image: bool = True,
) -> dict:
    """
    Update an existing stack's compose file and/or environment variables.

    Args:
        stack_id: ID of the stack to update.
        environment_id: Environment the stack belongs to.
        compose_content: New docker-compose.yml content.
        env_vars: New environment variables (replaces existing).
        prune: Remove containers that are no longer defined in the compose file.
        pull_image: Pull latest images before redeploying.
    """
    result = await _get_client().put(
        f"/stacks/{stack_id}",
        params={"endpointId": environment_id},
        json={
            "stackFileContent": compose_content,
            "env": _env_list(env_vars),
            "prune": prune,
            "pullImage": pull_image,
        },
    )
    return {"id": result["Id"], "name": result["Name"], "status": result.get("Status")}


@mcp.tool()
async def redeploy_stack(
    stack_id: int,
    environment_id: int,
    pull_image: bool = True,
    prune: bool = False,
) -> str:
    """
    Redeploy a stack (pull latest images and restart services).

    Args:
        stack_id: ID of the stack to redeploy.
        environment_id: Environment the stack belongs to.
        pull_image: Pull latest images before restarting.
        prune: Remove containers no longer defined in compose.
    """
    stack = await _get_client().get(f"/stacks/{stack_id}")
    await _get_client().put(
        f"/stacks/{stack_id}",
        params={"endpointId": environment_id},
        json={
            "stackFileContent": stack.get("StackFileContent", ""),
            "env": stack.get("Env", []),
            "prune": prune,
            "pullImage": pull_image,
        },
    )
    return f"Stack {stack_id} redeployed successfully."


@mcp.tool()
async def start_stack(stack_id: int) -> str:
    """Start a stopped stack and all its services."""
    await _get_client().post(f"/stacks/{stack_id}/start")
    return f"Stack {stack_id} started."


@mcp.tool()
async def stop_stack(stack_id: int) -> str:
    """Stop a running stack and all its services."""
    await _get_client().post(f"/stacks/{stack_id}/stop")
    return f"Stack {stack_id} stopped."


@mcp.tool()
async def delete_stack(stack_id: int, environment_id: int) -> str:
    """
    Permanently delete a stack and remove its containers.

    Args:
        stack_id: ID of the stack to delete.
        environment_id: Environment the stack belongs to (required by Portainer).
    """
    await _get_client().delete(f"/stacks/{stack_id}", params={"endpointId": environment_id})
    return f"Stack {stack_id} deleted."


# ---------------------------------------------------------------------------
# Containers
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_containers(environment_id: int, all_containers: bool = False) -> list[dict]:
    """
    List containers on a Docker environment.

    Args:
        environment_id: Docker environment ID.
        all_containers: Include stopped containers (default: running only).
    """
    data = await _get_client().get(
        f"/endpoints/{environment_id}/docker/containers/json",
        params={"all": int(all_containers)},
    )
    return [
        {
            "id": c["Id"][:12],
            "full_id": c["Id"],
            "names": [n.lstrip("/") for n in c.get("Names", [])],
            "image": c.get("Image", ""),
            "status": c.get("Status", ""),
            "state": c.get("State", ""),
            "created": c.get("Created"),
            "ports": c.get("Ports", []),
        }
        for c in (data or [])
    ]


@mcp.tool()
async def get_container(environment_id: int, container_id: str) -> dict:
    """
    Inspect a container and return its full configuration and state.

    Args:
        environment_id: Docker environment ID.
        container_id: Container ID or name.
    """
    c = await _get_client().get(
        f"/endpoints/{environment_id}/docker/containers/{container_id}/json"
    )
    return {
        "id": c["Id"][:12],
        "full_id": c["Id"],
        "name": c.get("Name", "").lstrip("/"),
        "image": c.get("Config", {}).get("Image", ""),
        "status": c.get("State", {}).get("Status", ""),
        "running": c.get("State", {}).get("Running", False),
        "started_at": c.get("State", {}).get("StartedAt", ""),
        "finished_at": c.get("State", {}).get("FinishedAt", ""),
        "restart_policy": c.get("HostConfig", {}).get("RestartPolicy", {}),
        "env": c.get("Config", {}).get("Env", []),
        "ports": c.get("NetworkSettings", {}).get("Ports", {}),
        "mounts": [
            {"source": m.get("Source", ""), "destination": m.get("Destination", ""), "mode": m.get("Mode", "")}
            for m in c.get("Mounts", [])
        ],
        "network": list((c.get("NetworkSettings") or {}).get("Networks", {}).keys()),
    }


@mcp.tool()
async def start_container(environment_id: int, container_id: str) -> str:
    """Start a stopped container."""
    await _get_client().post(
        f"/endpoints/{environment_id}/docker/containers/{container_id}/start"
    )
    return f"Container {container_id} started."


@mcp.tool()
async def stop_container(environment_id: int, container_id: str, timeout: int = 10) -> str:
    """
    Stop a running container gracefully.

    Args:
        environment_id: Docker environment ID.
        container_id: Container ID or name.
        timeout: Seconds to wait before killing (default: 10).
    """
    await _get_client().post(
        f"/endpoints/{environment_id}/docker/containers/{container_id}/stop",
        params={"t": timeout},
    )
    return f"Container {container_id} stopped."


@mcp.tool()
async def restart_container(environment_id: int, container_id: str, timeout: int = 10) -> str:
    """Restart a container."""
    await _get_client().post(
        f"/endpoints/{environment_id}/docker/containers/{container_id}/restart",
        params={"t": timeout},
    )
    return f"Container {container_id} restarted."


@mcp.tool()
async def remove_container(
    environment_id: int,
    container_id: str,
    force: bool = False,
    remove_volumes: bool = False,
) -> str:
    """
    Remove (delete) a container.

    Args:
        environment_id: Docker environment ID.
        container_id: Container ID or name.
        force: Force remove even if running.
        remove_volumes: Also remove associated anonymous volumes.
    """
    await _get_client().delete(
        f"/endpoints/{environment_id}/docker/containers/{container_id}",
        params={"force": int(force), "v": int(remove_volumes)},
    )
    return f"Container {container_id} removed."


@mcp.tool()
async def get_container_logs(
    environment_id: int,
    container_id: str,
    tail: int = 100,
    timestamps: bool = False,
    stderr: bool = True,
    stdout: bool = True,
) -> str:
    """
    Fetch recent log output from a container.

    Args:
        environment_id: Docker environment ID.
        container_id: Container ID or name.
        tail: Number of lines from the end (default: 100).
        timestamps: Prefix each line with a timestamp.
        stderr: Include stderr output.
        stdout: Include stdout output.
    """
    raw = await _get_client().get_bytes(
        f"/endpoints/{environment_id}/docker/containers/{container_id}/logs",
        params={
            "stdout": int(stdout),
            "stderr": int(stderr),
            "tail": tail,
            "timestamps": int(timestamps),
        },
    )
    # Try Docker multiplexed stream format first; fall back to raw text
    parsed = parse_docker_stream(raw)
    return parsed if parsed else raw.decode("utf-8", errors="replace")


@mcp.tool()
async def exec_command(
    environment_id: int,
    container_id: str,
    command: str,
    user: str = "",
) -> str:
    """
    Execute a shell command inside a running container and return the output.

    Args:
        environment_id: Docker environment ID.
        container_id: Container ID or name.
        command: Shell command to run (executed via /bin/sh -c).
        user: Optional user to run the command as (e.g. "root").
    """
    client = _get_client()
    body: dict = {
        "AttachStdout": True,
        "AttachStderr": True,
        "Tty": False,
        "Cmd": ["/bin/sh", "-c", command],
    }
    if user:
        body["User"] = user
    exec_resp = await client.post(
        f"/endpoints/{environment_id}/docker/containers/{container_id}/exec",
        json=body,
    )
    exec_id = exec_resp["Id"]
    raw = await client.post_bytes(
        f"/endpoints/{environment_id}/docker/exec/{exec_id}/start",
        json={"Detach": False, "Tty": False},
    )
    return parse_docker_stream(raw) or raw.decode("utf-8", errors="replace")


@mcp.tool()
async def get_container_stats(environment_id: int, container_id: str) -> dict:
    """
    Get a snapshot of CPU, memory, and network stats for a container.

    Args:
        environment_id: Docker environment ID.
        container_id: Container ID or name.
    """
    data = await _get_client().get(
        f"/endpoints/{environment_id}/docker/containers/{container_id}/stats",
        params={"stream": 0},
    )
    cpu_delta = data["cpu_stats"]["cpu_usage"]["total_usage"] - data["precpu_stats"]["cpu_usage"]["total_usage"]
    system_delta = data["cpu_stats"].get("system_cpu_usage", 0) - data["precpu_stats"].get("system_cpu_usage", 0)
    num_cpus = data["cpu_stats"].get("online_cpus", len(data["cpu_stats"]["cpu_usage"].get("percpu_usage", [1])))
    cpu_pct = (cpu_delta / system_delta) * num_cpus * 100.0 if system_delta > 0 else 0.0

    mem = data.get("memory_stats", {})
    mem_usage = mem.get("usage", 0)
    mem_limit = mem.get("limit", 1)

    net_totals: dict[str, int] = {"rx_bytes": 0, "tx_bytes": 0}
    for iface in (data.get("networks") or {}).values():
        net_totals["rx_bytes"] += iface.get("rx_bytes", 0)
        net_totals["tx_bytes"] += iface.get("tx_bytes", 0)

    return {
        "cpu_percent": round(cpu_pct, 2),
        "memory_usage_mb": round(mem_usage / 1024 / 1024, 2),
        "memory_limit_mb": round(mem_limit / 1024 / 1024, 2),
        "memory_percent": round((mem_usage / mem_limit) * 100, 2) if mem_limit else 0,
        "network_rx_mb": round(net_totals["rx_bytes"] / 1024 / 1024, 2),
        "network_tx_mb": round(net_totals["tx_bytes"] / 1024 / 1024, 2),
    }


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_images(environment_id: int) -> list[dict]:
    """List all Docker images on an environment."""
    data = await _get_client().get(
        f"/endpoints/{environment_id}/docker/images/json",
        params={"all": 0},
    )
    return [
        {
            "id": img["Id"].split(":")[1][:12] if ":" in img["Id"] else img["Id"][:12],
            "tags": img.get("RepoTags") or [],
            "size_mb": round(img.get("Size", 0) / 1024 / 1024, 1),
            "created": img.get("Created"),
        }
        for img in (data or [])
    ]


@mcp.tool()
async def pull_image(environment_id: int, image: str, tag: str = "latest") -> str:
    """
    Pull a Docker image on an environment.

    Args:
        environment_id: Docker environment ID.
        image: Image name (e.g. "nginx", "postgres", "myregistry.io/myapp").
        tag: Image tag (default: "latest").
    """
    raw = await _get_client().post_bytes(
        f"/endpoints/{environment_id}/docker/images/create",
        params={"fromImage": image, "tag": tag},
    )
    # Response is a stream of JSON progress events; check the last one for errors
    lines = [ln for ln in raw.decode("utf-8", errors="replace").strip().splitlines() if ln]
    if lines:
        import json
        try:
            last = json.loads(lines[-1])
            if "error" in last:
                return f"Pull failed: {last['error']}"
        except json.JSONDecodeError:
            pass
    return f"Image {image}:{tag} pulled successfully."


@mcp.tool()
async def remove_image(
    environment_id: int,
    image_id: str,
    force: bool = False,
) -> str:
    """
    Remove a Docker image from an environment.

    Args:
        environment_id: Docker environment ID.
        image_id: Image ID or tag (e.g. "nginx:latest" or short ID).
        force: Force remove even if containers reference it.
    """
    await _get_client().delete(
        f"/endpoints/{environment_id}/docker/images/{image_id}",
        params={"force": int(force)},
    )
    return f"Image {image_id} removed."


# ---------------------------------------------------------------------------
# Networks
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_networks(environment_id: int) -> list[dict]:
    """List all Docker networks on an environment."""
    data = await _get_client().get(f"/endpoints/{environment_id}/docker/networks")
    return [
        {
            "id": n["Id"][:12],
            "name": n.get("Name", ""),
            "driver": n.get("Driver", ""),
            "scope": n.get("Scope", ""),
            "internal": n.get("Internal", False),
            "attachable": n.get("Attachable", False),
        }
        for n in (data or [])
    ]


@mcp.tool()
async def create_network(
    environment_id: int,
    name: str,
    driver: str = "bridge",
    internal: bool = False,
    attachable: bool = True,
) -> dict:
    """
    Create a Docker network on an environment.

    Args:
        environment_id: Docker environment ID.
        name: Network name.
        driver: Network driver ("bridge", "overlay", "host", etc.).
        internal: Restrict external access to the network.
        attachable: Allow containers to attach to the network.
    """
    result = await _get_client().post(
        f"/endpoints/{environment_id}/docker/networks/create",
        json={"Name": name, "Driver": driver, "Internal": internal, "Attachable": attachable},
    )
    return {"id": result.get("Id", "")[:12], "name": name, "driver": driver}


@mcp.tool()
async def remove_network(environment_id: int, network_id: str) -> str:
    """Remove a Docker network. The network must have no active endpoints."""
    await _get_client().delete(f"/endpoints/{environment_id}/docker/networks/{network_id}")
    return f"Network {network_id} removed."


# ---------------------------------------------------------------------------
# Volumes
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_volumes(environment_id: int) -> list[dict]:
    """List all Docker volumes on an environment."""
    data = await _get_client().get(f"/endpoints/{environment_id}/docker/volumes")
    volumes = (data or {}).get("Volumes") or []
    return [
        {
            "name": v.get("Name", ""),
            "driver": v.get("Driver", ""),
            "mountpoint": v.get("Mountpoint", ""),
            "scope": v.get("Scope", ""),
            "created_at": v.get("CreatedAt", ""),
        }
        for v in volumes
    ]


@mcp.tool()
async def create_volume(environment_id: int, name: str, driver: str = "local") -> dict:
    """
    Create a Docker volume on an environment.

    Args:
        environment_id: Docker environment ID.
        name: Volume name.
        driver: Volume driver (default: "local").
    """
    result = await _get_client().post(
        f"/endpoints/{environment_id}/docker/volumes/create",
        json={"Name": name, "Driver": driver},
    )
    return {"name": result.get("Name", ""), "driver": result.get("Driver", ""), "mountpoint": result.get("Mountpoint", "")}


@mcp.tool()
async def remove_volume(environment_id: int, volume_name: str, force: bool = False) -> str:
    """
    Remove a Docker volume. Volume must not be in use.

    Args:
        environment_id: Docker environment ID.
        volume_name: Volume name.
        force: Force remove even if in use.
    """
    await _get_client().delete(
        f"/endpoints/{environment_id}/docker/volumes/{volume_name}",
        params={"force": int(force)},
    )
    return f"Volume {volume_name} removed."


# ---------------------------------------------------------------------------
# Users & Teams (admin operations)
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_users() -> list[dict]:
    """List all Portainer users (admin only)."""
    data = await _get_client().get("/users")
    return [
        {
            "id": u["Id"],
            "username": u.get("Username", ""),
            "role": u.get("Role"),  # 1=admin, 2=standard
        }
        for u in (data or [])
    ]


@mcp.tool()
async def create_user(username: str, password: str, role: int = 2) -> dict:
    """
    Create a new Portainer user (admin only).

    Args:
        username: Login username.
        password: Initial password.
        role: 1 for administrator, 2 for standard user (default: 2).
    """
    result = await _get_client().post(
        "/users",
        json={"username": username, "password": password, "role": role},
    )
    return {"id": result["Id"], "username": result.get("Username", ""), "role": result.get("Role")}


@mcp.tool()
async def delete_user(user_id: int) -> str:
    """Delete a Portainer user (admin only)."""
    await _get_client().delete(f"/users/{user_id}")
    return f"User {user_id} deleted."


@mcp.tool()
async def list_teams() -> list[dict]:
    """List all Portainer teams (admin only)."""
    data = await _get_client().get("/teams")
    return [{"id": t["Id"], "name": t.get("Name", "")} for t in (data or [])]


@mcp.tool()
async def create_team(name: str) -> dict:
    """Create a new Portainer team (admin only)."""
    result = await _get_client().post("/teams", json={"name": name})
    return {"id": result["Id"], "name": result.get("Name", "")}


# ---------------------------------------------------------------------------
# Registries
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_registries() -> list[dict]:
    """List all configured container registries in Portainer."""
    data = await _get_client().get("/registries")
    return [
        {
            "id": r["Id"],
            "name": r.get("Name", ""),
            "type": r.get("Type"),
            "url": r.get("URL", ""),
        }
        for r in (data or [])
    ]


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_webhooks() -> list[dict]:
    """List all Portainer webhooks (used for automated stack/service updates)."""
    data = await _get_client().get("/webhooks")
    return [
        {
            "id": w["Id"],
            "token": w.get("Token", ""),
            "resource_id": w.get("ResourceID", ""),
            "environment_id": w.get("EndpointID"),
        }
        for w in (data or [])
    ]


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

"""MCP server: lets an AI assistant drive SyncPlex on behalf of a user.

Clients authenticate with an API key created in the settings page:
    Authorization: Bearer spx_...
Every tool acts as the Plex user who owns the key, with the same rights as the web interface.
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

import api_keys
import download_manager as dl
import file_manager as fm
import plex_service as plex
import subscriptions as subs

log = logging.getLogger("syncplex.mcp")

MAX_KEYS_PER_CALL = 2000

mcp = FastMCP(
    "SyncPlex",
    instructions=(
        "SyncPlex copies media from Plex servers shared with the user onto the user's own server. "
        "Typical flow: search, then queue_download with the keys returned by search, then check queue_status. "
        "A show or season key queues all its episodes. Use subscriptions to keep downloading new episodes "
        "of a series, or anything whose title matches a regular expression."
    ),
    streamable_http_path="/",
    stateless_http=True,
    json_response=True,
    # Every request needs a Bearer key, and the app is served under whatever hostname the user's
    # reverse proxy exposes, so the default localhost-only Host check would reject real deployments.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


class BearerAuth:
    """Rejects any request to the MCP endpoint that does not carry a valid API key."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            header = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            if not header.startswith("Bearer ") or not api_keys.store.verify(header[7:].strip()):
                response = JSONResponse(
                    {"detail": "Missing or invalid API key"},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Bearer realm="syncplex"'},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def asgi_app():
    """The MCP endpoint, to be mounted under /mcp. Its session manager must run during the app lifespan."""
    return BearerAuth(mcp.streamable_http_app())


def _caller(ctx: Context) -> dict:
    request = ctx.request_context.request
    header = request.headers.get("authorization", "") if request else ""
    record = api_keys.store.verify(header[7:].strip()) if header.startswith("Bearer ") else None
    if not record:
        raise PermissionError("Missing or invalid API key")
    return record


def _slim(item: dict) -> dict:
    keys = ("key", "server_id", "server_name", "type", "title", "subtitle", "year", "resolution", "size")
    return {k: item.get(k) for k in keys}


def _all_servers(token):
    return [s["id"] for s in plex.list_servers(token)]


# ---------------------------------------------------------------- browsing

@mcp.tool()
def list_servers(ctx: Context) -> list[dict]:
    """List the Plex servers the user can access (their own and the ones shared with them), with id and online state."""
    user = _caller(ctx)
    return [
        {"id": s["id"], "name": s["name"], "owner": s["owner"], "online": s["online"]}
        for s in plex.list_servers(user["token"])
    ]


@mcp.tool()
def search(query: str, ctx: Context, server_id: str = "") -> list[dict]:
    """Search movies and TV shows across all accessible servers, or on one server when server_id is given.
    Each result has a `key` to pass to queue_download or create_subscription."""
    user = _caller(ctx)
    query = query.strip()
    if not query:
        raise ValueError("The query is empty")
    servers = [server_id] if server_id else _all_servers(user["token"])

    def one(sid):
        try:
            return plex.search(user["token"], sid, query)
        except plex.PlexError as e:
            log.info("Search skipped on %s: %s", sid, e)
            return []

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one, servers))
    return [_slim(item) for group in results for item in group]


@mcp.tool()
def get_item(server_id: str, key: str, ctx: Context) -> dict:
    """Details of one movie, show, season or episode: summary, genres, audio and subtitle languages, file name."""
    user = _caller(ctx)
    item = plex.get_item(user["token"], server_id, int(key))
    return {**_slim(item), "summary": item.get("summary"), "genres": item.get("genres"),
            "audio": item.get("audio"), "subtitles": item.get("subtitles"), "file": item.get("file")}


@mcp.tool()
def list_children(server_id: str, key: str, ctx: Context) -> dict:
    """Seasons of a show, or episodes of a season. Each child has its own key."""
    user = _caller(ctx)
    children = plex.list_children(user["token"], server_id, int(key))
    return {"title": children["title"], "items": [_slim(i) for i in children["items"]]}


# ---------------------------------------------------------------- downloads

@mcp.tool()
def queue_download(server_id: str, keys: list[str], ctx: Context) -> dict:
    """Copy items from a server to SyncPlex's download folder. Shows and seasons are expanded to their episodes.
    Items already on disk or already queued are skipped. Returns the queued and skipped counts."""
    user = _caller(ctx)
    if not keys or len(keys) > MAX_KEYS_PER_CALL:
        raise ValueError(f"Give between 1 and {MAX_KEYS_PER_CALL} keys")
    return dl.queue_media(user["token"], server_id, [str(k) for k in keys], user["username"])


@mcp.tool()
def queue_status(ctx: Context) -> dict:
    """Download queue: whether it is paused, how many items are waiting or running, and the latest tasks."""
    _caller(ctx)
    status = dl.manager.status()
    tasks = [
        {"id": t["id"], "title": t["title"], "status": t["status"], "progress": t["progress"], "error": t["error"]}
        for t in status["tasks"][:100]
    ]
    return {"paused": status["paused"], "queued": status["queued"], "active": status["active"], "tasks": tasks}


@mcp.tool()
def queue_action(task_id: str, action: Literal["cancel", "retry", "remove"], ctx: Context) -> dict:
    """Cancel a running or waiting download, retry a failed or cancelled one, or remove a task from the list."""
    _caller(ctx)
    actions = {"cancel": dl.manager.cancel, "retry": dl.manager.retry, "remove": dl.manager.remove}
    try:
        actions[action](task_id)
    except KeyError:
        raise ValueError("Unknown task id")
    return {"status": "ok"}


# ---------------------------------------------------------------- files

@mcp.tool()
def list_files(ctx: Context, path: str = "") -> dict:
    """List the files and folders of the download folder. `path` is relative to it, empty for the root."""
    _caller(ctx)
    return fm.list_directory(path)


@mcp.tool()
def delete_files(paths: list[str], ctx: Context) -> dict:
    """Delete files or folders from the download folder. Paths are relative to it, as returned by list_files.
    This cannot be undone."""
    user = _caller(ctx)
    log.info("%s deleted %s (via MCP)", user["username"], paths)
    return fm.delete_items(paths)


@mcp.tool()
def storage(ctx: Context) -> dict:
    """Disk usage of the download folder."""
    _caller(ctx)
    return fm.storage()


# ---------------------------------------------------------------- subscriptions

@mcp.tool()
def list_subscriptions(ctx: Context) -> list[dict]:
    """Subscriptions of the user, with when they last ran and how many items they queued."""
    user = _caller(ctx)
    return subs.store.list_for(user["user_id"])


@mcp.tool()
def create_subscription(
    kind: Literal["series", "regex"],
    ctx: Context,
    server_id: str = "",
    key: str = "",
    pattern: str = "",
) -> dict:
    """Subscribe to new content, checked periodically.
    kind="series": follow a TV show. Pass server_id and the show key (from search). Every episode not on disk yet is queued, including future ones.
    kind="regex": pattern is a case-insensitive regular expression matched against movie and show titles on every accessible server (e.g. "Harry Potter"). A matching movie is queued; a matching show queues all its episodes."""
    user = _caller(ctx)
    return subs.create(user, kind, server_id=server_id, key=key, pattern=pattern)


@mcp.tool()
def delete_subscription(subscription_id: str, ctx: Context) -> dict:
    """Stop a subscription. Files already downloaded are kept."""
    user = _caller(ctx)
    if not subs.store.delete(subscription_id, user["user_id"]):
        raise ValueError("Unknown subscription id")
    return {"status": "ok"}

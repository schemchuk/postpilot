"""Buffer's API, only what one TikTok video needs (ADR 031).

Docs: https://developers.buffer.com. GraphQL answers its own errors with HTTP 200, so
the body decides. Messages carry only fixed text and short codes: they reach public logs.
"""

import re
from base64 import b64encode
from dataclasses import dataclass
from datetime import datetime

import httpx

_API = "https://api.buffer.com"
_UPLOADS = "https://uploads.buffer.com/uploads"
_ID = re.compile(r"[\w-]{1,100}", re.ASCII)
_CODE = re.compile(r"\w{1,64}", re.ASCII)
# Buffer writes the link without "www" (seen live 2026-12-29).
_LINK = re.compile(r"https://(?:www\.)?tiktok\.com/(\S+)")
_UNCERTAIN_CODES = {"UNEXPECTED", "RATE_LIMIT_EXCEEDED"}
# A limit clears by itself; the other two may hide a post that was created.
_UNCERTAIN_RESULTS = {"UnexpectedError", "RestProxyError", "LimitReachedError"}

_CHANNEL = """query Channel($id: ChannelId!) {
  channel(input: { id: $id }) { organizationId service isDisconnected isLocked }
}"""
_POSTS = """query Posts($input: PostsInput!) {
  posts(first: 50, input: $input) { edges { node { id assets { id } } } }
}"""
_POST = """query Post($id: PostId!) {
  post(input: { id: $id }) { status externalLink }
}"""
_CREATE = """mutation CreatePost($input: CreatePostInput!) {
  createPost(input: $input) {
    __typename
    ... on PostActionSuccess { post { id } }
    ... on MutationError { message }
  }
}"""


class BufferAPIError(RuntimeError):
    """`uncertain`: the request may have reached Buffer, or a later try may work."""

    def __init__(self, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain


class BufferRefused(BufferAPIError):
    """Buffer answered that it did not create the post."""


@dataclass(frozen=True)
class BufferChannel:
    organization_id: str
    service: str
    connected: bool


@dataclass(frozen=True)
class BufferPost:
    status: str
    link: str | None


def _record(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _records(value: object) -> list[dict[str, object]]:
    return [_record(entry) for entry in value] if isinstance(value, list) else []


def _id(value: object) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise BufferAPIError("Buffer returned a malformed ID")
    return value


def _code(value: object) -> str:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else "-"


class BufferClient:
    def __init__(self, client: httpx.Client, api_key: str) -> None:
        self._client = client
        self._headers = {"Authorization": f"Bearer {api_key}"}

    def channel(self, channel_id: str) -> BufferChannel:
        data = _record(self._graphql(_CHANNEL, {"id": channel_id}).get("channel"))
        return BufferChannel(
            _id(data.get("organizationId")),
            _code(data.get("service")),
            data.get("isDisconnected") is False and data.get("isLocked") is False,
        )

    def upload(self, organization_id: str, video: bytes) -> str:
        """Store the video in Buffer and return its asset ID; nothing is posted yet."""
        metadata = {"filename": "video.mp4", "organizationId": organization_id}
        response = self._send(
            _UPLOADS,
            content=video,
            headers={
                "Tus-Resumable": "1.0.0",
                "Content-Type": "application/offset+octet-stream",
                "Upload-Length": str(len(video)),
                "Upload-Metadata": ",".join(
                    f"{key} {b64encode(value.encode()).decode()}"
                    for key, value in metadata.items()
                ),
            },
            timeout=180,
        )
        if response.status_code == 403:
            raise BufferAPIError("BUFFER_API_KEY lacks the assets:write scope")
        asset = _json(response)
        if response.status_code != 201 or asset.get("status") != "ready":
            raise BufferAPIError(
                f"Buffer refused the video (HTTP {response.status_code})"
            )
        return _id(asset.get("id"))

    def find_post(
        self, organization_id: str, channel_id: str, asset_id: str, since: datetime
    ) -> str | None:
        """The post that carries the uploaded video, if an earlier run created it."""
        data = self._graphql(
            _POSTS,
            {
                "input": {
                    "organizationId": organization_id,
                    "filter": {
                        "channelIds": [channel_id],
                        "createdAt": {"start": since.isoformat()},
                    },
                }
            },
        )
        for edge in _records(_record(data.get("posts")).get("edges")):
            node = _record(edge.get("node"))
            if any(
                asset.get("id") == asset_id for asset in _records(node.get("assets"))
            ):
                return _id(node.get("id"))
        return None

    def create_post(
        self, channel_id: str, asset_id: str, text: str, *, ai_generated: bool
    ) -> str:
        """Publish the uploaded video now and return the post ID."""
        body: dict[str, object] = {
            "channelId": channel_id,
            "schedulingType": "automatic",
            "mode": "shareNow",
            # Frame 0 is the cover, as in ADR 026 decision 5.
            "assets": [{"video": {"id": asset_id, "metadata": {"thumbnailOffset": 0}}}],
            "metadata": {"tiktok": {"isAiGenerated": ai_generated}},
        }
        if text:
            body["text"] = text
        result = _record(self._graphql(_CREATE, {"input": body}).get("createPost"))
        kind = _code(result.get("__typename"))
        if kind in _UNCERTAIN_RESULTS:
            raise BufferAPIError(
                f"Buffer did not confirm the post ({kind})", uncertain=True
            )
        if kind not in {"PostActionSuccess", "-"}:
            raise BufferRefused(f"Buffer refused the post ({kind})")
        return _id(_record(result.get("post")).get("id"))

    def post(self, post_id: str) -> BufferPost:
        data = _record(self._graphql(_POST, {"id": post_id}).get("post"))
        link = data.get("externalLink")
        match = _LINK.fullmatch(link) if isinstance(link, str) else None
        return BufferPost(
            _code(data.get("status")),
            f"https://www.tiktok.com/{match[1]}" if match else None,
        )

    def _graphql(self, query: str, variables: dict[str, object]) -> dict[str, object]:
        response = self._send(
            _API, json={"query": query, "variables": variables}, timeout=30
        )
        body = _json(response)
        errors = _records(body.get("errors"))
        code = _code(_record(errors[0].get("extensions")).get("code")) if errors else ""
        if code == "UNAUTHORIZED":
            raise _rejected_key()
        data = body.get("data")
        if not response.is_success or errors or not isinstance(data, dict):
            raise BufferAPIError(
                f"Buffer request failed (HTTP {response.status_code}, {code or '-'})",
                uncertain=code in _UNCERTAIN_CODES,
            )
        return data

    def _send(
        self,
        url: str,
        *,
        timeout: float,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        json: object = None,
    ) -> httpx.Response:
        try:
            response = self._client.post(
                url,
                headers=self._headers | (headers or {}),
                content=content,
                json=json,
                timeout=timeout,
                follow_redirects=False,
            )
        except (httpx.RequestError, httpx.StreamError):
            raise BufferAPIError("Buffer is unreachable", uncertain=True) from None
        if response.status_code == 429 or response.status_code >= 500:
            raise BufferAPIError(
                f"Buffer is unavailable (HTTP {response.status_code})", uncertain=True
            )
        if response.status_code == 401:
            raise _rejected_key()
        return response


def _rejected_key() -> BufferAPIError:
    return BufferAPIError(
        "Buffer rejected BUFFER_API_KEY; make a new key at "
        "https://publish.buffer.com/settings/api"
    )


def _json(response: httpx.Response) -> dict[str, object]:
    try:
        return _record(response.json())
    except ValueError:
        return {}

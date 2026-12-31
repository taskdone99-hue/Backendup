"""StaticFiles that answers `Range` requests with 206.

The Starlette version FastAPI 0.115.0 uses always sends the whole file, so
players couldn't seek, and iOS (which insists on byte ranges) couldn't play
uploaded videos at all.
"""
import re

import anyio
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response, StreamingResponse

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_CHUNK = 64 * 1024


def _bounds(value: str, size: int) -> tuple[int, int] | None:
    """(first, last) byte, None when the header isn't one simple range
    (the full file is a valid answer then), (-1, -1) when out of the file."""
    match = _RANGE_RE.match(value.strip())
    if match is None or match.groups() == ("", ""):
        return None
    first, last = match.groups()
    if first == "":                                   # the last N bytes
        return (max(0, size - int(last)), size - 1) if int(last) and size else (-1, -1)
    start, end = int(first), min(int(last), size - 1) if last else size - 1
    if last and int(last) < start:
        return None
    return (start, end) if start < size else (-1, -1)


async def _read(path, start: int, length: int):
    async with await anyio.open_file(path, "rb") as file:
        await file.seek(start)
        while length > 0:
            data = await file.read(min(_CHUNK, length))
            if not data:
                return
            length -= len(data)
            yield data


class RangeStaticFiles(StaticFiles):
    def file_response(self, full_path, stat_result, scope, status_code: int = 200) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        if not isinstance(response, FileResponse):    # 304
            return response
        response.headers["accept-ranges"] = "bytes"
        request = Headers(scope=scope)
        if_range = request.get("if-range")
        if "range" not in request or status_code != 200 or (
                if_range and if_range not in (response.headers["etag"], response.headers["last-modified"])):
            return response
        size = stat_result.st_size
        bounds = _bounds(request["range"], size)
        if bounds is None:
            return response
        start, end = bounds
        if start < 0:
            return Response(status_code=416, headers={"content-range": f"bytes */{size}", "accept-ranges": "bytes"})
        headers = {k: v for k, v in response.headers.items() if k not in ("content-length", "content-type")}
        headers |= {"content-range": f"bytes {start}-{end}/{size}", "content-length": str(end - start + 1)}
        if scope["method"] == "HEAD":
            return Response(status_code=206, headers=headers, media_type=response.media_type)
        return StreamingResponse(_read(full_path, start, end - start + 1), 206, headers, response.media_type)

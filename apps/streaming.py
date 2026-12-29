"""Serve one byte range from an authenticated, fully verified version member."""

import re

from fastapi import HTTPException
from fastapi.responses import StreamingResponse


class MemberResponse(StreamingResponse):
    async def __call__(self, scope, receive, send):
        # Uvicorn advertises ASGI 2.4 but send() can silently return on
        # disconnect. Use Starlette's receive-based listener for this response.
        asgi = {**scope.get("asgi", {}), "spec_version": "2.3"}
        await super().__call__({**scope, "asgi": asgi}, receive, send)


class Download:
    def __init__(self, request):
        self.range = ",".join(request.headers.getlist("range"))
        self.validators = request.headers.getlist("if-range")
        self.status = 200
        self.headers = {"Accept-Ranges": "bytes"}

    def select(self, item, output):
        size = item.size
        tag = f'"{item.sha256}"'
        self.headers["ETag"] = tag
        if self.validators not in ([], [tag]) or not self.range.lower().startswith("bytes="):
            self.headers["Content-Length"] = str(size)
            return output

        # Use a half-open interval internally. Multiple ranges are not supported.
        match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", self.range, re.IGNORECASE)
        first, last = match.groups() if match else ("", "")
        if first:
            start = int(first)
            stop = min(size, int(last) + 1) if last else size
        else:
            start = max(0, size - int(last or "0"))
            stop = size
        if start >= stop:
            raise HTTPException(416, headers={**self.headers, "Content-Range": f"bytes */{size}"})
        self.status = 206
        self.headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
        self.headers["Content-Length"] = str(stop - start)
        self.start, self.stop, self.offset = start, stop, 0
        self.output = output
        return self

    def write(self, block):
        first = max(0, self.start - self.offset)
        last = min(len(block), self.stop - self.offset)
        if first < last:
            self.output.write(memoryview(block)[first:last])
        self.offset += len(block)

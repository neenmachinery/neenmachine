from fastapi import HTTPException
from starlette.responses import FileResponse, MalformedRangeHeader, RangeNotSatisfiable


class SingleRangeFileResponse(FileResponse):
    @classmethod
    def _parse_range_header(cls, value, size):
        if "," in value.partition("=")[2]:
            return []  # Starlette sends the whole file for an empty range set.
        try:
            return super()._parse_range_header(value, size)
        except MalformedRangeHeader as exc:
            raise HTTPException(
                400, "Malformed Range header", {"Accept-Ranges": "bytes"}
            ) from exc
        except RangeNotSatisfiable as exc:
            raise HTTPException(
                416,
                "Range not satisfiable",
                {"Accept-Ranges": "bytes", "Content-Range": f"bytes */{exc.max_size}"},
            ) from exc

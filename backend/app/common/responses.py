from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder


def ok_response(request: Request, data: Any) -> dict[str, Any]:
    """统一成功信封：{request_id, data}"""
    request_id = getattr(request.state, "request_id", "")
    return {
        "request_id": request_id,
        "data": jsonable_encoder(data),
    }

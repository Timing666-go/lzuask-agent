class AppError(Exception):
    """统一业务异常基类，匹配前端 ErrorEnvelope 契约"""

    def __init__(
        self,
        code: str = "INTERNAL_ERROR",
        message: str = "服务器内部错误，请稍后重试。",
        status_code: int = 500,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after

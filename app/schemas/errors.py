from app.schemas.enums import ERROR_STATUS, NON_CONSUMING_ERRORS, ErrorCode


class ContractError(Exception):
    def __init__(self, code: ErrorCode, path: str = "") -> None:
        super().__init__(f"{code}: {path}" if path else str(code))
        self.code = code
        self.path = path

    @property
    def status(self) -> int:
        return ERROR_STATUS[self.code]

    @property
    def consumes_seq(self) -> bool:
        return self.code not in NON_CONSUMING_ERRORS

    def body(self) -> dict[str, str]:
        return {"error": self.code.value}

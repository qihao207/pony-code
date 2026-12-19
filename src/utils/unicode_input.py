"""Repair reversible Unicode transport artifacts; reject damaged instructions."""


class InvalidUserInput(ValueError):
    pass


def normalize_user_input(text: str) -> str:
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        pass
    # Python surrogateescape can preserve original UTF-8 bytes. Repair only
    # when the ENTIRE byte sequence decodes strictly, never drop a byte.
    try:
        return text.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="strict")
    except UnicodeError:
        pass
    # Also accept a reversible UTF-16 surrogate pair (e.g. pasted emoji).
    try:
        repaired = text.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le", errors="strict")
        repaired.encode("utf-8")
        return repaired
    except UnicodeError:
        raise InvalidUserInput("输入包含损坏的 Unicode/UTF-8 字符，请重新输入或粘贴。未开始任务；不会忽略损坏字符后执行。") from None

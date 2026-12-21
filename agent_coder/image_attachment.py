"""Bounded JPEG attachments prepared by the web composer."""

import base64
from dataclasses import dataclass, field

MAX_IMAGE_BYTES = 1024 * 1024
MAX_IMAGE_BASE64 = 4 * ((MAX_IMAGE_BYTES + 2) // 3)
MAX_IMAGE_REQUEST = MAX_IMAGE_BASE64 + 64 * 1024
_PREFIX = "data:image/jpeg;base64,"


@dataclass(frozen=True, slots=True)
class ImageAttachment:
    url: str = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not self.url.startswith(_PREFIX)
            or len(self.url) > len(_PREFIX) + MAX_IMAGE_BASE64
        ):
            raise ValueError("Ожидается изображение JPEG до 1 МиБ.")
        try:
            raw = base64.b64decode(self.url.removeprefix(_PREFIX), validate=True)
        except ValueError as exc:
            raise ValueError("Некорректное изображение.") from exc
        if (
            len(raw) > MAX_IMAGE_BYTES
            or not raw.startswith(b"\xff\xd8\xff")
            or not raw.endswith(b"\xff\xd9")
        ):
            raise ValueError("Ожидается изображение JPEG до 1 МиБ.")

    @classmethod
    def from_payload(cls, value: object) -> "ImageAttachment | None":
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("Некорректное изображение.")
        return cls(value)

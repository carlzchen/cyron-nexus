"""Bounded reads must close and release even when the object exceeds the limit."""

from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest

from nexus_common import storage


class Response(BytesIO):
    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.released = False

    def release_conn(self) -> None:
        self.released = True


@pytest.mark.parametrize(("data", "limit", "expected"), [(b"abc", 3, b"abc"), (b"abcd", 3, None)])
def test_bounded_object_read(monkeypatch: pytest.MonkeyPatch, data: bytes, limit: int, expected: Any) -> None:
    response = Response(data)
    monkeypatch.setattr(storage, "_client", lambda: SimpleNamespace(get_object=lambda *args: response))
    if expected is None:
        with pytest.raises(ValueError, match="exceeds"):
            storage.get_object_bounded("bucket", "key", limit)
    else:
        assert storage.get_object_bounded("bucket", "key", limit) == expected
    assert response.closed
    assert response.released

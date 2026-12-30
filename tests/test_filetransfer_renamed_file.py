"""_RenamedFile must be accepted by requests as a readable file."""

import io

from requests.models import RequestEncodingMixin

from osw.service.filetransfer import _RenamedFile


def test_requests_encodes_a_renamed_file():
    stream = _RenamedFile(io.BytesIO(b"file content"), "x.png")

    body, _ = RequestEncodingMixin._encode_files({"file": ("fake", stream)}, {})

    assert b"file content" in body


def test_renamed_file_keeps_name_and_delegates():
    stream = _RenamedFile(io.BytesIO(b"abc"), "x.png")

    assert stream.name == "x.png"
    assert stream.read(2) == b"ab"
    assert stream.tell() == 2

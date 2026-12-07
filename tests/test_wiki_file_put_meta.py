"""Unit tests for the metadata a WikiFileController.put() writes.

Offline: the wiki is a MagicMock that records the upload and the stored entity.
"""

from io import BytesIO
from unittest.mock import MagicMock

from osw.controller.file.wiki import WikiFileController
from osw.core import model


def _fake_osw(page_exists=False):
    fake = MagicMock()
    fake.mw_site.pages.__getitem__.return_value.exists = page_exists
    fake.mw_site.upload.return_value = {"result": "Success"}
    return fake


def _controller(fake, **kwargs):
    wf = WikiFileController(**kwargs)
    # pydantic copies a model on assignment, so set the session directly
    wf.__dict__["osw"] = fake
    return wf


def _stored(fake):
    return fake.store_entity.call_args[0][0].entities[0]


def _stream(name):
    stream = BytesIO(b"data")
    stream.name = name
    return stream


def test_label_defaults_to_the_file_name():
    fake = _fake_osw()
    wf = _controller(fake, title="OSWabc.png")

    wf.put(_stream("photo.png"))

    assert [label.text for label in _stored(fake).label] == ["photo.png"]


def test_an_explicit_label_is_kept():
    fake = _fake_osw()
    wf = _controller(fake, title="OSWabc.png")

    wf.put(_stream("photo.png"), label=[model.Label(text="Mine")])

    assert [label.text for label in _stored(fake).label] == ["Mine"]


def test_put_from_copies_the_source_label():
    fake = _fake_osw()
    wf = _controller(fake, title="OSWabc.png")
    source = MagicMock()
    source.label = [model.Label(text="Source label")]
    source.get.return_value.__enter__.return_value = _stream("photo.png")

    wf.put_from(source)

    assert [label.text for label in _stored(fake).label] == ["Source label"]

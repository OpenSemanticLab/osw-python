"""Unit tests for reading a wiki file through a controller that has no name.

``osw file download`` builds the controller from a title and a namespace only,
so ``name`` stays unset. ``get()`` used to fail on it with an AttributeError
(issue #237).

Offline: the session is a placeholder that carries a mocked mwclient site.
"""

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock

from osw.controller.file.wiki import OSW, WikiFileController

TITLE = "OSW4c9cddaa368a4836b3fb82d3a91913c8.png"


class RawStream(BytesIO):
    """Stands in for urllib3's response body, whose read() takes decode_content."""

    def read(self, size=-1, decode_content=False):
        return super().read(size)


def _mw_site(content: bytes = b"file content") -> MagicMock:
    """A mwclient site whose download API answers with ``content``."""
    mw_site = MagicMock()
    mw_site.scheme = "https"
    mw_site.host = "wiki.example.org"
    mw_site.path = "/w/"
    response = MagicMock()
    response.headers = {}
    response.status_code = 200
    response.raw = RawStream(content)
    mw_site.connection.get.return_value = response
    return mw_site


def _title_only_controller(mw_site: MagicMock) -> WikiFileController:
    """The controller as ``osw.cli.ops._file_controller`` builds it.

    The session is set after construction, so the controller never connects.
    """
    controller = WikiFileController(osw=None, title=TITLE, namespace="File")
    controller.osw = OSW.construct(site=SimpleNamespace(mw_site=mw_site))
    return controller


def test_init_without_a_name_keeps_the_title():
    controller = _title_only_controller(_mw_site())

    controller._init()

    assert controller.name is None
    assert controller.title == TITLE
    assert controller.namespace == "File"
    assert controller.meta.wiki_page.title == TITLE


def test_get_without_a_name_streams_the_file():
    mw_site = _mw_site(b"png bytes")
    controller = _title_only_controller(mw_site)

    stream = controller.get()

    assert stream.read() == b"png bytes"
    url = mw_site.connection.get.call_args.args[0]
    assert url.endswith(f"title=File:{TITLE}")


def test_init_with_a_name_still_strips_the_suffix():
    """The upload path passes the local file name; that result must not change."""
    controller = _title_only_controller(_mw_site())

    controller._init("photo.png", ".png")

    assert controller.name == "photo"
    assert controller.suffix == ".png"

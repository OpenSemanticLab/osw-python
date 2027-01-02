"""Unit tests for the suffix a wiki file controller reads from its title.

A controller built with a title but without meta used to take the suffix from
the OSW-ID instead of the title, so the suffix was empty (issue #239).

Offline: the session is a placeholder, set after construction, so nothing
connects.
"""

from types import SimpleNamespace

from osw.controller.file.wiki import OSW, WikiFileController

TITLE = "OSW4c9cddaa368a4836b3fb82d3a91913c8.png"


def _controller(**kwargs) -> WikiFileController:
    controller = WikiFileController(osw=None, namespace="File", **kwargs)
    controller.osw = OSW.construct(site=SimpleNamespace(mw_site=None))
    return controller


def test_the_suffix_comes_from_the_title():
    controller = _controller(title=TITLE, name="photo.png")

    controller._init()

    assert controller.suffix == ".png"
    assert controller.name == "photo.png"  # a given name is stored as given
    assert controller.title == TITLE


def test_without_a_title_the_title_is_the_osw_id():
    """Unchanged: the OSW-ID has no dot, so there is no suffix to add."""
    controller = _controller(name="photo")

    controller._init()

    assert controller.suffix == ""
    assert controller.title.startswith("OSW")
    assert controller.meta.wiki_page.title == controller.title


def test_a_suffix_that_is_passed_in_wins():
    """The upload path passes the suffix of the local file."""
    controller = _controller(title=TITLE, name="photo.jpg")

    controller._init("photo.jpg", ".jpg")

    assert controller.suffix == ".jpg"
    assert controller.name == "photo.jpg"  # a given name is stored as given

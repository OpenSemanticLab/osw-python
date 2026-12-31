"""get_file_controller resolves the canonical file controllers.

osw.express defines UploadFileResult(FileResult, WikiFileController) and
DownloadFileResult(FileResult, LocalFileController). Both must stay out of the
oold controller registry, or the lookup returns them for every WikiFile or
LocalFile and fails to build them without their required fields.
"""

import oold.model as oold_v2
import oold.model.v1 as oold_v1
from opensemantic.core import get_file_controller

import osw.express  # noqa: F401  defines the result classes
import osw.model.entity as model
from osw.controller.file.wiki import WikiFileController


def test_a_wiki_file_resolves_to_the_wiki_file_controller():
    file = model.WikiFile(label=[model.Label(text="x")], name="x")
    assert type(get_file_controller(file)) is WikiFileController


def test_no_express_result_class_is_a_registered_controller():
    registered = [
        cls
        for registry in (
            oold_v1.registered_controller_types(),
            oold_v2.registered_controller_types(),
        )
        for classes in registry.values()
        for cls in classes
    ]
    assert [c.__qualname__ for c in registered if c.__module__ == "osw.express"] == []

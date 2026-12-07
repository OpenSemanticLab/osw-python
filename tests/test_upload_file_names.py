"""Parsing of a local file name for an upload (osw.service.filenames)."""

import pytest

from osw.service.filenames import (
    ParsedFileName,
    parse_upload_file_name,
    plan_upload,
)

OSW_ID = "OSW02a0e8a917594129b3b8f2f48e2c3f7f"


@pytest.mark.parametrize(
    "file_name, expected",
    [
        (
            f"My_textfile_{OSW_ID}.txt",
            ParsedFileName(f"{OSW_ID}.txt", "My_textfile"),
        ),
        (
            f"drawing_{OSW_ID}.drawio.png",
            ParsedFileName(f"{OSW_ID}.drawio.png", "drawing"),
        ),
        (f"{OSW_ID}.txt", ParsedFileName(f"{OSW_ID}.txt", None)),
        (f"{OSW_ID}", ParsedFileName(OSW_ID, None)),
        ("photo.png", None),
        ("My_textfile.txt", None),
        # a bare uuid has no prefix, so it is not an OSW-ID
        ("02a0e8a917594129b3b8f2f48e2c3f7f.txt", None),
        # too short
        ("name_OSW02a0e8a9.txt", None),
    ],
)
def test_parse_upload_file_name(file_name, expected):
    assert parse_upload_file_name(file_name) == expected


def test_plan_does_not_ask_for_the_page_unless_the_name_is_an_osw_id():
    def boom(_):
        raise AssertionError("page_exists must not be called")

    plan_upload("photo.png", None, None, boom)
    plan_upload(f"n_{OSW_ID}.txt", None, None, boom)
    plan_upload(f"{OSW_ID}.txt", "File:OSWx.txt", None, boom)

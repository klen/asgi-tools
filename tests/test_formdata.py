# Copyright (c) 2020 Kirill Klenov

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
import yaml

from asgi_tools.forms import FormReader, MultipartReader, read_formdata
from asgi_tools.tests import encode_multipart


async def test_formdata(gen_request, tmp_path):
    request = gen_request(body=[b"answer=42&na", b"mes=bob&test", b"&names=alice"])
    formdata = await read_formdata(request, 0, None)
    assert formdata["answer"] == "42"
    assert formdata["test"] == ""
    assert formdata.getall("names") == ["bob", "alice"]

    data, content_type = encode_multipart(
        {
            "file1": open(__file__),
            "file2": open(__file__),
        },
    )
    body = [chunk + b"\n" for chunk in data.split(b"\n")]
    request = gen_request(body=body, headers={"content-type": content_type})
    formdata = await read_formdata(request, 0, None)
    assert formdata["file1"]
    assert formdata["file1"].name == Path(__file__).name
    assert formdata["file1"].content_type == "text/x-python"
    assert formdata["file2"]
    assert b"test_multipart_parser" in formdata["file2"].read()

    request = gen_request(body=body, headers={"content-type": content_type})
    upload_to = lambda f: f"{tmp_path}/{f}"  # noqa
    formdata = await read_formdata(request, 0, upload_to)
    assert formdata["file1"]
    assert formdata["file1"].name == str(tmp_path / Path(__file__).name)
    assert formdata["file1"].content_type == "text/x-python"
    assert formdata["file2"]
    assert formdata["file2"].name.startswith(str(tmp_path))
    assert b"test_multipart_parser" in formdata["file2"].read()


@pytest.mark.parametrize(
    "sample",
    [
        (b"foo=bar", {"foo": "bar"}),
        (b"&foo=bar", {"foo": "bar"}),
        (b"foo=bar&", {"foo": "bar"}),
        (b"foo=bar&asdf=baz", {"foo": "bar", "asdf": "baz"}),
        (b"foo=bar;asdf=baz", {"foo": "bar", "asdf": "baz"}),
        (b"foo=bar&&another=asdf", {"foo": "bar", "another": "asdf"}),
        (b"foo=bar&blank&another=asdf", {"another": "asdf", "blank": "", "foo": "bar"}),
        (b"value=test%20passed", {"value": "test passed"}),
    ],
)
def test_query(sample):
    data, expected = sample

    reader = FormReader("utf-8")
    parser = reader.init_parser(None, 0)
    feed(parser, data)
    assert dict(reader.form) == expected


DATA = Path(__file__).parent / "fixtures/multipart"


async def test_multipart_missing_headers(gen_request):
    """A part missing `name` must raise, not inherit the previous part's name."""
    raw = (
        b"--boundary\r\n"
        b'Content-Disposition: form-data; name="a"\r\n\r\n'
        b"one\r\n"
        b"--boundary\r\n"
        b"Content-Disposition: form-data\r\n\r\n"
        b"two\r\n"
        b"--boundary--\r\n"
    )
    request = gen_request(
        body=[raw], headers={"content-type": "multipart/form-data; boundary=boundary"}
    )
    with pytest.raises(ValueError, match="missing a name"):
        await read_formdata(request, 0, None)

    # A file part without Content-Type is legal; its content_type defaults to "".
    raw = (
        b"--boundary\r\n"
        b'Content-Disposition: form-data; name="f"; filename="x.txt"\r\n\r\n'
        b"data\r\n"
        b"--boundary--\r\n"
    )
    request = gen_request(
        body=[raw], headers={"content-type": "multipart/form-data; boundary=boundary"}
    )
    formdata = await read_formdata(request, 0, None)
    assert formdata["f"].content_type == ""


@pytest.mark.parametrize(
    "basename",
    [
        "single_field",
        "single_field_longer",
        "single_field_single_file",
        "single_field_with_leading_newlines",
        "single_file",
        "utf8_filename",
        "multiple_fields",
        "multiple_files",
        "almost_match_boundary",
        "almost_match_boundary_without_CR",
        "almost_match_boundary_without_LF",
        "almost_match_boundary_without_final_hyphen",
        "bad_initial_boundary",
        "bad_end_of_headers",
        "CR_in_header",
        "CR_in_header_value",
        "empty_header",
    ],
)
def test_multipart(basename, gen_request):
    data, meta = loader(basename)

    # Initialize parsers
    reader = MultipartReader("utf-8", None, 0)
    request = gen_request(
        headers={"content-type": f"multipart/form-data; boundary={meta['boundary']}"},
    )
    parser = reader.init_parser(request, 0)
    try:
        feed(parser, data)
    except ValueError:
        assert meta["expected"]["error"]

    parser.finalize()

    for (field, data), expected in zip(reader.form.items(), meta["expected"], strict=False):
        assert field == expected["name"]
        if expected["type"] == "field":
            assert isinstance(data, str)
            assert data == expected["data"].decode("utf-8")

        else:
            assert isinstance(data, tempfile.SpooledTemporaryFile)
            assert data.name == expected["file_name"]
            data = data.read()
            assert data == expected["data"]


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 7])
def test_multipart_small_chunks(chunk_size, gen_request):
    """Chunks shorter than the boundary must not lose or duplicate part data."""
    raw = (
        b"--a-long-boundary-for-the-test\r\n"
        b'Content-Disposition: form-data; name="f"; filename="a.bin"\r\n'
        b"\r\n" + b"0123456789" * 4 + b"\r\n"
        b"--a-long-boundary-for-the-test\r\n"
        b'Content-Disposition: form-data; name="n"\r\n\r\nvalue\r\n'
        b"--a-long-boundary-for-the-test--\r\n"
    )
    request = gen_request(
        headers={"content-type": "multipart/form-data; boundary=a-long-boundary-for-the-test"}
    )
    reader = MultipartReader("utf-8", None, 0)
    parser = reader.init_parser(request, 0)
    for pos in range(0, len(raw), chunk_size):
        parser.write(raw[pos : pos + chunk_size])
    parser.finalize()

    assert reader.form["n"] == "value"
    assert reader.form["f"].read() == b"0123456789" * 4


def test_multipart_binary_boundary(gen_request):
    """A non-ASCII boundary byte must be matched as a byte value 0-255."""
    raw = (
        b"--\xe9bound\r\n"
        b'Content-Disposition: form-data; name="f"; filename="a.bin"\r\n\r\n'
        b"binary\x00\xe9data\r\n"
        b"--\xe9bound--\r\n"
    )
    request = gen_request(headers={"content-type": "multipart/form-data; boundary=\xe9bound"})
    reader = MultipartReader("latin-1", None, 0)
    parser = reader.init_parser(request, 0)
    for pos in range(0, len(raw), 5):
        parser.write(raw[pos : pos + 5])
    parser.finalize()

    assert reader.form["f"].read() == b"binary\x00\xe9data"


# Utils
# -----


def feed(parser, data):
    for n in range(0, len(data), 5):
        parser.write(data[n : n + 5])
    parser.finalize()


def loader(basename):
    data = (DATA / basename).with_suffix(".http").read_bytes()
    meta = (DATA / basename).with_suffix(".yaml")
    with meta.open("rb") as f:
        meta = yaml.load(f, Loader=yaml.SafeLoader)
    return data, meta

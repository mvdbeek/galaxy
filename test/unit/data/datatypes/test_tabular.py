import bz2
import csv
import gzip
import json
import tempfile
from typing import (
    Any,
    cast,
)

import pytest

from galaxy.datatypes.interval import (
    Bed,
    Interval,
)
from galaxy.datatypes.tabular import (
    column_index_header_cell,
    ConnectivityTable,
    CSV,
    GeoCSV,
    MAX_DATA_LINES,
    MAX_PREVIEW_SIZE,
    Pileup,
    Tabular,
    TSV,
)
from galaxy.exceptions import (
    InvalidFileFormatError,
    MalformedContents,
    RequestParameterInvalidException,
)
from galaxy.util.bunch import Bunch
from .util import (
    MockDataset,
    MockMetadata,
)


def _write_delimited(path, datatype, rows):
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle, dialect=datatype.dialect).writerows(rows)


@pytest.mark.parametrize("datatype", [CSV(), TSV()], ids=["csv", "tsv"])
def test_delimited_display_peek_keeps_header_line_in_rows(tmp_path, datatype):
    # The column index shows the names, and the header line is still shown as a line of the file.
    source = tmp_path / f"input.{datatype.file_ext}"
    _write_delimited(source, datatype, [["name", "value"], ["first", "1"]])
    dataset = MockDataset(id=1)
    dataset.set_file_name(str(source))
    datatype.set_meta(dataset)
    cast(Any, dataset.metadata).spec = {}
    cast(Any, dataset).peek = source.read_text()

    html = datatype.display_peek(dataset)

    assert column_index_header_cell("1", "name") in html
    assert "<td>name</td>" in html
    assert "<td>first</td>" in html


@pytest.mark.parametrize("datatype", [CSV(), TSV()], ids=["csv", "tsv"])
@pytest.mark.parametrize(
    "header, rows",
    [
        (["name", "value"], []),
        (["name", "value"], [["first", "1"]]),
        (["name", "value"], [["first", "1"], ["second", "text"]]),
        (["name", "value"], [["first\nnext\rline", "1"], ["second", "2"]]),
        (["name\ncontinued", "value"], [["first", "1"]]),
        (["name\ncontinued", "value"], [["first\nnext", "1"], ["second\nnext", "2"]]),
    ],
    ids=["header_only", "one_row", "two_rows", "multiline_cell", "multiline_header", "multiline_both"],
)
def test_delimited_metadata_counts_logical_records(tmp_path, datatype, header, rows):
    source = tmp_path / f"input.{datatype.file_ext}"
    with source.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, dialect=datatype.dialect)
        writer.writerow(header)
        writer.writerows(rows)
    dataset = MockDataset(id=1)
    dataset.set_file_name(str(source))
    datatype.set_meta(dataset)
    assert dataset.metadata.data_lines == len(rows)
    assert dataset.metadata.comment_lines == 1
    assert dataset.metadata.columns == 2
    assert dataset.metadata.column_names == header
    assert dataset.metadata.delimiter == datatype.dialect.delimiter
    # Type inference remains based on the first data record, not a later one.
    assert dataset.metadata.column_types == (["str", "int"] if rows else [])


@pytest.mark.parametrize("datatype", [CSV(), TSV()], ids=["csv", "tsv"])
def test_delimited_metadata_empty_input(tmp_path, datatype):
    source = tmp_path / f"empty.{datatype.file_ext}"
    source.touch()
    dataset = MockDataset(id=1)
    dataset.set_file_name(str(source))
    datatype.set_meta(dataset)
    assert dataset.metadata.data_lines == 0
    assert dataset.metadata.comment_lines == 0
    assert dataset.metadata.column_types == []
    assert dataset.metadata.columns == 0
    assert dataset.metadata.column_names == []


@pytest.mark.parametrize(
    "datatype, content, value",
    [
        (CSV(), 'name,count,score\n"alpha, one",1,1.5\n"say ""hi""",2,2.5\nbeta,,3.5\n', "alpha, one"),
        (TSV(), 'name\tcount\tscore\n"alpha\tone"\t1\t1.5\n"say ""hi"""\t2\t2.5\nbeta\t\t3.5\n', "alpha\tone"),
    ],
    ids=["csv", "tsv"],
)
def test_delimited_dataprovider_parses_quoted_values(tmp_path, datatype, content, value):
    source = tmp_path / f"input.{datatype.file_ext}"
    source.write_text(content)
    dataset = MockDataset(id=1)
    dataset.set_file_name(str(source))
    cast(Any, dataset).datatype = datatype
    datatype.set_meta(dataset)
    rows = list(datatype.dataset_column_dataprovider(dataset, indeces=[0, 1, 2]))
    assert rows[1:] == [[value, 1, 1.5], ['say "hi"', 2, 2.5], ["beta", None, 3.5]]


@pytest.mark.parametrize(
    "datatype, content",
    [
        (CSV(), 'name,count\n"first\nnext",1\n\nsecond,2\n'),
        (TSV(), 'name\tcount\n"first\nnext"\t1\n\nsecond\t2\n'),
    ],
    ids=["csv", "tsv"],
)
def test_delimited_dataprovider_keeps_quoted_newlines_in_their_record(tmp_path, datatype, content):
    source = tmp_path / f"input.{datatype.file_ext}"
    source.write_text(content)
    dataset = MockDataset(id=1)
    dataset.set_file_name(str(source))
    cast(Any, dataset).datatype = datatype
    datatype.set_meta(dataset)
    rows = list(datatype.dataset_column_dataprovider(dataset, indeces=[0, 1]))
    assert rows == [["name", None], ["first\nnext", 1], ["second", 2]]
    rows = list(datatype.dataset_column_dataprovider(dataset, indeces=[0, 1], offset=1, limit=1))
    assert rows == [["first\nnext", 1]]


@pytest.mark.parametrize("datatype", [CSV(), TSV()], ids=["csv", "tsv"])
def test_delimited_dataprovider_rejects_unclosed_quote(tmp_path, datatype):
    source = tmp_path / f"input.{datatype.file_ext}"
    delimiter = datatype.dialect.delimiter
    source.write_text(f'name{delimiter}count\n"first{delimiter}1\n' + f"row{delimiter}2\n" * 30000)
    dataset = MockDataset(id=1)
    dataset.set_file_name(str(source))
    cast(Any, dataset).datatype = datatype
    dataset.metadata = MockMetadata(delimiter=delimiter, column_types=["str", "int"])
    with pytest.raises(MalformedContents, match="CSV reader error - line"):
        list(datatype.dataset_column_dataprovider(dataset, indeces=[0, 1], limit=2))


def test_tabular_dataprovider_ignores_quotes(tmp_path):
    source = tmp_path / "input.tabular"
    source.write_text('"alpha\tone"\t1\n')
    datatype = Tabular()
    dataset = MockDataset(id=1)
    dataset.set_file_name(str(source))
    cast(Any, dataset).datatype = datatype
    datatype.set_meta(dataset)  # type: ignore [arg-type]
    rows = list(datatype.dataset_column_dataprovider(dataset, indeces=[0, 1]))  # type: ignore [arg-type]
    assert rows == [['"alpha', 'one"']]


def test_tabular_set_meta_large_file():
    with tempfile.NamedTemporaryFile(mode="w") as test_file:
        for _ in range(MAX_DATA_LINES + 1):
            test_file.write("A\tB\n")
        test_file.flush()
        dataset = MockDataset(id=1)
        dataset.set_file_name(test_file.name)
        Tabular().set_meta(dataset)  # type: ignore [arg-type]
        # data and comment lines are not stored if more than MAX_DATA_LINES
        assert dataset.metadata.data_lines is None
        assert dataset.metadata.comment_lines is None
        assert dataset.metadata.column_types == ["str", "str"]
        assert dataset.metadata.columns == 2
        assert dataset.metadata.delimiter == "\t"
        assert not hasattr(dataset.metadata, "column_names")


def test_tabular_set_meta_empty():
    """
    empty file
    """
    with tempfile.NamedTemporaryFile(mode="w") as test_file:
        test_file.flush()
        dataset = MockDataset(id=1)
        dataset.set_file_name(test_file.name)
        Tabular().set_meta(dataset)  # type: ignore [arg-type]
        # data and comment lines are not stored if more than MAX_DATA_LINES
        assert dataset.metadata.data_lines == 0
        assert dataset.metadata.comment_lines == 0
        assert dataset.metadata.column_types == []
        assert dataset.metadata.columns == 0
        assert dataset.metadata.delimiter == "\t"
        assert not hasattr(dataset.metadata, "column_names")


def test_tabular_set_meta_nearly_empty():
    """
    file just containing a single new line
    - empty lines are treated as comments
    """
    with tempfile.NamedTemporaryFile(mode="w") as test_file:
        test_file.write("\n")
        test_file.flush()
        dataset = MockDataset(id=1)
        dataset.set_file_name(test_file.name)
        Tabular().set_meta(dataset)  # type: ignore [arg-type]
        # data and comment lines are not stored if more than MAX_DATA_LINES
        assert dataset.metadata.data_lines == 0
        assert dataset.metadata.comment_lines == 1
        assert dataset.metadata.column_types == []
        assert dataset.metadata.columns == 0
        assert dataset.metadata.delimiter == "\t"
        assert not hasattr(dataset.metadata, "column_names")


def test_tabular_column_types():
    """
    file containing a single containing only tab characters terminated with a new line character
    - empty lines are treated as comments
    """
    with tempfile.NamedTemporaryFile(mode="w") as test_file:
        # 1st line has special treatment which we want to ignore in this test
        test_file.write("\t\t\t\t\n")
        # note that the 1st column of this line will be detected as None
        # but this is overwritten by the default column type (str) after
        # checking all lines
        test_file.write("\tstr\t23\t42.00\ta,b,c\n")
        test_file.flush()
        dataset = MockDataset(id=1)
        dataset.set_file_name(test_file.name)
        Tabular().set_meta(dataset)  # type: ignore [arg-type]
        # data and comment lines are not stored if more than MAX_DATA_LINES
        assert dataset.metadata.data_lines == 2
        assert dataset.metadata.comment_lines == 0
        assert dataset.metadata.column_types == ["str", "str", "int", "float", "list"]
        assert dataset.metadata.columns == 5
        assert dataset.metadata.delimiter == "\t"
        assert not hasattr(dataset.metadata, "column_names")


def test_tabular_column_types_override():
    """
    check that guessed column types can be improved
    by the types guessed for later lines
    overwriting is only possible in the following order None -> int -> float -> list -> str

    also check that more columns can be added by later lines
    """
    with tempfile.NamedTemporaryFile(mode="w") as test_file:
        # 1st line has special treatment which we want to ignore in this test
        test_file.write("\t\t\t\t\n")
        # note that the first column in detected as None which can be overwritten by int
        test_file.write("\t23\t42.00\ta,b,c\tstr\n")
        test_file.write("23\t42.0\t23,42.0\tstr\t42\tanother column\n")
        test_file.flush()
        dataset = MockDataset(id=1)
        dataset.set_file_name(test_file.name)
        Tabular().set_meta(dataset)  # type: ignore [arg-type]
        # data and comment lines are not stored if more than MAX_DATA_LINES
        assert dataset.metadata.data_lines == 3
        assert dataset.metadata.comment_lines == 0
        assert dataset.metadata.column_types == ["int", "float", "list", "str", "str", "str"]
        assert dataset.metadata.columns == 6
        assert dataset.metadata.delimiter == "\t"
        assert not hasattr(dataset.metadata, "column_names")


def test_tabular_display_peek_header_numbers_columns():
    dataset = MockDataset(id=1)
    dataset_for_peek = cast(Any, dataset)
    metadata = cast(Any, dataset.metadata)
    dataset_for_peek.peek = "question_id\tcurator_name\nensembl-grab-q1\tLG\n"
    metadata.columns = 2
    metadata.delimiter = "\t"
    metadata.column_names = None
    metadata.spec = MockMetadata()

    html = Tabular().display_peek(dataset)  # type: ignore [arg-type]

    assert f"<tr>{column_index_header_cell('1')}{column_index_header_cell('2')}</tr>" in html
    assert "<td>question_id</td>" in html


def test_tabular_display_peek_header_includes_metadata_column_names():
    dataset = MockDataset(id=1)
    dataset_for_peek = cast(Any, dataset)
    metadata = cast(Any, dataset.metadata)
    dataset_for_peek.peek = "FBgn0026562\t43868.5\nFBgn0039155\t735.9\n"
    metadata.columns = 2
    metadata.delimiter = "\t"
    metadata.column_names = ["GeneID", "Base mean"]
    metadata.spec = MockMetadata()

    html = Tabular().display_peek(dataset)  # type: ignore [arg-type]

    assert column_index_header_cell("1", "GeneID") + column_index_header_cell("2", "Base mean") in html
    assert "<td>FBgn0026562</td>" in html


def _dataset_with_metadata(tmp_path, datatype, text):
    source = tmp_path / f"input.{datatype.file_ext}"
    source.write_text(text)
    dataset = MockDataset(id=1)
    dataset.set_file_name(str(source))
    metadata = cast(Any, dataset.metadata)
    metadata.spec = datatype.metadata_spec
    metadata.column_names = datatype.metadata_spec.column_names.no_value
    datatype.set_meta(dataset)
    cast(Any, dataset).peek = text
    return dataset


@pytest.mark.parametrize(
    "datatype, text, metadata_values, column_names",
    [
        (Bed(), "chr1\t100\t200\tfeature\t0\t+\n", {}, ["Chrom", "Start", "End", "Name", "Score", "Strand"]),
        (
            Pileup(),
            "chr1\t100\tA\t3\t.,.\tIII\n",
            {"chromCol": 1, "startCol": 2, "endCol": 2, "baseCol": 3},
            ["Chrom", "Start", "Base", None, None, None],
        ),
    ],
)
def test_preview_chunk_and_peek_name_the_same_columns(tmp_path, datatype, text, metadata_values, column_names):
    dataset = _dataset_with_metadata(tmp_path, datatype, text)
    metadata = cast(Any, dataset.metadata)
    for name, value in metadata_values.items():
        setattr(metadata, name, value)

    chunk = json.loads(datatype.get_chunk(cast(Any, None), dataset, 0, 1024))
    html = datatype.display_peek(dataset)

    assert chunk["column_names"] == column_names
    peek_cells = "".join(column_index_header_cell(str(i + 1), name) for i, name in enumerate(column_names))
    assert f"<tr>{peek_cells}</tr>" in html


def test_interval_preview_chunk_names_column_parameters(tmp_path):
    interval = Interval()
    dataset = _dataset_with_metadata(tmp_path, interval, "feature\tchr1\t100\t200\t+\n")
    metadata = cast(Any, dataset.metadata)
    metadata.chromCol, metadata.startCol, metadata.endCol, metadata.strandCol = 2, 3, 4, 5

    chunk = json.loads(interval.get_chunk(cast(Any, None), dataset, 0, 1024))

    assert chunk["column_names"] == [None, "Chrom", "Start", "End", "Strand"]


class RemoteObjectStore:
    """Object store whose objects are expensive to pull, so only their start may be read."""

    def __init__(self, content: bytes):
        self.content = content
        self.requested_sizes: list[int] = []

    def get_data_head(self, obj, size: int, auth=None) -> bytes:
        assert auth.user == "the user"
        self.requested_sizes.append(size)
        return self.content[:size]


class RemoteDataset(MockDataset):
    def get_file_name(self, sync_cache=True, auth=None):
        raise AssertionError("The preview pulled the whole dataset")


def _preview(content: bytes, ck_size: int | None, datatype=None, columns=2):
    datatype = datatype or Tabular()
    dataset = RemoteDataset(id=1)
    dataset.dataset = Bunch(external_filename=None)
    dataset.metadata = MockMetadata(spec=datatype.metadata_spec, columns=columns, column_names=[])
    object_store = RemoteObjectStore(content)
    trans = Bunch(app=Bunch(object_store=object_store), user="the user")
    chunk, headers = datatype.display_data(trans, dataset, preview="True", offset=0, ck_size=ck_size)
    assert object_store.requested_sizes == [MAX_PREVIEW_SIZE]
    return json.loads(chunk)


@pytest.mark.parametrize("compress", [bytes, gzip.compress], ids=["plain", "gzip"])
def test_preview_chunk_reads_only_the_start(compress):
    lines = "".join(f"chr{i}\t{i}\n" for i in range(20000))

    chunk = _preview(compress(lines.encode()), 1024)

    assert 0 < len(chunk["ck_data"]) <= 1024
    assert chunk["ck_data"].endswith("\n")
    assert lines.startswith(chunk["ck_data"])
    assert chunk["offset"] == len(chunk["ck_data"])


@pytest.mark.parametrize("compress", [bytes, gzip.compress], ids=["plain", "gzip"])
def test_preview_chunk_keeps_last_line_without_newline(compress):
    assert _preview(compress(b"a\t1\nb\t2"), 1024)["ck_data"] == "a\t1\nb\t2"


def test_preview_chunk_of_small_size_from_gzip():
    assert _preview(gzip.compress(b"a\t1\nb\t2\n"), 5)["ck_data"] == "a\t1\n"


def test_preview_chunk_pulls_other_compressed_formats_with_user_credentials(tmp_path):
    source = tmp_path / "input.tabular.bz2"
    source.write_bytes(bz2.compress(b"a\t1\n"))
    auths = []

    class CachedDataset(MockDataset):
        def get_file_name(self, sync_cache=True, auth=None):
            auths.append(auth)
            return str(source)

    dataset = CachedDataset(id=1)
    dataset.dataset = Bunch(external_filename=None)
    dataset.metadata = MockMetadata(spec=Tabular.metadata_spec, columns=2, column_names=[])
    trans = Bunch(app=Bunch(object_store=RemoteObjectStore(source.read_bytes())), user="the user")

    chunk = json.loads(Tabular().get_preview_chunk(cast(Any, trans), cast(Any, dataset)))

    assert chunk["ck_data"].strip() == "a\t1"
    assert auths[0].user == "the user"


def test_preview_chunk_cuts_long_line():
    # The cut falls inside the two bytes of a character
    chunk = _preview(b"a\t" + "é".encode() * MAX_PREVIEW_SIZE, MAX_PREVIEW_SIZE * 10 + 1)

    assert chunk["ck_data"].startswith("a\té")
    assert len(chunk["ck_data"].encode()) in (MAX_PREVIEW_SIZE, MAX_PREVIEW_SIZE - 1)


@pytest.mark.parametrize(
    "content",
    [b"\x80\x81\x82\n", b"a\t\xe9", b"\x1f\x8bnot really gzip"],
    ids=["binary", "latin-1 end", "corrupt gzip"],
)
def test_preview_chunk_rejects_undisplayable_content(content):
    with pytest.raises(InvalidFileFormatError):
        _preview(content, None)


def test_preview_chunk_uses_the_chunk_format_of_the_datatype():
    chunk = _preview(b"2 ENERGY = -1  name\n1 G  0  2  9  1\n    2 G  1  3  8  2\n", None, ConnectivityTable(), 6)

    assert chunk["ck_data"].splitlines()[1:] == ["1\tG\t0\t2\t9\t1", "2\tG\t1\t3\t8\t2"]


def test_preview_chunk_of_linked_data_reads_the_linked_file(tmp_path):
    source = tmp_path / "linked.tabular"
    source.write_text("a\t1\n")
    dataset = _dataset_with_metadata(tmp_path, Tabular(), "a\t1\n")
    dataset.dataset = Bunch(external_filename=str(source))

    chunk = json.loads(Tabular().get_preview_chunk(cast(Any, Bunch(user=None)), dataset))

    assert chunk["ck_data"] == "a\t1\n"


def test_column_index_header_cell_escapes_name():
    assert column_index_header_cell("1") == (
        '<th class="column-index-header" title="Column 1. Galaxy metadata, not part of the file.">'
        '<span class="column-index">'
        '<span class="column-number">1</span></span></th>'
    )
    assert column_index_header_cell("2", 'log2(FC) "<b>') == (
        '<th class="column-index-header" title="Column 2: log2(FC) &#34;&lt;b&gt;. Galaxy metadata, not part of the file.">'
        '<span class="column-index"><span class="column-number">2</span>'
        ' <span class="column-name">log2(FC) &#34;&lt;b&gt;</span></span></th>'
    )


@pytest.mark.parametrize(
    "value, expected",
    [("3", 3), (3, 3), ("0", 0), (" 7 ", 7), (None, None), ("", None), (3.0, 3), (["7"], 7), ([3], 3)],
)
def test_tabular_comment_lines_unwrap_stores_int(value, expected):
    spec = Tabular.metadata_spec["comment_lines"]
    unwrapped = spec.unwrap(value)
    assert unwrapped == expected
    assert type(unwrapped) is type(expected)
    assert spec.unwrap(unwrapped) == expected


@pytest.mark.parametrize("value", ["abc", "2.5", True, False, 3.7, [], ["3", "7"], [True], [3.7], [["7"]]])
def test_tabular_comment_lines_unwrap_rejects_non_integer(value):
    with pytest.raises(RequestParameterInvalidException):
        Tabular.metadata_spec["comment_lines"].unwrap(value)


@pytest.mark.parametrize("stored, expected", [("3", 3), (3, 3), (["7"], 7), (None, None), ("abc", "abc")])
def test_tabular_comment_lines_wrap_converts_stored_strings(stored, expected):
    assert Tabular.metadata_spec["comment_lines"].wrap(stored, None) == expected


def test_geocsv_sniff_quoted_header(tmp_path):
    path = tmp_path / "test.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle, quoting=csv.QUOTE_ALL).writerows([["latitude", "longitude"], ["37.7", "-122.4"]])
    assert GeoCSV().sniff(str(path)) is True


@pytest.mark.parametrize(
    "header, is_geocsv",
    [
        ('"lat", "lon"', True),
        ("lat, lon", True),
        ('"latitude" , "longitude"', True),
        ('"name", "lon"', False),
    ],
)
def test_geocsv_sniff_header_with_spaces(tmp_path, header, is_geocsv):
    path = tmp_path / "test.csv"
    path.write_text(f"{header}\n37.7, -122.4\n")
    assert GeoCSV().sniff(str(path)) is is_geocsv

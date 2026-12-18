import json
import sys
from types import SimpleNamespace

import pytest

from galaxy.datatypes.binary import Bam
from galaxy.datatypes.metadata import (
    MetadataCollection,
    MetadataTempFile,
    UnmappedMetadataFile,
)


class PlainDataset:
    def __init__(self, datatype):
        self.datatype = datatype
        self.dataset = SimpleNamespace(object_store=None)
        self._metadata = {}
        self.metadata = MetadataCollection(self)


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    # The metadata process sets metadata on these datasets without importing the model.
    for name in ("galaxy.model", "sqlalchemy", "sqlalchemy.orm"):
        monkeypatch.setitem(sys.modules, name, None)


def test_set_and_read_metadata():
    dataset = PlainDataset(Bam())
    dataset.metadata.dbkey = "hg19"
    dataset.metadata.reference_names = ["chr1"]

    assert dataset.metadata.dbkey == "hg19"
    assert dataset.metadata.reference_names == ["chr1"]
    assert dataset.metadata.bam_index is None
    assert dataset._metadata == {"dbkey": ["hg19"], "reference_names": ["chr1"]}


def test_metadata_file_is_a_temp_file(tmp_path):
    dataset = PlainDataset(Bam())
    index = dataset.metadata.spec["bam_index"].param.new_file(dataset=dataset, metadata_tmp_files_dir=str(tmp_path))
    assert isinstance(index, MetadataTempFile)
    dataset.metadata.bam_index = index

    assert dataset.metadata.bam_index is index
    meta_dict = json.loads(dataset.metadata.to_JSON_dict())
    assert meta_dict["bam_index"] == {
        "__class__": "MetadataTempFile",
        "filename": index.get_file_name(),
        "kwds": {},
    }
    assert index.get_file_name().startswith(str(tmp_path))


def test_metadata_file_is_written_to_the_object_store():
    dataset = PlainDataset(Bam())
    dataset.dataset.object_store = object()
    index = dataset.metadata.spec["bam_index"].param.new_file(dataset=dataset)
    assert isinstance(index, UnmappedMetadataFile)
    dataset.metadata.bam_index = index

    assert dataset.metadata.bam_index is index
    assert dataset._metadata["bam_index"] is index


def test_stored_metadata_file_is_not_looked_up():
    dataset = PlainDataset(Bam())
    dataset._metadata["bam_index"] = 1

    with pytest.raises(ValueError, match="can only be looked up in the database"):
        _ = dataset.metadata.bam_index

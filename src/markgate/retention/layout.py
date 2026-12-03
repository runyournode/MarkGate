"""The S3 layout as the retention sees it (same formulas as services.build_s3_keys / images_root):

    documents/{hash}/source.{ext}, _aliases.json         source (one per file hash)
    documents/{hash}/{signature}/content.md …           a processing: OWN_FILES
    documents/{hash}/{signature}/images/…               its images (backends not content-addressed)
    documents/{hash}/{backend}/imgs/<sha16>.<ext>       content-named images shared by every
                                                        processing of the backend (foil, docling)

A signature may contain "/" ("foil/k=v,…") and a processing of signature "foil" shares its prefix
with the foil images folder: the purge therefore deletes explicit keys (OWN_FILES, image names
the backend recognizes), never a whole prefix.
"""

from contracts import ProcessingConfig
from backends.docling import DoclingConfig
from backends.foil import FoilConfig

DOCUMENTS = "documents/"
OWN_FILES = ("content.md", "metadata.json", "_images_names.txt", "_metadata.json")
"""A processing's own files, content.md first: deleting it first ends the cache hits at once,
so an interrupted purge leaves a miss, never a hit with missing parts."""
NAMES_FILE = "_images_names.txt"

CONTENT_ADDRESSED: dict[str, type[ProcessingConfig]] = {
    "foil": FoilConfig,
    "docling": DoclingConfig,
}
"""Backends whose images are named after their content and shared (see
ProcessingConfig.content_addressed_images) — by backend_type."""


def hash_prefix(file_hash: str) -> str:
    return f"{DOCUMENTS}{file_hash}/"


def processing_root(file_hash: str, signature: str) -> str:
    return f"{DOCUMENTS}{file_hash}/{signature}"


def processing_keys(file_hash: str, signature: str) -> list[str]:
    root = processing_root(file_hash, signature)
    return [f"{root}/{name}" for name in OWN_FILES]


def images_folder(file_hash: str, backend: str) -> str:
    return f"{DOCUMENTS}{file_hash}/{backend}"


def folder_image_name(backend: str, relative: str) -> bool:
    """`relative` (a key under images_folder(), without it) is an image of that folder."""
    config = CONTENT_ADDRESSED.get(backend)
    return config is not None and config.normalize_image_name(relative) == relative

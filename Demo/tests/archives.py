"""
Repository archives built for the tests of reading a task's repository, including archives
zipfile would never write, and the content the model prompts take from them.
"""

import io
import struct
import zipfile
import zlib

import pytest

VAULT_SOURCE = "contract Vault { function withdraw() public {} }"
VAULT_DOCS = "# Vault\nHolds deposits."


def zip_of(members: dict[str, str | bytes]) -> bytes:
    """Return a ZIP holding `members` under exactly the names given."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)

    return buffer.getvalue()


CENTRAL_DIRECTORY_SIGNATURE = b"PK\x01\x02"
LOCAL_HEADER_SIGNATURE = b"PK\x03\x04"


def patch_member_headers(
    archive: bytes, name: str, field_offsets: tuple[int | None, int], fmt: str, value: int
) -> bytes:
    """
    Overwrite one field of `name`'s local header and central directory entry, at the offsets
    given in that order, so a test can build an archive zipfile would never write. A local
    offset of None leaves the local header as it is, for a field only the entry has.
    """
    patched = bytearray(archive)
    local_offset, central_offset = field_offsets
    encoded_name = name.encode()

    start = patched.find(LOCAL_HEADER_SIGNATURE)
    while local_offset is not None and start != -1:
        name_length = struct.unpack_from("<H", patched, start + 26)[0]
        if patched[start + 30 : start + 30 + name_length] == encoded_name:
            struct.pack_into(fmt, patched, start + local_offset, value)
        start = patched.find(LOCAL_HEADER_SIGNATURE, start + 4)

    start = patched.find(CENTRAL_DIRECTORY_SIGNATURE)
    while start != -1:
        name_length = struct.unpack_from("<H", patched, start + 28)[0]
        if patched[start + 46 : start + 46 + name_length] == encoded_name:
            struct.pack_into(fmt, patched, start + central_offset, value)
        start = patched.find(CENTRAL_DIRECTORY_SIGNATURE, start + 4)

    return bytes(patched)


def lying_size_zip(
    name: str, inflated_bytes: int, declared_bytes: int, compression: int = zipfile.ZIP_DEFLATED
) -> bytes:
    """
    Return a ZIP whose member `name`, compressed with `compression`, inflates to `inflated_bytes`
    zero bytes, while its central directory entry declares `declared_bytes` and the CRC of that
    many zero bytes.
    """
    buffer = io.BytesIO()
    chunk = bytes(1024 * 1024)
    with (
        zipfile.ZipFile(buffer, "w", compression) as archive,
        archive.open(name, "w") as member,
    ):
        for _ in range(inflated_bytes // len(chunk)):
            member.write(chunk)

    # Central directory entry: the CRC at offset 16, the uncompressed size at 24; the local
    # header's sizes are not what zipfile reads.
    archive = buffer.getvalue()
    archive = patch_member_headers(archive, name, (14, 16), "<I", zlib.crc32(bytes(declared_bytes)))
    return patch_member_headers(archive, name, (22, 24), "<I", declared_bytes)


def _zstandard_available() -> bool:
    """Whether this interpreter's zipfile can write a Zstandard member."""
    try:
        import compression.zstd  # noqa: F401, PLC0415  only probes that the module imports
    except ImportError:
        return False

    return hasattr(zipfile, "ZIP_ZSTANDARD")


# The compression methods zipfile writes besides stored and deflated; Zstandard from Python 3.14.
OTHER_COMPRESSION_METHODS = [
    pytest.param(zipfile.ZIP_BZIP2, id="bzip2"),
    pytest.param(zipfile.ZIP_LZMA, id="lzma"),
    *([pytest.param(zipfile.ZIP_ZSTANDARD, id="zstandard")] if _zstandard_available() else []),
]


def section(path: str, content: str) -> str:
    """One selected file as the model prompts take it."""
    return f"===== {path} =====\n{content}\n\n"

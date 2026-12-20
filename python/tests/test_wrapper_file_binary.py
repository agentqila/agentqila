"""CCHelper.file(): binaries pass through by header or extension, and their names are never recorded."""
import re
import struct

from context_compiler import _core
from context_compiler.wrapper import CCHelper


class FakeCC:
    def __init__(self):
        self.calls = []

    def _process_result(self, content, source="", name=""):
        self.calls.append((content, source, name))
        return content


def _png(w, h):
    return b"\x89PNG\r\n\x1a\n\0\0\0\x0dIHDR" + struct.pack(">II", w, h) + bytes(9)


def test_sniff_reports_type_dimensions_and_binary():
    assert _core.attach_sniff(_png(640, 480)) == ("image/png", [640, 480], True)
    assert _core.attach_sniff(b"plain text\n") == (None, None, False)
    assert _core.attach_sniff(b"abc\x00def") == (None, None, True)


def test_a_binary_file_records_extension_and_size_but_never_its_name(tmp_path):
    cc = FakeCC()
    p = tmp_path / "Payroll March.png"
    p.write_bytes(_png(10, 10))
    assert CCHelper(cc).file(str(p)) == str(p)
    ((text, source, name),) = cc.calls
    assert text == "[Binary file: .png, 33 bytes]" and source == "file"
    assert re.fullmatch(r"upload/[0-9a-f]{8}\.png", name), name
    assert "Payroll" not in name + text


def test_binary_content_under_a_text_extension_is_not_read_as_text(tmp_path):
    cc = FakeCC()
    p = tmp_path / "secret-deck.pptx.txt"
    p.write_bytes(b"PK\x03\x04" + bytes(100))
    assert CCHelper(cc).file(str(p)) == str(p)
    assert cc.calls[0][0] == "[Binary file: .txt, 104 bytes]" and "secret" not in cc.calls[0][2]
    assert re.fullmatch(r"upload/[0-9a-f]{8}\.txt", cc.calls[0][2])


def test_an_unlisted_binary_extension_with_a_nul_is_binary_and_text_is_still_compressed(tmp_path):
    cc = FakeCC()
    heic = tmp_path / "photo.heic"
    heic.write_bytes(b"\x00\x00\x00\x18ftypheic" + bytes(50))
    CCHelper(cc).file(str(heic))
    assert re.fullmatch(r"upload/[0-9a-f]{8}\.heic", cc.calls[0][2]), cc.calls[0][2]
    notes = tmp_path / "notes.md"
    notes.write_text("# Notes\nhello\n", encoding="utf-8")
    assert CCHelper(cc).file(str(notes)) == "# Notes\nhello\n"
    assert re.fullmatch(r"upload/[0-9a-f]{8}\.md", cc.calls[1][2]), cc.calls[1][2]
    assert "notes" not in cc.calls[1][2]  # text files never record their name either
    CCHelper(cc).file("a,b\n1,2\n", name="Quarterly Payroll.csv")
    assert re.fullmatch(r"upload/[0-9a-f]{8}\.csv", cc.calls[2][2]) and "Payroll" not in cc.calls[2][2]
    CCHelper(cc).file(str(notes))
    assert cc.calls[3][2] == cc.calls[1][2], "the same name gives the same label"


def test_an_older_core_without_sniff_or_label_is_tolerated(tmp_path, monkeypatch):
    monkeypatch.delattr(_core, "attach_sniff")
    monkeypatch.delattr(_core, "attach_file_label")
    cc = FakeCC()
    b = tmp_path / "x.bin"
    b.write_bytes(b"a\x00b")
    assert CCHelper(cc).file(str(b)) == str(b)
    assert cc.calls[0][0].startswith("[Binary file: .bin") and cc.calls[0][2] == "upload/file"
    t = tmp_path / "Secret Plan.txt"
    t.write_text("hello", encoding="utf-8")
    assert CCHelper(cc).file(str(t)) == "hello" and cc.calls[1][2] == "upload/file"

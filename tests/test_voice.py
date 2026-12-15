import pytest

from nfc_player.voice import (
    MAX_BYTES,
    NotAudio,
    TooLarge,
    VoiceFiles,
    file_of,
    sniff,
)

NAME = "AAAAAAAAAAAAAAAAAAAAAA.webm"
WEBM = b"\x1a\x45\xdf\xa3" + bytes(60)


@pytest.mark.parametrize(
    ("head", "extension"),
    [
        (b"OggS\x00\x02" + bytes(10), "ogg"),
        (WEBM, "webm"),
        (b"\x00\x00\x00\x20ftypM4A " + bytes(4), "m4a"),
        (b"ID3\x04\x00" + bytes(10), "mp3"),
        (b"\xff\xfb\x90\x64" + bytes(10), "mp3"),
        (b"\xff\xf1\x50\x40\x0c\x7f\xfc\x01" + bytes(4), "aac"),  # ADTS, e.g. Signal
        (b"\xff\xf9\x50\x40" + bytes(8), "aac"),  # ADTS, MPEG-2
        (b"RIFF\x24\x08\x00\x00WAVEfmt ", "wav"),
        (b"fLaC\x00\x00\x00\x22" + bytes(8), "flac"),
    ],
)
def test_sniff_recognises_audio_containers(head, extension):
    assert sniff(head[:12]) == extension


@pytest.mark.parametrize(
    "head",
    [b"<html><body>", b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0d", b"RIFF\x24\x08\x00\x00AVI ", b""],
)
def test_sniff_refuses_anything_else(head):
    assert sniff(head) is None


def test_file_of_reads_the_name_from_a_voice_uri_only():
    assert file_of(f"builtin://track/http://box:8080/voice/{NAME}") == NAME
    assert file_of(f"builtin://track/https://box.example/sub/voice/{NAME}") == NAME
    assert file_of(f"http://box:8080/voice/{NAME}") is None
    assert file_of("builtin://track/http://box:8080/voice/../tags.yaml") is None
    assert file_of("library://playlist/12") is None


def test_upload_is_renamed_on_commit_with_the_sniffed_extension(tmp_path):
    voice = VoiceFiles(tmp_path, "http://box:8080")
    upload = voice.upload()
    for byte in WEBM:  # the head may arrive in pieces
        upload.write(bytes([byte]))
    upload.finish()
    name = upload.commit()
    assert name.endswith(".webm") and voice.path(name).read_bytes() == WEBM
    assert voice.uri(name) == f"builtin://track/http://box:8080/voice/{name}"
    upload.discard()  # after a commit: nothing to do
    assert [p.name for p in voice.directory.iterdir()] == [name]


def test_upload_stops_past_the_limit(tmp_path):
    upload = VoiceFiles(tmp_path, "http://box").upload()
    upload.write(WEBM)
    upload.write(bytes(MAX_BYTES - len(WEBM)))
    with pytest.raises(TooLarge):
        upload.write(b"x")
    upload.discard()
    assert list((tmp_path / "voice").iterdir()) == []


@pytest.mark.parametrize("data", [b"<!doctype html>", b"OggS"[:3]])
def test_upload_refuses_what_is_not_audio(tmp_path, data):
    upload = VoiceFiles(tmp_path, "http://box").upload()
    with pytest.raises(NotAudio):
        upload.write(data)
        upload.finish()
    upload.discard()
    assert list((tmp_path / "voice").iterdir()) == []


def test_path_accepts_only_existing_generated_names(tmp_path):
    voice = VoiceFiles(tmp_path, None)
    voice.directory.mkdir()
    (voice.directory / NAME).write_bytes(WEBM)
    (tmp_path / "tags.yaml").write_text("x")
    assert voice.path(NAME) == voice.directory / NAME
    assert voice.path("BBBBBBBBBBBBBBBBBBBBBB.webm") is None
    for bad in ["../tags.yaml", "tags.yaml", NAME.replace(".webm", ".html"), f"{NAME}/x"]:
        assert voice.path(bad) is None


def test_delete_orphans_keeps_referenced_files_and_foreign_names(tmp_path):
    voice = VoiceFiles(tmp_path, "http://box")
    voice.directory.mkdir()
    keep, orphan = NAME, "CCCCCCCCCCCCCCCCCCCCCC.ogg"
    for name in (keep, orphan, "README", ".upload-1.tmp"):
        (voice.directory / name).write_bytes(b"x")
    voice.delete_orphans([f"builtin://track/http://old:8080/voice/{keep}", "library://album/1"])
    assert sorted(p.name for p in voice.directory.iterdir()) == [".upload-1.tmp", NAME, "README"]
    voice.delete_orphans([], temp_files=True)
    assert sorted(p.name for p in voice.directory.iterdir()) == ["README"]


def test_delete_orphans_without_a_directory_does_nothing(tmp_path):
    VoiceFiles(tmp_path, "http://box").delete_orphans([])

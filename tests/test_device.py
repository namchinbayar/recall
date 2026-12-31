"""The device card: read off the machine, stored once per change."""

import pytest

from recall import api, db, device, embed

from test_categories import Collection, S

OS_RELEASE = 'NAME="CachyOS Linux"\nPRETTY_NAME="CachyOS"\nID=cachyos\n'
CPUINFO = "processor\t: 0\nmodel name\t: AMD Ryzen 9 7950X  16-Core Processor\nprocessor\t: 1\nmodel name\t: AMD Ryzen 9 7950X  16-Core Processor\n"
MEMINFO = "MemTotal:       65700000 kB\nMemFree:  1 kB\n"
OUTPUT = {
    "lspci": "00:02.0 Host bridge: x\n01:00.0 VGA compatible controller: NVIDIA Corporation RTX 4080 (rev a1)\n",
    "lsblk": "nvme0n1 1.8T disk Samsung SSD 990 PRO\nloop0 4K loop\nzram0 16G disk\n",
    "pacman": "linux 6.12.1-2\nniri 25.01-1\ngit 2.47.1-1\nunrelated 1.0\n",
    "systemctl": "recall-serve.service loaded active running recall\ndbus-broker.service loaded active running bus\npipewire.service loaded active running audio\n",
}
ENV = {"XDG_CURRENT_DESKTOP": "niri", "XDG_SESSION_TYPE": "wayland", "SHELL": "/usr/bin/fish"}


def run(*cmd):
    return OUTPUT.get(cmd[0], "")


def read(path):
    return {"/etc/os-release": OS_RELEASE, "/proc/cpuinfo": CPUINFO, "/proc/meminfo": MEMINFO}.get(path, "")


@pytest.fixture
def chunks(monkeypatch):
    coll = Collection()
    monkeypatch.setattr(db, "chunks", lambda settings: coll)
    monkeypatch.setattr(embed, "embed_documents", lambda settings, texts: [[0.0] for _ in texts])
    return coll


def facts(**change):
    return {**device.collect(run, read, ENV), "host": "luna", **change}


def test_the_card_is_read_off_the_machine():
    found = facts()
    assert found["system"] == "CachyOS"
    assert found["desktop"] == "niri on wayland" and found["shell"] == "fish"
    assert found["cpu"] == "AMD Ryzen 9 7950X 16-Core Processor (2 threads)"
    assert found["memory"] == "63 GB"
    assert found["gpus"] == ["NVIDIA Corporation RTX 4080"]
    assert found["disks"] == ["nvme0n1 1.8T Samsung SSD 990 PRO"]
    assert found["packages"] == ["linux 6.12.1-2", "niri 25.01-1", "git 2.47.1-1"]     # named ones only, in the list's order
    assert found["services"] == ["pipewire", "recall-serve"]


def test_the_packages_to_name_can_be_chosen():
    found = device.collect(run, read, {**ENV, "RECALL_DEVICE_PACKAGES": "unrelated, missing"})
    assert found["packages"] == ["unrelated 1.0"]


def test_what_cannot_be_read_is_left_out():
    text = device.render(device.collect(lambda *cmd: "", lambda path: "", {}) | {"host": "box", "kernel": "", "arch": ""})
    assert text.splitlines()[0].startswith("box is a computer")
    assert "Graphics" not in text and "Packages" not in text and "Desktop" not in text


def test_the_card_names_the_machine_and_its_parts():
    text = device.render(facts())
    assert text.startswith("luna is a computer running CachyOS.")
    assert "Desktop: niri on wayland" in text
    assert "Packages: linux 6.12.1-2; niri 25.01-1; git 2.47.1-1" in text
    assert "User services running: pipewire; recall-serve" in text


def test_the_card_is_stored_once_and_again_only_when_it_changes(chunks):
    assert device.write(S, facts()) == ("device:luna", True)
    assert device.write(S, facts()) == ("device:luna", False)
    assert len(chunks.docs) == 1
    row = chunks.docs[0]
    assert row["tags"] == device.TAGS and row["title"].startswith("luna: this machine, read ")
    assert device.write(S, facts(kernel="6.13.0")) == ("device:luna", True)
    assert len(chunks.docs) == 1 and "6.13.0" in chunks.docs[0]["text"]


def test_a_card_reads_as_a_note_and_never_as_a_memory():
    assert api.kind_of("device:luna", device.TAGS) == "note"
    assert "memory" not in device.TAGS

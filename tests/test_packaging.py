"""The DEB and the OTA package, built here and opened (rb-platform docs/packaging.md)."""
import re
import shutil
import subprocess
import tarfile

import pytest

from conftest import ROOT
from features import DEFAULT, read_switches

pytestmark = pytest.mark.skipif(not shutil.which("dpkg-deb"), reason="no dpkg-deb")
APP = "opt/addons/rbvoice"
NUMBER = (ROOT / "ota" / "voiceia.version").read_text().strip()


def run(*command, **kw):
    return subprocess.run([str(c) for c in command], check=True, capture_output=True, text=True, **kw).stdout


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """(deb, ota, unpacked deb), from a copy of the tree: the version is not from a tag here."""
    tmp = tmp_path_factory.mktemp("packages")
    tree = tmp / "tree"
    shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns(".git", "build", "dist", "__pycache__", "tests"))
    run("make", "ota", "VERSION=1.2.3", cwd=tree)
    deb = tree / "dist" / "rbvoice-1.2.3-all.deb"
    ota, = (tree / "dist").glob("*.tgz")
    run("dpkg-deb", "-x", deb, tmp / "unit")
    return deb, ota, tmp / "unit"


def names(ota):
    with tarfile.open(ota) as tar:
        return {m.name: m for m in tar.getmembers()}


def test_names_and_numbers(built):
    deb, ota, unit = built
    assert re.fullmatch(rf"voiceia-{NUMBER}-\d{{8}}\.tgz", ota.name) and NUMBER.isdigit()
    assert (unit / "opt/stratux/voiceia.version").read_text().strip() == NUMBER
    assert run("dpkg-deb", "-f", deb, "Package", "Version", "Architecture").split() == \
        ["Package:", "rbvoice", "Version:", "1.2.3", "Architecture:", "all"]


def test_both_hold_the_same_files(built):
    deb, ota, unit = built
    files = {str(p.relative_to(unit)) for p in unit.rglob("*") if p.is_file()}
    members = names(ota)
    # A folder entry would replace the link /lib of the unit, which then no longer starts
    assert all(m.isfile() for m in members.values())
    assert set(members) == files
    assert all(m.uid == m.gid == 0 for m in members.values())
    assert all("root/root" in line for line in run("dpkg-deb", "-c", deb).splitlines())


def test_every_module_and_script_is_shipped(built):
    unit = built[2]
    for path in list(ROOT.glob("*.py")) + [p for p in ROOT.glob("*.sh") if p.name != "rbvoice.sh"]:
        assert (unit / APP / "bin" / path.name).read_bytes() == path.read_bytes()
    assert (unit / "lib/systemd/system/rbvoice.service").exists()
    assert (unit / APP / "bin/pipe-rec.sh").stat().st_mode & 0o111


def test_no_file_that_a_builder_edits(built):
    """Settings are in defaults/ only: an update must not replace the ones of the unit."""
    members = names(built[1])
    assert not [n for n in members if n.startswith("boot")]
    assert f"{APP}/bin/rbvoice.sh" not in members
    for name in ("rbvoice.sh", "rbvoice.conf", "rbvoice-aircraft-rules.json", "rbvoice-cases.it.json"):
        assert f"{APP}/defaults/{name}" in members


# Covers: RBP-001-45, RBP-001-50
def test_first_installation_and_update(built, tmp_path):
    unit = tmp_path / "unit"
    shutil.copytree(built[2], unit)
    defaults = unit / APP / "bin" / "install-defaults.sh"
    rb = unit / "boot/firmware/rb"
    run(defaults, unit)
    assert read_switches(rb / "rbvoice.conf") == DEFAULT
    assert (rb / "rbvoice-cases.it.json").exists() and (unit / APP / "bin/rbvoice.sh").stat().st_mode & 0o111
    # The builder edits, then installs again
    edited = [rb / "rbvoice.conf", rb / "rbvoice-aircraft-rules.json", unit / APP / "bin/rbvoice.sh"]
    for path in edited:
        path.write_text("mine")
    assert run(defaults, unit).count("kept ") == 3
    assert [p.read_text() for p in edited] == ["mine"] * 3

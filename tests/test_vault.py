import json
import multiprocessing
import os
import stat
import sys
from pathlib import Path

import pytest

from yonderton.addresses import ContactCard
from yonderton.client import RelayPool
from yonderton.crypto import Identity
from yonderton.service import Yonderton
from yonderton.vault import FileBackend, Vault, VaultError


def test_vault_is_created_once_and_reloads(tmp_path):
    v1 = Vault(FileBackend(tmp_path / "v"), default_name="Marvin")
    v2 = Vault(FileBackend(tmp_path / "v"), default_name="Someone else")
    assert v1.identity.key_id == v2.identity.key_id
    assert v2.read().name == "Marvin"
    assert v2.read().relay == "local"


def test_long_or_odd_default_names_do_not_crash(tmp_path):
    assert Vault(FileBackend(tmp_path / "a"), default_name="A" * 100).read().name == "A" * 40
    assert Vault(FileBackend(tmp_path / "b"), default_name="\n\t<>").read().name == "Me"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_vault_file_is_private(tmp_path):
    v = Vault(FileBackend(tmp_path / "v"))
    assert stat.S_IMODE(os.stat(v.location).st_mode) == 0o600
    with v.transaction() as state:
        state.name = "Changed"
    assert stat.S_IMODE(os.stat(v.location).st_mode) == 0o600


def test_unchanged_transaction_does_not_rewrite(tmp_path):
    v = Vault(FileBackend(tmp_path / "v"))
    before = os.stat(v.location).st_mtime_ns
    with v.transaction():
        pass
    assert os.stat(v.location).st_mtime_ns == before


def test_damaged_vaults_are_reported_not_overwritten(tmp_path):
    home = tmp_path / "v"
    home.mkdir()
    path = home / "vault.json"
    for content in ("{not json", "[]", json.dumps({"name": "x"}), json.dumps({"seed": "bad", "name": "x"})):
        path.write_text(content)
        with pytest.raises(VaultError):
            Vault(FileBackend(home))
        assert path.read_text() == content
    good = Vault(FileBackend(tmp_path / "good")).read().model_dump()
    path.write_text(json.dumps(good | {"schema_version": 99}))
    with pytest.raises(VaultError, match="newer"):
        Vault(FileBackend(home))


def _add_contacts(home: str, prefix: str, count: int) -> None:
    os.environ["YONDERTON_LOCAL_RELAY_DB"] = str(Path(home).parent / "local.db")
    svc = Yonderton(Vault(FileBackend(Path(home))), RelayPool(), app=prefix)
    for i in range(count):
        card = ContactCard("x", Identity.generate().public_key, "local").format()
        svc.add_contact(card, name=f"{prefix}{i}")


def test_concurrent_apps_never_lose_updates(tmp_path):
    home = tmp_path / "shared"
    Vault(FileBackend(home))
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_add_contacts, args=(str(home), p, 15)) for p in "abc"]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    # Three apps each saved 15 different contacts at the same time: all 45 must survive.
    contacts = Vault(FileBackend(home)).read().contacts
    assert len(contacts) == 45
